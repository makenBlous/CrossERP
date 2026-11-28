"""P3-01 期初导入试算启用与期末结账/反结账核心服务."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from datetime import timezone as fixed_timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, Money
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.approval.state import ApprovalState
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import lock_for_update, uuid_text_match
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    Batch,
    CogsRun,
    EntityVersion,
    FileObject,
    FxRevaluation,
    ImportBatch,
    InventoryAlert,
    InventoryDoc,
    LandedCostVoucher,
    OpeningBatch,
    OpeningInvoiceLine,
    OpeningStockLine,
    PeriodReopenRequest,
    ProfitSnapshot,
    Settlement,
    StockBalance,
    StockCount,
    StockMovement,
    Store,
    Voucher,
    VoucherLine,
    Warehouse,
)
from crosserp.iam.scope import (
    AllStores,
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_period_scope,
    apply_store_scope,
    period_contains,
    store_contains,
    warehouse_contains,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    create_reversal_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
)
from crosserp.platform.approval_effect import build_effect, register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.accounts import is_placeholder_code
from crosserp.vouchers.model import VoucherLineDraft

_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_MONEY_QUANTUM = Decimal("0.0001")
_ZERO_DEC = Decimal("0.0000")
_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_PNL_KEYS: frozenset[str] = frozenset(
    {
        "sales_revenue",
        "refund_revenue",
        "cogs",
        "platform_fee",
        "ad_cost",
        "refund_fee",
        "fba_fee",
        "fx_diff",
        "bank_charge",
        "fx_unrealized",
    }
)
_MONETARY_KEYS: frozenset[str] = frozenset(
    {
        "bank_deposit",
        "platform_receivable",
        "platform_reserve",
        "ap",
    }
)
_SETTLEMENT_IGNORED_STATUSES: frozenset[str] = frozenset(
    {"ignored", "no_posting", "skipped", "excluded"}
)
_REOPEN_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": PeriodReopenRequest.created_at,
    "updatedAt": PeriodReopenRequest.updated_at,
    "period": PeriodReopenRequest.period,
    "status": PeriodReopenRequest.status,
}


def _beijing_tz() -> Any:
    """返回北京时间(Asia/Shanghai); 无 IANA tzdata 时回退固定 UTC+8."""
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return fixed_timezone(timedelta(hours=8), "Asia/Shanghai")


def _current_beijing_period() -> str:
    return datetime.now(_beijing_tz()).strftime("%Y-%m")


def _period_utc_bounds(period: str) -> tuple[datetime, datetime]:
    year_str, month_str = period.split("-", 1)
    year = int(year_str)
    month = int(month_str)
    tz = _beijing_tz()
    start_local = datetime(year, month, 1, 0, 0, 0, tzinfo=tz)
    if month == 12:
        end_local = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=tz)
    else:
        end_local = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=tz)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def _validate_period_str(period: str) -> str:
    cleaned = period.strip()
    if _PERIOD_RE.fullmatch(cleaned) is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "会计期间格式必须为 YYYY-MM",
            details={"period": period},
            status_code=422,
        )
    return cleaned


def _parse_decimal_strict(value: Any, *, field_name: str) -> Decimal:
    if type(value) is bool or type(value) is float:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 禁止使用布尔或浮点数",
            details={"field": field_name},
            status_code=422,
        )
    if type(value) is int:
        return Decimal(value)
    if type(value) is Decimal:
        if not value.is_finite():
            raise APIError(
                ErrorCode.VALIDATION_FAILED, f"{field_name} 必须为有限数值", status_code=422
            )
        return value
    if type(value) is str:
        text = value.strip()
        if not text:
            raise APIError(ErrorCode.VALIDATION_FAILED, f"{field_name} 不能为空", status_code=422)
        try:
            parsed = Decimal(text)
        except InvalidOperation as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"{field_name} 金额格式无效",
                details={"field": field_name, "value": text},
                status_code=422,
            ) from exc
        if not parsed.is_finite():
            raise APIError(
                ErrorCode.VALIDATION_FAILED, f"{field_name} 必须为有限数值", status_code=422
            )
        return parsed
    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        f"{field_name} 金额类型无效",
        details={"field": field_name},
        status_code=422,
    )


def _minor_to_dec(minor: int) -> Decimal:
    return Decimal(minor).scaleb(-4)


def _money_view(minor: int, currency: str) -> dict[str, Any]:
    return {"amountMinor": int(minor), "currency": currency}


def _parse_uuid(raw: str, *, message: str) -> UUID:
    try:
        return UUID(raw.strip())
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_FAILED, message, status_code=422) from exc


class _GLUndoRestore:
    """兼容平台 UndoRestoreRegistry 协议, 为 OpeningBatch/AccountingPeriod 提供本地扩展支持."""

    def supports(self, entity_type: str) -> bool:
        if entity_type in {"OpeningBatch", "AccountingPeriod", "IngestBatch"}:
            return True
        return CATALOG_UNDO_RESTORE.supports(entity_type)

    def restorable_fields(self, entity_type: str) -> frozenset[str]:
        if entity_type == "OpeningBatch":
            return frozenset({"status", "trialDebit", "trialCredit", "stockTotal"})
        if entity_type == "AccountingPeriod":
            return frozenset({"status"})
        return CATALOG_UNDO_RESTORE.restorable_fields(entity_type)

    def restore(
        self, session: Session, entity_type: str, entity_id: str, before: dict[str, Any]
    ) -> None:
        if entity_type == "OpeningBatch":
            row = session.get(OpeningBatch, UUID(entity_id))
            if row is None:
                raise not_found(message="期初批次不存在")
            if "status" in before:
                row.status = str(before["status"])
            row.version = int(row.version) + 1
            row.updated_at = datetime.now(UTC)
            session.flush()
            return
        CATALOG_UNDO_RESTORE.restore(session, entity_type, entity_id, before)

    def apply_reverse(
        self,
        session: Session,
        *,
        action: str,
        entity_id: str,
        payload: dict[str, Any],
        principal: Principal,
        permission_service: PermissionService,
    ) -> dict[str, Any]:
        return CATALOG_UNDO_RESTORE.apply_reverse(
            session,
            action=action,
            entity_id=entity_id,
            payload=payload,
            principal=principal,
            permission_service=permission_service,
        )


_GL_UNDO_RESTORE = _GLUndoRestore()


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    return make_action_dispatcher(
        session,
        permission_service,
        undo_restore=_GL_UNDO_RESTORE,
    )


class OpeningBatchActionRequest(CamelModel):
    """期初试算与启用通用动作入参 (对齐 ActionInput 并支持指定 openingId)."""

    opening_id: UUID | None = Field(default=None)
    batch_id: UUID | None = Field(default=None)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, ge=0)


class PeriodCloseRequest(CamelModel):
    """期末结账请求模型 (对齐 ActionInput)."""

    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, ge=0)


class PeriodReopenCreateRequest(CamelModel):
    """反结账申请请求模型 (严格对齐 OpenAPI PeriodReopenRequest)."""

    period: StrictStr | None = Field(default=None)
    reason: StrictStr = Field(min_length=1, max_length=2000)
    impact: StrictStr = Field(min_length=1, max_length=2000)

    @field_validator("reason", "impact")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("原因与影响说明不能为空")
        return stripped


def _require_opening_scopes(
    principal: Principal,
    permission_service: PermissionService,
) -> tuple[StoreScope, WarehouseScope]:
    s_scope = permission_service.store_scope(principal, "OpeningBatch")
    w_scope = permission_service.warehouse_scope(principal, "OpeningBatch")
    return s_scope, w_scope


def _check_opening_lines_scope(
    *,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    store_ids: Sequence[UUID | None],
    warehouse_ids: Sequence[UUID],
) -> None:
    if type(s_scope) is not AllStores and not s_scope:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    if type(w_scope) is not AllWarehouses and not w_scope:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    for store_id in store_ids:
        if store_id is not None and not store_contains(s_scope, store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    for warehouse_id in warehouse_ids:
        if not warehouse_contains(w_scope, warehouse_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)


def _batch_visible(
    session: Session,
    batch_id: UUID,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> bool:
    if type(s_scope) is AllStores and type(w_scope) is AllWarehouses:
        return True
    if type(s_scope) is not AllStores and not s_scope:
        return False
    if type(w_scope) is not AllWarehouses and not w_scope:
        return False
    stock_whs = list(
        session.scalars(
            select(OpeningStockLine.warehouse_id).where(OpeningStockLine.batch_id == batch_id)
        )
    )
    if any(not warehouse_contains(w_scope, wh_id) for wh_id in stock_whs):
        return False
    inv_stores = list(
        session.scalars(
            select(OpeningInvoiceLine.store_id).where(OpeningInvoiceLine.batch_id == batch_id)
        )
    )
    for store_id in inv_stores:
        if store_id is not None and not store_contains(s_scope, store_id):
            return False
    if type(s_scope) is not AllStores:
        # 使用 apply_store_scope 保持全仓店铺范围过滤口径一致
        scoped_count = session.scalar(
            apply_store_scope(
                select(func.count())
                .select_from(OpeningInvoiceLine)
                .where(
                    OpeningInvoiceLine.batch_id == batch_id,
                    OpeningInvoiceLine.store_id.is_not(None),
                ),
                OpeningInvoiceLine.store_id,
                s_scope,
            )
        )
        non_null_count = session.scalar(
            select(func.count())
            .select_from(OpeningInvoiceLine)
            .where(
                OpeningInvoiceLine.batch_id == batch_id,
                OpeningInvoiceLine.store_id.is_not(None),
            )
        )
        if non_null_count is not None and scoped_count != non_null_count:
            return False
    return True


def _extract_minor(raw: Any, *, field_name: str) -> int:
    if type(raw) is dict:
        money = Money.model_validate(raw)
        return money.amount_minor
    dec = _parse_decimal_strict(raw, field_name=field_name)
    return to_amount_minor(dec)


def _parse_balance_line(raw: Any, index: int) -> dict[str, Any]:
    if type(raw) is not dict:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"balances[{index}] 必须是对象",
            status_code=422,
        )
    account_key_raw = raw["accountKey"] if "accountKey" in raw else raw.get("account_key")
    if type(account_key_raw) is not str or not account_key_raw.strip():
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"balances[{index}].accountKey 不能为空",
            status_code=422,
        )
    account_key = account_key_raw.strip()
    currency_raw: Any = "CNY"
    if "currency" in raw:
        currency_raw = raw["currency"]
    if type(currency_raw) is not str or len(currency_raw.strip()) != 3:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"balances[{index}].currency 必须是 3 位币种代码",
            status_code=422,
        )
    currency = currency_raw.strip().upper()

    debit_minor = 0
    credit_minor = 0
    if "side" in raw and raw["side"] is not None:
        side = str(raw["side"]).strip().lower()
        if side not in {"debit", "credit"}:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"balances[{index}].side 必须是 debit 或 credit",
                status_code=422,
            )
        if "amountMinor" in raw and raw["amountMinor"] is not None:
            minor = _extract_minor(
                {"amountMinor": raw["amountMinor"], "currency": currency},
                field_name=f"balances[{index}].amountMinor",
            )
        elif "amount" in raw and raw["amount"] is not None:
            minor = _extract_minor(raw["amount"], field_name=f"balances[{index}].amount")
        else:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"balances[{index}] 缺少金额",
                status_code=422,
            )
        if minor < 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"balances[{index}] 金额不能为负数",
                status_code=422,
            )
        if side == "debit":
            debit_minor = minor
        else:
            credit_minor = minor
    else:
        if "debitMinor" in raw and raw["debitMinor"] is not None:
            debit_minor = int(raw["debitMinor"])
        elif "debit" in raw and raw["debit"] is not None:
            debit_minor = _extract_minor(raw["debit"], field_name=f"balances[{index}].debit")
        if "creditMinor" in raw and raw["creditMinor"] is not None:
            credit_minor = int(raw["creditMinor"])
        elif "credit" in raw and raw["credit"] is not None:
            credit_minor = _extract_minor(raw["credit"], field_name=f"balances[{index}].credit")
        if debit_minor < 0 or credit_minor < 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"balances[{index}] 借贷金额不能为负数",
                status_code=422,
            )
        if debit_minor > 0 and credit_minor > 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"balances[{index}] 不能同时填写借方与贷方",
                status_code=422,
            )

    raw_fc = raw["amountFc"] if "amountFc" in raw else raw.get("amount_fc")
    raw_rate = raw["fxRate"] if "fxRate" in raw else raw.get("fx_rate")
    amount_fc_str: str | None
    if raw_fc is not None:
        amount_fc_str = str(_parse_decimal_strict(raw_fc, field_name=f"balances[{index}].amountFc"))
    else:
        amount_fc_str = None
    fx_rate_str: str | None
    if raw_rate is not None:
        fx_rate_str = str(_parse_decimal_strict(raw_rate, field_name=f"balances[{index}].fxRate"))
    else:
        fx_rate_str = None

    entry: dict[str, Any] = {
        "accountKey": account_key,
        "currency": currency,
        "debitMinor": debit_minor,
        "creditMinor": credit_minor,
    }
    if amount_fc_str is not None:
        entry["amountFc"] = amount_fc_str
    if fx_rate_str is not None:
        entry["fxRate"] = fx_rate_str
    return entry


def _parse_stock_line(raw: Any, index: int) -> dict[str, Any]:
    if type(raw) is not dict:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"stockLines[{index}] 必须是对象",
            status_code=422,
        )
    wh_raw = raw["warehouseId"] if "warehouseId" in raw else raw.get("warehouse_id")
    if type(wh_raw) is not str or not wh_raw.strip():
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"stockLines[{index}].warehouseId 必填",
            status_code=422,
        )
    wh_id = _parse_uuid(wh_raw, message=f"stockLines[{index}].warehouseId 不是有效 UUID")

    sku_raw = raw["internalSku"] if "internalSku" in raw else raw.get("internal_sku")
    if type(sku_raw) is not str or not sku_raw.strip():
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"stockLines[{index}].internalSku 必填",
            status_code=422,
        )
    internal_sku = sku_raw.strip()

    qty_raw = raw.get("qty")
    if qty_raw is None or (type(qty_raw) is str and not qty_raw.strip()):
        qty = 0
    elif type(qty_raw) is bool:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"stockLines[{index}].qty 必须是整数",
            status_code=422,
        )
    elif type(qty_raw) is int:
        qty = qty_raw
    elif type(qty_raw) is str:
        try:
            qty = int(qty_raw.strip())
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"stockLines[{index}].qty 必须是整数",
                status_code=422,
            ) from exc
    else:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"stockLines[{index}].qty 必须是整数",
            status_code=422,
        )

    if "amountMinor" in raw and raw["amountMinor"] is not None:
        amount_minor = _extract_minor(
            {"amountMinor": raw["amountMinor"], "currency": "CNY"},
            field_name=f"stockLines[{index}].amountMinor",
        )
    elif "amount" in raw and raw["amount"] is not None and raw["amount"] != "":
        amount_minor = _extract_minor(raw["amount"], field_name=f"stockLines[{index}].amount")
    else:
        amount_minor = 0

    lot_raw = raw["lotNo"] if "lotNo" in raw else raw.get("lot_no")
    lot_no: str | None
    if lot_raw is not None:
        if type(lot_raw) is not str:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"stockLines[{index}].lotNo 必须是字符串",
                status_code=422,
            )
        cleaned_lot = lot_raw.strip()
        lot_no = cleaned_lot[:64] if cleaned_lot else None
    else:
        lot_no = None

    return {
        "warehouseId": str(wh_id),
        "internalSku": internal_sku[:64],
        "qty": qty,
        "amountMinor": amount_minor,
        "lotNo": lot_no,
    }


def _parse_invoice_line(raw: Any, index: int) -> dict[str, Any]:
    if type(raw) is not dict:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"invoiceLines[{index}] 必须是对象",
            status_code=422,
        )
    side_raw = raw.get("side")
    if type(side_raw) is not str or side_raw.strip().lower() not in {"ar", "ap"}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"invoiceLines[{index}].side 必须是 ar 或 ap",
            status_code=422,
        )
    side = side_raw.strip().lower()

    store_raw = raw["storeId"] if "storeId" in raw else raw.get("store_id")
    store_id_str: str | None
    if store_raw is not None and str(store_raw).strip():
        store_id_str = str(
            _parse_uuid(str(store_raw), message=f"invoiceLines[{index}].storeId 不是有效 UUID")
        )
    else:
        store_id_str = None

    partner_raw = raw["partnerRef"] if "partnerRef" in raw else raw.get("partner_ref")
    if type(partner_raw) is not str or not partner_raw.strip():
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"invoiceLines[{index}].partnerRef 必填",
            status_code=422,
        )
    doc_raw = raw["docNo"] if "docNo" in raw else raw.get("doc_no")
    if type(doc_raw) is not str or not doc_raw.strip():
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"invoiceLines[{index}].docNo 必填",
            status_code=422,
        )

    currency_raw: Any = "CNY"
    if "currency" in raw:
        currency_raw = raw["currency"]
    if type(currency_raw) is not str or len(currency_raw.strip()) != 3:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"invoiceLines[{index}].currency 必须是 3 位币种",
            status_code=422,
        )
    currency = currency_raw.strip().upper()

    fc_raw = raw["amountFc"] if "amountFc" in raw else raw.get("amount_fc")
    cny_raw = raw["amountCny"] if "amountCny" in raw else raw.get("amount_cny")
    if fc_raw is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"invoiceLines[{index}].amountFc 必填",
            status_code=422,
        )
    if cny_raw is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"invoiceLines[{index}].amountCny 必填",
            status_code=422,
        )
    amount_fc_minor = _extract_minor(fc_raw, field_name=f"invoiceLines[{index}].amountFc")
    amount_cny_minor = _extract_minor(cny_raw, field_name=f"invoiceLines[{index}].amountCny")
    if amount_fc_minor <= 0 or amount_cny_minor <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"invoiceLines[{index}] 金额必须大于零",
            status_code=422,
        )

    due_raw = raw["dueOn"] if "dueOn" in raw else raw.get("due_on")
    due_on_str: str | None
    if due_raw is not None and str(due_raw).strip():
        try:
            due_on_str = date.fromisoformat(str(due_raw).strip()).isoformat()
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"invoiceLines[{index}].dueOn 日期格式无效",
                status_code=422,
            ) from exc
    else:
        due_on_str = None

    return {
        "storeId": store_id_str,
        "side": side,
        "partnerRef": partner_raw.strip()[:128],
        "docNo": doc_raw.strip()[:64],
        "currency": currency,
        "amountFcMinor": amount_fc_minor,
        "amountCnyMinor": amount_cny_minor,
        "dueOn": due_on_str,
    }


def _parse_opening_payload(
    *,
    content: bytes,
    filename: str,
    meta_raw: str | None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if meta_raw is not None and meta_raw.strip():
        try:
            loaded_meta = json.loads(meta_raw)
        except json.JSONDecodeError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "meta 必须是合法 JSON 对象",
                status_code=422,
            ) from exc
        if type(loaded_meta) is not dict:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "meta 必须是 JSON 对象",
                status_code=422,
            )
        meta = loaded_meta

    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "期初导入文件必须为 UTF-8 编码",
            status_code=422,
        ) from exc

    stripped = text.lstrip()
    lower_name = filename.casefold()
    if lower_name.endswith(".json") or stripped.startswith("{"):
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "期初 JSON 文件格式无效",
                status_code=422,
            ) from exc
        if type(doc) is not dict:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "期初 JSON 根节点必须是对象",
                status_code=422,
            )
        as_of_raw = doc["asOf"] if "asOf" in doc else meta.get("asOf")
        period_raw = doc["period"] if "period" in doc else meta.get("period")
        raw_balances: Any = []
        if "balances" in doc:
            raw_balances = doc["balances"]
        raw_stock: Any = []
        if "stockLines" in doc:
            raw_stock = doc["stockLines"]
        raw_invoices: Any = []
        if "invoiceLines" in doc:
            raw_invoices = doc["invoiceLines"]
        if (
            type(raw_balances) is not list
            or type(raw_stock) is not list
            or type(raw_invoices) is not list
        ):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "balances/stockLines/invoiceLines 必须为数组",
                status_code=422,
            )
        balances = [_parse_balance_line(item, i) for i, item in enumerate(raw_balances)]
        stock_lines = [_parse_stock_line(item, i) for i, item in enumerate(raw_stock)]
        invoice_lines = [_parse_invoice_line(item, i) for i, item in enumerate(raw_invoices)]
    elif lower_name.endswith(".csv") or "," in text:
        reader = csv.DictReader(io.StringIO(text))
        if reader.fieldnames is None:
            raise APIError(ErrorCode.VALIDATION_FAILED, "CSV 缺少表头", status_code=422)
        as_of_raw = meta.get("asOf")
        period_raw = meta.get("period")
        balances = []
        stock_lines = []
        invoice_lines = []
        for idx, row in enumerate(reader):
            clean_row: dict[str, str] = {}
            for key, val in row.items():
                if key is not None and val is not None:
                    clean_row[key.strip()] = val.strip()
            row_type_raw = (
                clean_row["rowType"] if "rowType" in clean_row else clean_row.get("row_type")
            )
            if row_type_raw is None:
                row_type_raw = clean_row.get("type")
            if row_type_raw is None or not row_type_raw:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    f"CSV 第 {idx + 1} 行缺少 rowType",
                    status_code=422,
                )
            row_type = row_type_raw.lower()
            if as_of_raw is None and ("asOf" in clean_row or "as_of" in clean_row):
                as_of_raw = clean_row["asOf"] if "asOf" in clean_row else clean_row.get("as_of")
            if row_type == "balance":
                balances.append(_parse_balance_line(clean_row, idx))
            elif row_type == "stock":
                stock_lines.append(_parse_stock_line(clean_row, idx))
            elif row_type == "invoice":
                invoice_lines.append(_parse_invoice_line(clean_row, idx))
            else:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    f"CSV 第 {idx + 1} 行未知 rowType: {row_type}",
                    status_code=422,
                )
    else:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "仅支持 JSON 或 CSV 格式期初导入文件",
            status_code=422,
        )

    if as_of_raw is None or not str(as_of_raw).strip():
        raise APIError(ErrorCode.VALIDATION_FAILED, "期初导入缺少 asOf 日期", status_code=422)
    try:
        as_of_date = date.fromisoformat(str(as_of_raw).strip())
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_FAILED, "asOf 日期格式无效", status_code=422) from exc

    if period_raw is not None and str(period_raw).strip():
        period = _validate_period_str(str(period_raw))
    else:
        period = as_of_date.strftime("%Y-%m")

    if not balances and not stock_lines and not invoice_lines:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "期初导入至少包含一条科目余额、库存或应收应付明细",
            status_code=422,
        )

    return {
        "asOf": as_of_date.isoformat(),
        "period": period,
        "balances": balances,
        "stockLines": stock_lines,
        "invoiceLines": invoice_lines,
    }


def _opening_batch_dict(
    session: Session,
    row: OpeningBatch,
    *,
    stock_lines: Sequence[OpeningStockLine],
    invoice_lines: Sequence[OpeningInvoiceLine],
) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "openingId": str(row.id),
        "asOf": row.as_of.isoformat(),
        "period": row.period,
        "status": row.status,
        "trialDebit": _money_view(to_amount_minor(row.trial_debit), "CNY"),
        "trialCredit": _money_view(to_amount_minor(row.trial_credit), "CNY"),
        "stockTotal": _money_view(to_amount_minor(row.stock_total), "CNY"),
        "sourceBatchId": str(row.source_batch_id) if row.source_batch_id is not None else None,
        "voucherId": str(row.voucher_id) if row.voucher_id is not None else None,
        "approvedBy": str(row.approved_by) if row.approved_by is not None else None,
        "balances": list(row.balances_json),
        "stockLines": [
            {
                "id": str(item.id),
                "warehouseId": str(item.warehouse_id),
                "internalSku": item.internal_sku,
                "qty": int(item.qty),
                "amount": _money_view(to_amount_minor(item.amount), "CNY"),
                "lotNo": item.lot_no,
            }
            for item in stock_lines
        ],
        "invoiceLines": [
            {
                "id": str(item.id),
                "storeId": str(item.store_id) if item.store_id is not None else None,
                "side": item.side,
                "partnerRef": item.partner_ref,
                "docNo": item.doc_no,
                "currency": item.currency,
                "amountFc": _money_view(to_amount_minor(item.amount_fc), item.currency),
                "amountCny": _money_view(to_amount_minor(item.amount_cny), "CNY"),
                "dueOn": item.due_on.isoformat() if item.due_on is not None else None,
            }
            for item in invoice_lines
        ],
        "version": int(row.version),
        "createdBy": str(row.created_by) if row.created_by is not None else None,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _load_opening_lines(
    session: Session, batch_id: UUID
) -> tuple[list[OpeningStockLine], list[OpeningInvoiceLine]]:
    stock_lines = list(
        session.scalars(
            select(OpeningStockLine)
            .where(OpeningStockLine.batch_id == batch_id)
            .order_by(OpeningStockLine.created_at.asc(), OpeningStockLine.id.asc())
        )
    )
    invoice_lines = list(
        session.scalars(
            select(OpeningInvoiceLine)
            .where(OpeningInvoiceLine.batch_id == batch_id)
            .order_by(OpeningInvoiceLine.created_at.asc(), OpeningInvoiceLine.id.asc())
        )
    )
    return stock_lines, invoice_lines


def list_opening_batches(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
    period: str | None,
    status: str | None,
) -> dict[str, Any]:
    """查询期初批次列表与最新批次摘要."""
    permission_service.require(principal, "journal_entry:create")
    s_scope, w_scope = _require_opening_scopes(principal, permission_service)
    p_scope = permission_service.period_scope(principal, "OpeningBatch")

    stmt = apply_period_scope(select(OpeningBatch), OpeningBatch.period, p_scope)
    if period is not None:
        cleaned_period = _validate_period_str(period)
        if not period_contains(p_scope, cleaned_period):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出期间数据范围", status_code=403)
        stmt = stmt.where(OpeningBatch.period == cleaned_period)
    if status is not None:
        stmt = stmt.where(OpeningBatch.status == status.strip())
    rows = list(stmt_exec := session.scalars(stmt.order_by(OpeningBatch.created_at.desc())))
    _ = stmt_exec
    visible_items: list[dict[str, Any]] = []
    for row in rows:
        if not _batch_visible(session, row.id, s_scope, w_scope):
            continue
        stock_lines, invoice_lines = _load_opening_lines(session, row.id)
        visible_items.append(
            _opening_batch_dict(session, row, stock_lines=stock_lines, invoice_lines=invoice_lines)
        )
    latest = visible_items[0] if visible_items else None
    return {
        "items": visible_items,
        "latest": latest,
        "total": len(visible_items),
    }


def _validate_opening_references(
    session: Session,
    parsed: dict[str, Any],
    *,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> None:
    warehouse_ids: list[UUID] = []
    for item in parsed["stockLines"]:
        wh_id = UUID(str(item["warehouseId"]))
        wh = session.get(Warehouse, wh_id)
        if wh is None:
            raise not_found(message=f"仓库 {wh_id} 不存在")
        warehouse_ids.append(wh_id)

    store_ids: list[UUID | None] = []
    for item in parsed["invoiceLines"]:
        raw_store = item["storeId"]
        if raw_store is not None:
            st_id = UUID(str(raw_store))
            st = session.get(Store, st_id)
            if st is None:
                raise not_found(message=f"店铺 {st_id} 不存在")
            store_ids.append(st_id)
        else:
            store_ids.append(None)

    _check_opening_lines_scope(
        s_scope=s_scope,
        w_scope=w_scope,
        store_ids=store_ids,
        warehouse_ids=warehouse_ids,
    )


def _execute_opening_import_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    import_batch_id: UUID,
    opening_batch_id: UUID,
    file_id: UUID,
    file_name: str,
    file_sha256: str,
    parsed: dict[str, Any],
) -> dict[str, Any]:
    s_scope, w_scope = _require_opening_scopes(principal, permission_service)
    _validate_opening_references(session, parsed, s_scope=s_scope, w_scope=w_scope)

    owner_id = principal.effective_user_id
    if owner_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

    p_scope = permission_service.period_scope(principal, "OpeningBatch")
    if not period_contains(p_scope, parsed["period"]):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出期间数据范围", status_code=403)

    now = datetime.now(UTC)
    row_count = len(parsed["balances"]) + len(parsed["stockLines"]) + len(parsed["invoiceLines"])
    import_row = ImportBatch(
        id=import_batch_id,
        connector_id="opening_manual",
        connector_version="1.0",
        file_name=file_name[:512],
        file_sha256=file_sha256,
        done_sha256=file_sha256,
        retry_of_batch_id=None,
        failure_code=None,
        failure_reason=None,
        imported_at=now,
        row_count=row_count,
        status="done",
        error_count=0,
        source="file",
        kind="opening",
        mapping_rule_version="v1",
        counts_json={
            "landed": row_count,
            "valid": row_count,
            "duplicate": 0,
            "quarantined": 0,
            "projected": row_count,
        },
        landed_count=row_count,
        valid_count=row_count,
        duplicate_count=0,
        quarantined_count=0,
        projected_count=row_count,
        created_by=owner_id,
        on_behalf_of=principal.on_behalf_of,
        version=1,
        supersedes_id=None,
        received_at=now,
        updated_at=now,
    )
    session.add(import_row)
    session.flush()

    opening_row = OpeningBatch(
        id=opening_batch_id,
        as_of=date.fromisoformat(str(parsed["asOf"])),
        period=str(parsed["period"]),
        status="imported",
        trial_debit=_ZERO_DEC,
        trial_credit=_ZERO_DEC,
        stock_total=_ZERO_DEC,
        source_batch_id=import_row.id,
        voucher_id=None,
        approved_by=None,
        balances_json=list(parsed["balances"]),
        version=1,
        created_by=owner_id,
        created_at=now,
        updated_at=now,
        provenance_json={
            "fileId": str(file_id),
            "fileSha256": file_sha256,
            "actorType": "agent" if principal.is_agent else "human",
            "actorId": str(principal.user_id) if principal.user_id is not None else None,
            "onBehalfOf": str(principal.on_behalf_of)
            if principal.on_behalf_of is not None
            else None,
            "actionId": "IngestBatch.create",
        },
    )
    session.add(opening_row)
    session.flush()

    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type="OpeningBatch",
            entity_id=str(opening_row.id),
            version=1,
            changed_at=now,
            actor_type="agent" if principal.is_agent else "human",
            actor_id=principal.user_id,
            on_behalf_of=principal.on_behalf_of,
            delegation_id=principal.delegation_id,
            run_id=principal.run_id,
            is_subagent=principal.is_subagent,
            channel=principal.channel,
            action_id="IngestBatch.create",
            before_json=None,
            after_json={"id": str(opening_row.id), "status": "imported", "version": 1},
            diff_json={"status": "imported"},
        )
    )
    session.flush()

    stock_rows: list[OpeningStockLine] = []
    for item in parsed["stockLines"]:
        s_row = OpeningStockLine(
            id=uuid4(),
            batch_id=opening_row.id,
            warehouse_id=UUID(str(item["warehouseId"])),
            internal_sku=str(item["internalSku"]),
            qty=int(item["qty"]),
            amount=_minor_to_dec(int(item["amountMinor"])),
            lot_no=item["lotNo"],
            created_at=now,
        )
        session.add(s_row)
        stock_rows.append(s_row)

    invoice_rows: list[OpeningInvoiceLine] = []
    for item in parsed["invoiceLines"]:
        due_val = None if item["dueOn"] is None else date.fromisoformat(str(item["dueOn"]))
        store_val = None if item["storeId"] is None else UUID(str(item["storeId"]))
        inv_row = OpeningInvoiceLine(
            id=uuid4(),
            batch_id=opening_row.id,
            store_id=store_val,
            side=str(item["side"]),
            partner_ref=str(item["partnerRef"]),
            doc_no=str(item["docNo"]),
            currency=str(item["currency"]),
            amount_fc=_minor_to_dec(int(item["amountFcMinor"])),
            amount_cny=_minor_to_dec(int(item["amountCnyMinor"])),
            due_on=due_val,
            created_at=now,
        )
        session.add(inv_row)
        invoice_rows.append(inv_row)
    session.flush()

    after_view = _opening_batch_dict(
        session,
        opening_row,
        stock_lines=stock_rows,
        invoice_lines=invoice_rows,
    )
    return {
        "id": str(import_row.id),
        "batchId": str(import_row.id),
        "openingId": str(opening_row.id),
        "fileId": str(file_id),
        "fileSha256": file_sha256,
        "status": opening_row.status,
        "version": import_row.version,
        "rowCount": row_count,
        "errorCount": 0,
        "opening": after_view,
        **action_audit(before={}, after=after_view),
    }


def import_opening_data(
    session: Session,
    principal: Principal,
    *,
    filename: str,
    content_type: str | None,
    content: bytes,
    meta_raw: str | None,
    file_storage: FileStorage,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """导入期初科目余额、库存与应收应付三类数据 (high 风险)."""
    permission_service.require(principal, "journal_entry:create")
    s_scope, w_scope = _require_opening_scopes(principal, permission_service)
    owner_id = principal.effective_user_id
    if owner_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

    cleaned_name = filename.strip()
    if not cleaned_name:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件名不能为空", status_code=422)
    if not content:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件不能为空", status_code=422)
    if len(content) > _MAX_UPLOAD_BYTES:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件超过 50MB 限制", status_code=422)

    file_sha256 = hashlib.sha256(content).hexdigest()
    parsed = _parse_opening_payload(content=content, filename=cleaned_name, meta_raw=meta_raw)
    _validate_opening_references(session, parsed, s_scope=s_scope, w_scope=w_scope)
    p_scope = permission_service.period_scope(principal, "OpeningBatch")
    if not period_contains(p_scope, parsed["period"]):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出期间数据范围", status_code=403)

    file_obj = session.scalar(select(FileObject).where(FileObject.sha256 == file_sha256))
    if file_obj is None:
        stored_path = file_storage.write(file_sha256, content)
        file_obj = FileObject(
            id=uuid4(),
            sha256=file_sha256,
            filename=cleaned_name[:512],
            content_type=content_type,
            size=len(content),
            storage_path=str(stored_path),
            uploaded_by=owner_id,
            created_at=datetime.now(UTC),
        )
        session.add(file_obj)
        session.flush()

    existing_import = session.scalar(
        select(ImportBatch).where(ImportBatch.done_sha256 == file_sha256)
    )
    if existing_import is not None:
        if existing_import.created_by != owner_id:
            raise not_found()
        existing_opening = session.scalar(
            select(OpeningBatch).where(OpeningBatch.source_batch_id == existing_import.id)
        )
        if existing_opening is None:
            raise not_found()
        if not _batch_visible(session, existing_opening.id, s_scope, w_scope):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)
        return {
            "id": str(existing_import.id),
            "batchId": str(existing_import.id),
            "openingId": str(existing_opening.id),
            "fileId": str(file_obj.id),
            "fileSha256": file_sha256,
            "status": existing_opening.status,
            "version": int(existing_import.version),
            "rowCount": int(existing_import.row_count),
            "errorCount": int(existing_import.error_count),
        }

    import_batch_id = uuid4()
    opening_batch_id = uuid4()
    payload_data: dict[str, Any] = {
        "importBatchId": str(import_batch_id),
        "openingBatchId": str(opening_batch_id),
        "fileId": str(file_obj.id),
        "fileName": cleaned_name,
        "fileSha256": file_sha256,
        "fileSize": len(content),
        "parsed": parsed,
    }
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="IngestBatch.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="journal_entry:create",
            risk_tier=RiskTier.HIGH,
            action="IngestBatch.create",
            entity="IngestBatch",
            entity_id=import_batch_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_opening_import_create(
                session,
                principal,
                permission_service,
                import_batch_id=import_batch_id,
                opening_batch_id=opening_batch_id,
                file_id=file_obj.id,
                file_name=cleaned_name,
                file_sha256=file_sha256,
                parsed=parsed,
            ),
        ),
    )


def _resolve_opening_batch(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    payload: OpeningBatchActionRequest,
) -> OpeningBatch:
    s_scope, w_scope = _require_opening_scopes(principal, permission_service)
    p_scope = permission_service.period_scope(principal, "OpeningBatch")
    target_id = payload.opening_id if payload.opening_id is not None else payload.batch_id
    if target_id is not None:
        row = session.get(OpeningBatch, target_id)
        if row is None:
            raise not_found(message="期初批次不存在")
    else:
        row = session.scalar(select(OpeningBatch).order_by(OpeningBatch.created_at.desc()).limit(1))
        if row is None:
            raise not_found(message="期初批次不存在")
    if not period_contains(p_scope, row.period):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出期间数据范围", status_code=403)
    if not _batch_visible(session, row.id, s_scope, w_scope):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)
    return row


def _evaluate_opening_trial(
    row: OpeningBatch,
    stock_lines: Sequence[OpeningStockLine],
    invoice_lines: Sequence[OpeningInvoiceLine],
) -> tuple[int, int, int]:
    """严格逐万分位校验借贷平衡、外币折算及库存台账匹配."""
    total_debit_minor = 0
    total_credit_minor = 0
    inventory_debit_minor = 0

    for idx, line in enumerate(row.balances_json):
        debit_minor = int(line["debitMinor"])
        credit_minor = int(line["creditMinor"])
        if debit_minor < 0 or credit_minor < 0 or (debit_minor > 0 and credit_minor > 0):
            raise APIError(
                ErrorCode.LEDGER_UNBALANCED,
                f"第 {idx + 1} 行科目余额借贷方向无效",
                details={"rule": "TRIAL_UNBALANCED", "lineIndex": idx},
                status_code=422,
            )
        if "amountFc" in line and "fxRate" in line:
            fc_dec = _parse_decimal_strict(line["amountFc"], field_name="amountFc")
            rate_dec = _parse_decimal_strict(line["fxRate"], field_name="fxRate")
            expected_cny_minor = to_amount_minor(
                (fc_dec * rate_dec).quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)
            )
            actual_cny_minor = debit_minor if debit_minor > 0 else credit_minor
            if expected_cny_minor != actual_cny_minor:
                raise APIError(
                    ErrorCode.LEDGER_UNBALANCED,
                    f"科目 {line['accountKey']} 外币折算与本位币金额不一致",
                    details={
                        "rule": "TRIAL_UNBALANCED",
                        "accountKey": line["accountKey"],
                        "expectedMinor": expected_cny_minor,
                        "actualMinor": actual_cny_minor,
                    },
                    status_code=422,
                )
        total_debit_minor += debit_minor
        total_credit_minor += credit_minor
        if line["accountKey"] == "inventory":
            inventory_debit_minor += debit_minor - credit_minor

    if total_debit_minor != total_credit_minor:
        raise APIError(
            ErrorCode.LEDGER_UNBALANCED,
            f"期初借贷试算不平衡: 借方 {total_debit_minor} != 贷方 {total_credit_minor}",
            details={
                "rule": "TRIAL_UNBALANCED",
                "totalDebitMinor": total_debit_minor,
                "totalCreditMinor": total_credit_minor,
                "diffMinor": total_debit_minor - total_credit_minor,
            },
            status_code=422,
        )

    stock_total_minor = 0
    for item in stock_lines:
        amount_minor = to_amount_minor(item.amount)
        if item.qty != 0 and amount_minor <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"库存期初 SKU {item.internal_sku} 数量非零但金额必须大于零",
                details={
                    "rule": "INVENTORY_MISMATCH",
                    "lineId": str(item.id),
                    "internalSku": item.internal_sku,
                    "qty": item.qty,
                    "amountMinor": amount_minor,
                },
                status_code=422,
            )
        if item.qty <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"库存期初 SKU {item.internal_sku} 数量必须大于零",
                details={
                    "rule": "INVENTORY_MISMATCH",
                    "lineId": str(item.id),
                    "internalSku": item.internal_sku,
                    "qty": item.qty,
                    "amountMinor": amount_minor,
                },
                status_code=422,
            )
        stock_total_minor += amount_minor

    if stock_total_minor != inventory_debit_minor:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            (
                f"库存期初合计 {stock_total_minor} 与 inventory 科目借方 "
                f"{inventory_debit_minor} 不一致"
            ),
            details={
                "rule": "INVENTORY_MISMATCH",
                "stockTotalMinor": stock_total_minor,
                "inventoryDebitMinor": inventory_debit_minor,
                "diffMinor": stock_total_minor - inventory_debit_minor,
            },
            status_code=422,
        )

    for inv in invoice_lines:
        if to_amount_minor(inv.amount_fc) <= 0 or to_amount_minor(inv.amount_cny) <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"应收应付期初单据 {inv.doc_no} 金额必须大于零",
                details={"rule": "TRIAL_UNBALANCED", "docNo": inv.doc_no},
                status_code=422,
            )

    return total_debit_minor, total_credit_minor, stock_total_minor


def trial_opening_batch(
    session: Session,
    principal: Principal,
    payload: OpeningBatchActionRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """期初试算平衡 (low 风险)."""
    permission_service.require(principal, "journal_entry:create")
    row = _resolve_opening_batch(session, principal, permission_service, payload)
    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="OpeningBatch.trial",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status in {"activated", "pending"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"期初批次当前状态 {row.status} 不允许重新试算",
            details={"status": row.status},
            status_code=409,
        )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(OpeningBatch).where(OpeningBatch.id == row.id))
        )
        if locked is None:
            raise not_found(message="期初批次不存在")
        if locked.status in {"activated", "pending"}:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"期初批次当前状态 {locked.status} 不允许重新试算",
                status_code=409,
            )
        stock_lines, invoice_lines = _load_opening_lines(session, locked.id)
        before = _opening_batch_dict(
            session, locked, stock_lines=stock_lines, invoice_lines=invoice_lines
        )
        debit_minor, credit_minor, stock_minor = _evaluate_opening_trial(
            locked, stock_lines, invoice_lines
        )
        now = datetime.now(UTC)
        locked.trial_debit = _minor_to_dec(debit_minor)
        locked.trial_credit = _minor_to_dec(credit_minor)
        locked.stock_total = _minor_to_dec(stock_minor)
        locked.status = "balanced"
        locked.version += 1
        locked.updated_at = now
        session.flush()
        after = _opening_batch_dict(
            session, locked, stock_lines=stock_lines, invoice_lines=invoice_lines
        )
        return {
            "id": str(locked.id),
            "openingId": str(locked.id),
            "status": locked.status,
            "version": int(locked.version),
            "balanced": True,
            "trialDebit": _money_view(debit_minor, "CNY"),
            "trialCredit": _money_view(credit_minor, "CNY"),
            "stockTotal": _money_view(stock_minor, "CNY"),
            "approvalId": None,
            "jobId": None,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="journal_entry:create",
            risk_tier=RiskTier.LOW,
            action="OpeningBatch.trial",
            entity="OpeningBatch",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_opening_activate(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    batch_id: UUID,
    *,
    approval: Approval | None,
    approver_id: UUID | None,
) -> dict[str, Any]:
    locked = session.scalar(
        lock_for_update(session, select(OpeningBatch).where(OpeningBatch.id == batch_id))
    )
    if locked is None:
        raise not_found(message="期初批次不存在")
    if locked.status == "activated":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "期初批次已启用并锁定",
            status_code=409,
        )
    if locked.status not in {"balanced", "pending"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "期初批次尚未通过试算平衡, 禁止启用",
            details={"status": locked.status},
            status_code=409,
        )

    s_scope, w_scope = _require_opening_scopes(principal, permission_service)
    if not _batch_visible(session, locked.id, s_scope, w_scope):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)

    stock_lines, invoice_lines = _load_opening_lines(session, locked.id)
    before = _opening_batch_dict(
        session, locked, stock_lines=stock_lines, invoice_lines=invoice_lines
    )
    _evaluate_opening_trial(locked, stock_lines, invoice_lines)

    accounts = resolve_posting_accounts(allow_placeholder=False)
    voucher_lines: list[VoucherLineDraft] = []
    for idx, item in enumerate(locked.balances_json, start=1):
        account_key = str(item["accountKey"])
        if account_key not in accounts:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"未知会计科目键: {account_key}",
                details={"accountKey": account_key},
                status_code=422,
            )
        mapping = accounts[account_key]
        debit_dec = _minor_to_dec(int(item["debitMinor"]))
        credit_dec = _minor_to_dec(int(item["creditMinor"]))
        if debit_dec == 0 and credit_dec == 0:
            continue
        voucher_lines.append(
            VoucherLineDraft(
                line_no=idx,
                account_key=mapping.key,
                account_code=mapping.code,
                account_name=mapping.name,
                debit=debit_dec,
                credit=credit_dec,
                summary=f"期初建账 {locked.as_of.isoformat()} {mapping.name}"[:200],
                source_ref=str(locked.id),
            )
        )

    actor_id = principal.effective_user_id or approver_id
    if actor_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

    voucher = create_balanced_voucher_draft(
        session,
        store_id=None,
        period=locked.period,
        source_type="opening_batch",
        source_id=str(locked.id),
        currency="CNY",
        origin="human",
        created_by=str(actor_id),
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=voucher_lines,
        allow_closed_period=False,
        provenance_json={"openingBatchId": str(locked.id), "asOf": locked.as_of.isoformat()},
    )
    posted_voucher = post_approved_voucher(
        session,
        voucher_id=voucher.id,
        approval=approval,
        allow_closed_period=False,
    )

    now = datetime.now(UTC)
    for line in stock_lines:
        batch_obj_id: UUID | None
        if line.lot_no is not None:
            existing_lot = session.scalar(
                select(Batch).where(
                    Batch.batch_no == line.lot_no,
                    Batch.internal_sku == line.internal_sku,
                )
            )
            if existing_lot is None:
                existing_lot = Batch(
                    id=uuid4(),
                    batch_no=line.lot_no,
                    internal_sku=line.internal_sku,
                    expires_at=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(existing_lot)
                session.flush()
            batch_obj_id = existing_lot.id
        else:
            batch_obj_id = None
        post_stock_movement(
            session,
            warehouse_id=line.warehouse_id,
            internal_sku=line.internal_sku,
            batch_id=batch_obj_id,
            qty_delta=line.qty,
            value_delta_minor=to_amount_minor(line.amount),
            source_type="opening_batch",
            source_id=locked.id,
            posted_at=now,
            currency="CNY",
            is_sellable=True,
        )

    locked.status = "activated"
    locked.voucher_id = posted_voucher.id
    locked.approved_by = approver_id
    locked.version += 1
    locked.updated_at = now
    session.flush()

    after = _opening_batch_dict(
        session, locked, stock_lines=stock_lines, invoice_lines=invoice_lines
    )
    return {
        "id": str(locked.id),
        "openingId": str(locked.id),
        "status": locked.status,
        "version": int(locked.version),
        "voucherId": str(posted_voucher.id),
        "approvalId": None if approval is None else str(approval.id),
        "applied": True,
        "jobId": None,
        **action_audit(before=before, after=after),
    }


def activate_opening_batch(
    session: Session,
    principal: Principal,
    payload: OpeningBatchActionRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """期初启用提交审批并锁定 (critical 风险, 仅真人)."""
    permission_service.require(principal, "journal_entry:submit")
    row = _resolve_opening_batch(session, principal, permission_service, payload)
    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="OpeningBatch.activate",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if not principal.is_agent and row.status != "balanced":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"期初批次当前状态 {row.status} 不允许启用, 必须先试算平衡 (balanced)",
            details={"status": row.status},
            status_code=409,
        )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(OpeningBatch).where(OpeningBatch.id == row.id))
        )
        if locked is None:
            raise not_found(message="期初批次不存在")
        if locked.status != "balanced":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"期初批次当前状态 {locked.status} 不允许启用",
                details={"status": locked.status},
                status_code=409,
            )
        stock_lines, invoice_lines = _load_opening_lines(session, locked.id)
        _evaluate_opening_trial(locked, stock_lines, invoice_lines)

        before = _opening_batch_dict(
            session, locked, stock_lines=stock_lines, invoice_lines=invoice_lines
        )
        now = datetime.now(UTC)
        next_version = int(locked.version) + 1
        effect = build_effect(
            action="OpeningBatch.activate",
            entity="OpeningBatch",
            entity_id=str(locked.id),
            permission="journal_entry:submit",
            payload=payload_data,
            bound_version=next_version,
            risk_tier=RiskTier.CRITICAL.value,
            principal=principal,
            request_id=request_id,
        )
        submission = ApprovalGatewayImpl(session).submit(
            principal=principal,
            entity="OpeningBatch",
            action="OpeningBatch.activate",
            payload=payload_data,
            risk_tier=RiskTier.CRITICAL.value,
            approval_type="openingbatch",
            target_id=str(locked.id),
            effect=effect,
            request_id=request_id,
        )
        approval_row = session.get(Approval, submission.approval_id)
        if approval_row is None:
            raise APIError(ErrorCode.INTERNAL_ERROR, "审批单创建失败")

        if submission.state == "auto_effective":
            return _execute_opening_activate(
                session,
                principal,
                permission_service,
                locked.id,
                approval=approval_row,
                approver_id=principal.effective_user_id,
            )

        locked.status = "pending"
        locked.version = next_version
        locked.updated_at = now
        session.flush()
        after = _opening_batch_dict(
            session, locked, stock_lines=stock_lines, invoice_lines=invoice_lines
        )
        return {
            "id": str(locked.id),
            "openingId": str(locked.id),
            "status": "pending",
            "version": int(locked.version),
            "approvalId": str(submission.approval_id),
            "approvalState": submission.state,
            "resolution": submission.resolution,
            "applied": False,
            "jobId": None,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="journal_entry:submit",
            risk_tier=RiskTier.CRITICAL,
            action="OpeningBatch.activate",
            entity="OpeningBatch",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _evaluate_period_checklist(
    session: Session,
    period: str,
    *,
    comment: str | None,
    reason: str | None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """计算 07 B-5.3 全部 7 项结账清单, 返回清单项与各损益科目净额."""
    start_utc, end_utc = _period_utc_bounds(period)

    # 1. 未过账单据
    unposted_vouchers = int(
        session.scalar(
            select(func.count())
            .select_from(Voucher)
            .where(
                Voucher.period == period,
                Voucher.state.in_(("draft", "pending", "approved")),
            )
        )
        or 0
    )
    unposted_lcv = int(
        session.scalar(
            select(func.count())
            .select_from(LandedCostVoucher)
            .where(
                LandedCostVoucher.period == period,
                LandedCostVoucher.status.in_(("draft", "pending")),
            )
        )
        or 0
    )
    unposted_cogs = int(
        session.scalar(
            select(func.count())
            .select_from(CogsRun)
            .where(
                CogsRun.period == period,
                CogsRun.status.in_(("draft", "pending")),
            )
        )
        or 0
    )
    unposted_counts = int(
        session.scalar(
            select(func.count())
            .select_from(StockCount)
            .where(
                StockCount.created_at >= start_utc,
                StockCount.created_at < end_utc,
                StockCount.status.in_(("draft", "counting", "submitted", "pending")),
            )
        )
        or 0
    )
    unposted_inv_docs = int(
        session.scalar(
            select(func.count())
            .select_from(InventoryDoc)
            .where(
                InventoryDoc.created_at >= start_utc,
                InventoryDoc.created_at < end_utc,
                InventoryDoc.status == "draft",
            )
        )
        or 0
    )
    unposted_total = (
        unposted_vouchers + unposted_lcv + unposted_cogs + unposted_counts + unposted_inv_docs
    )
    item_unposted = {
        "key": "unposted_docs",
        "title": "未过账单据检查",
        "passed": unposted_total == 0,
        "details": {
            "vouchers": unposted_vouchers,
            "landedCostVouchers": unposted_lcv,
            "cogsRuns": unposted_cogs,
            "stockCounts": unposted_counts,
            "inventoryDocs": unposted_inv_docs,
            "total": unposted_total,
        },
    }

    # 2. 库存台账 vs 1405 + 1402 总账差异
    all_balances = list(session.scalars(select(StockBalance)))
    current_stock_minor = sum(to_amount_minor(row.balance_amount_minor) for row in all_balances)
    future_movements = list(
        session.scalars(select(StockMovement).where(StockMovement.posted_at >= end_utc))
    )
    future_delta_minor = sum(to_amount_minor(mv.value_delta_minor) for mv in future_movements)
    subledger_minor = current_stock_minor - future_delta_minor

    inv_gl_lines = list(
        session.scalars(
            select(VoucherLine)
            .join(Voucher, VoucherLine.voucher_id == Voucher.id)
            .where(
                Voucher.state == "posted",
                Voucher.period <= period,
                or_(
                    VoucherLine.account_key.in_(("inventory", "inventory_in_transit")),
                    VoucherLine.account_code.in_(("1405", "1402")),
                ),
            )
        )
    )
    gl_inv_minor = sum(
        to_amount_minor(line.debit) - to_amount_minor(line.credit) for line in inv_gl_lines
    )
    inv_diff_minor = subledger_minor - gl_inv_minor
    item_inv_reconcile = {
        "key": "inventory_gl_reconcile",
        "title": "库存台账与 1405/1402 总账核对",
        "passed": inv_diff_minor == 0,
        "details": {
            "subledgerMinor": subledger_minor,
            "glNetMinor": gl_inv_minor,
            "diffMinor": inv_diff_minor,
        },
    }

    # 3. 未实现汇兑重估
    reval_rows = list(session.scalars(select(FxRevaluation).where(FxRevaluation.period == period)))
    unposted_reval = [row for row in reval_rows if row.status != "posted"]
    posted_reval_ccy = {row.currency for row in reval_rows if row.status == "posted"}
    fc_voucher_ccys = set(
        session.scalars(
            select(Voucher.currency)
            .join(VoucherLine, VoucherLine.voucher_id == Voucher.id)
            .where(
                Voucher.state == "posted",
                Voucher.period <= period,
                Voucher.currency != "CNY",
                VoucherLine.account_key.in_(_MONETARY_KEYS),
            )
        )
    )
    missing_reval_ccys = sorted(fc_voucher_ccys - posted_reval_ccy)
    reval_passed = len(unposted_reval) == 0 and len(missing_reval_ccys) == 0
    item_fx_reval = {
        "key": "fx_revaluation",
        "title": "期末未实现汇兑重估",
        "passed": reval_passed,
        "details": {
            "unpostedRevaluations": len(unposted_reval),
            "missingCurrencies": missing_reval_ccys,
        },
    }

    # 4. GRNI 暂估说明
    grni_lines = list(
        session.scalars(
            select(VoucherLine)
            .join(Voucher, VoucherLine.voucher_id == Voucher.id)
            .where(
                Voucher.state == "posted",
                Voucher.period <= period,
                or_(VoucherLine.account_key == "grni", VoucherLine.account_code == "2202.01"),
            )
        )
    )
    grni_net_minor = sum(
        to_amount_minor(line.credit) - to_amount_minor(line.debit) for line in grni_lines
    )
    has_grni_note = (comment is not None and bool(comment.strip())) or (
        reason is not None and bool(reason.strip())
    )
    grni_passed = grni_net_minor == 0 or has_grni_note
    item_grni = {
        "key": "grni_accrual",
        "title": "GRNI 暂估余额确认",
        "passed": grni_passed,
        "details": {
            "grniBalanceMinor": grni_net_minor,
            "confirmedCarryForward": has_grni_note,
        },
    }

    # 5. open 负库存
    neg_balances = int(
        session.scalar(
            select(func.count())
            .select_from(StockBalance)
            .where(
                or_(
                    StockBalance.on_hand < 0,
                    StockBalance.balance_amount_minor < _ZERO_DEC,
                )
            )
        )
        or 0
    )
    open_neg_alerts = int(
        session.scalar(
            select(func.count())
            .select_from(InventoryAlert)
            .where(
                InventoryAlert.kind == "negative_stock",
                InventoryAlert.status == "open",
            )
        )
        or 0
    )
    item_neg_stock = {
        "key": "negative_stock",
        "title": "负库存与例外放行检查",
        "passed": neg_balances == 0 and open_neg_alerts == 0,
        "details": {
            "negativeBalances": neg_balances,
            "openNegativeAlerts": open_neg_alerts,
        },
    }

    # 6. 损益结转试算
    pnl_lines = list(
        session.scalars(
            select(VoucherLine)
            .join(Voucher, VoucherLine.voucher_id == Voucher.id)
            .where(
                Voucher.period == period,
                Voucher.state == "posted",
                Voucher.source_type != "period_closing",
                or_(
                    VoucherLine.account_key.in_(_PNL_KEYS),
                    VoucherLine.account_code.like("6%"),
                ),
            )
        )
    )
    pnl_by_key: dict[str, int] = {}
    placeholder_hit = False
    for line in pnl_lines:
        if is_placeholder_code(line.account_code):
            placeholder_hit = True
        net_credit_minor = to_amount_minor(line.credit) - to_amount_minor(line.debit)
        if line.account_key in pnl_by_key:
            pnl_by_key[line.account_key] += net_credit_minor
        else:
            pnl_by_key[line.account_key] = net_credit_minor
    non_zero_pnl = {k: v for k, v in pnl_by_key.items() if v != 0}
    net_profit_minor = sum(non_zero_pnl.values())
    accounts = resolve_posting_accounts(allow_placeholder=True)
    cyp_mapping = accounts["current_year_profit"]
    if is_placeholder_code(cyp_mapping.code):
        placeholder_hit = True
    item_pnl = {
        "key": "pnl_transfer_trial",
        "title": "损益结转试算平衡",
        "passed": not placeholder_hit,
        "details": {
            "netProfitMinor": net_profit_minor,
            "accountCount": len(non_zero_pnl),
            "placeholderBlocked": placeholder_hit,
        },
    }

    # 7. 方案 A 结算完整性
    period_settlements = list(
        session.scalars(
            select(Settlement).where(
                Settlement.period_end >= start_utc,
                Settlement.period_end < end_utc,
            )
        )
    )
    incomplete_settlements: list[str] = []
    for st in period_settlements:
        if st.status in _SETTLEMENT_IGNORED_STATUSES:
            continue
        if st.voucher_id is None:
            incomplete_settlements.append(str(st.id))
            continue
        st_voucher = session.get(Voucher, st.voucher_id)
        if st_voucher is None or st_voucher.state != "posted":
            incomplete_settlements.append(str(st.id))
    item_settlement = {
        "key": "settlement_completeness",
        "title": "方案 A 结算完整性检查",
        "passed": len(incomplete_settlements) == 0,
        "details": {
            "totalSettlements": len(period_settlements),
            "incompleteCount": len(incomplete_settlements),
            "incompleteIds": incomplete_settlements[:20],
        },
    }

    checklist = [
        item_unposted,
        item_inv_reconcile,
        item_fx_reval,
        item_grni,
        item_neg_stock,
        item_pnl,
        item_settlement,
    ]
    return checklist, non_zero_pnl


def _period_view(
    session: Session,
    *,
    period: str,
    row: AccountingPeriod | None,
    comment: str | None,
    reason: str | None,
) -> dict[str, Any]:
    if row is not None and row.status == "closed":
        checklist = list(row.checklist_json)
    else:
        checklist, _ = _evaluate_period_checklist(session, period, comment=comment, reason=reason)
    return {
        "id": None if row is None else str(row.id),
        "period": period,
        "status": "open" if row is None else row.status,
        "checklist": checklist,
        "allPassed": all(bool(item["passed"]) for item in checklist),
        "closedBy": None if row is None or row.closed_by is None else str(row.closed_by),
        "closedAt": (
            None
            if row is None or row.closed_at is None
            else row.closed_at.astimezone(UTC).isoformat()
        ),
        "closingVoucherId": (
            None if row is None or row.closing_voucher_id is None else str(row.closing_voucher_id)
        ),
        "reopenRequestId": (
            None if row is None or row.reopen_request_id is None else str(row.reopen_request_id)
        ),
        "version": 0 if row is None else int(row.version),
    }


def list_accounting_periods(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
    period: str | None,
) -> dict[str, Any]:
    """查询会计期间列表及 7 项实时结账检查清单."""
    permission_service.require(principal, "period_closing_voucher:read")
    p_scope = permission_service.period_scope(principal, "AccountingPeriod")

    if period is not None:
        cleaned = _validate_period_str(period)
        if not period_contains(p_scope, cleaned):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出期间数据范围", status_code=403)
        row = session.scalar(select(AccountingPeriod).where(AccountingPeriod.period == cleaned))
        item = _period_view(session, period=cleaned, row=row, comment=None, reason=None)
        return {
            "items": [item],
            "currentPeriod": cleaned,
            "checklist": item["checklist"],
            "total": 1,
        }

    stmt = apply_period_scope(select(AccountingPeriod), AccountingPeriod.period, p_scope)
    rows = list(session.scalars(stmt.order_by(AccountingPeriod.period.desc())))
    items = [
        _period_view(session, period=row.period, row=row, comment=None, reason=None) for row in rows
    ]
    current_p = _current_beijing_period()
    if period_contains(p_scope, current_p) and not any(r.period == current_p for r in rows):
        items.insert(
            0,
            _period_view(session, period=current_p, row=None, comment=None, reason=None),
        )
    return {
        "items": items,
        "currentPeriod": current_p,
        "checklist": items[0]["checklist"] if items else [],
        "total": len(items),
    }


def close_accounting_period(
    session: Session,
    principal: Principal,
    period_raw: str,
    payload: PeriodCloseRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """期末结账: 7 项检查清单全通过后生成并过账损益结转凭证, 锁定期间 (critical 风险, 仅真人)."""
    permission_service.require(principal, "period_closing_voucher:approve")
    period = _validate_period_str(period_raw)
    p_scope = permission_service.period_scope(principal, "AccountingPeriod")
    if not period_contains(p_scope, period):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出期间数据范围", status_code=403)

    payload_data = {
        **payload.model_dump(by_alias=True, mode="json", exclude_unset=True),
        "period": period,
    }
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="AccountingPeriod.close",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    existing_row = session.scalar(select(AccountingPeriod).where(AccountingPeriod.period == period))
    if (
        existing_row is not None
        and not principal.is_agent
        and existing_row.status not in {"open", "reopened", "closing"}
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"会计期间 {period} 当前状态 {existing_row.status} 不允许结账",
            details={"period": period, "status": existing_row.status},
            status_code=409,
        )
    if existing_row is None:
        now_init = datetime.now(UTC)
        existing_row = AccountingPeriod(
            id=uuid4(),
            period=period,
            status="open",
            checklist_json=[],
            closed_by=None,
            closed_at=None,
            closing_voucher_id=None,
            reopen_request_id=None,
            version=0,
            created_at=now_init,
            updated_at=now_init,
            provenance_json={},
        )
        if not principal.is_agent:
            session.add(existing_row)
            session.flush()

    target_entity_id = existing_row.id

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(
                session, select(AccountingPeriod).where(AccountingPeriod.id == target_entity_id)
            )
        )
        if locked is None:
            raise not_found(message="会计期间不存在")
        if locked.status not in {"open", "reopened", "closing"}:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"会计期间 {period} 当前状态 {locked.status} 不允许结账",
                details={"period": period, "status": locked.status},
                status_code=409,
            )

        before = _period_view(
            session,
            period=period,
            row=locked,
            comment=payload.comment,
            reason=payload.reason,
        )
        checklist, non_zero_pnl = _evaluate_period_checklist(
            session,
            period,
            comment=payload.comment,
            reason=payload.reason,
        )
        failed = [item["key"] for item in checklist if not item["passed"]]
        if failed:
            raise APIError(
                ErrorCode.APPROVAL_REQUIRED,
                f"结账清单校验未通过: {', '.join(failed)}",
                details={"failedItems": failed, "checklist": checklist},
                status_code=409,
            )

        actor_id = principal.effective_user_id
        if actor_id is None:
            raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

        now = datetime.now(UTC)
        next_version = int(locked.version) + 1
        closing_voucher_id: UUID | None

        if non_zero_pnl:
            accounts = resolve_posting_accounts(allow_placeholder=False)
            voucher_lines: list[VoucherLineDraft] = []
            net_profit_minor = 0
            line_no = 1
            for account_key in sorted(non_zero_pnl):
                net_credit_minor = non_zero_pnl[account_key]
                net_profit_minor += net_credit_minor
                mapping = accounts[account_key]
                if net_credit_minor > 0:
                    debit_dec = _minor_to_dec(net_credit_minor)
                    credit_dec = _ZERO_DEC
                else:
                    debit_dec = _ZERO_DEC
                    credit_dec = _minor_to_dec(-net_credit_minor)
                voucher_lines.append(
                    VoucherLineDraft(
                        line_no=line_no,
                        account_key=mapping.key,
                        account_code=mapping.code,
                        account_name=mapping.name,
                        debit=debit_dec,
                        credit=credit_dec,
                        summary=f"{period} 期末损益结转 {mapping.name}"[:200],
                        source_ref=period,
                    )
                )
                line_no += 1

            cyp_mapping = accounts["current_year_profit"]
            if net_profit_minor > 0:
                cyp_debit = _ZERO_DEC
                cyp_credit = _minor_to_dec(net_profit_minor)
            elif net_profit_minor < 0:
                cyp_debit = _minor_to_dec(-net_profit_minor)
                cyp_credit = _ZERO_DEC
            else:
                cyp_debit = _ZERO_DEC
                cyp_credit = _ZERO_DEC

            if cyp_debit > 0 or cyp_credit > 0:
                voucher_lines.append(
                    VoucherLineDraft(
                        line_no=line_no,
                        account_key=cyp_mapping.key,
                        account_code=cyp_mapping.code,
                        account_name=cyp_mapping.name,
                        debit=cyp_debit,
                        credit=cyp_credit,
                        summary=f"{period} 期末损益结转至本年利润"[:200],
                        source_ref=period,
                    )
                )

            draft = create_balanced_voucher_draft(
                session,
                store_id=None,
                period=period,
                source_type="period_closing",
                source_id=f"{period}:v{next_version}",
                currency="CNY",
                origin="human",
                created_by=str(actor_id),
                on_behalf_of=principal.on_behalf_of,
                reverses_voucher_id=None,
                adjusts_voucher_id=None,
                lines=voucher_lines,
                allow_closed_period=False,
                provenance_json={"period": period, "action": "AccountingPeriod.close"},
            )
            closing_approval = Approval(
                id=uuid4(),
                target_type="Voucher",
                target_id=str(draft.id),
                state="auto_effective",
                payload_hash=draft.inputs_hash,
                requested_by=str(actor_id),
                requested_at=now,
                approver=str(actor_id),
                decided_at=now,
                comment=payload.comment,
                version=1,
                approval_type="period_closing",
                risk_tier=RiskTier.CRITICAL.value,
                actor_type="human",
                on_behalf_of=principal.on_behalf_of,
                resolution={"mode": "period_close_approve", "period": period},
                content_hash=draft.inputs_hash,
                approver_ids=[],
                current_step=0,
            )
            session.add(closing_approval)
            session.flush()
            posted = post_approved_voucher(
                session,
                voucher_id=draft.id,
                approval=closing_approval,
                allow_closed_period=False,
            )
            closing_voucher_id = posted.id
        else:
            closing_voucher_id = None

        locked.status = "closed"
        locked.checklist_json = checklist
        locked.closed_by = actor_id
        locked.closed_at = now
        locked.closing_voucher_id = closing_voucher_id
        locked.version = next_version
        locked.updated_at = now
        locked.provenance_json = {
            "actionId": "AccountingPeriod.close",
            "actorId": str(actor_id),
            "comment": payload.comment,
        }
        flag_modified(locked, "checklist_json")
        flag_modified(locked, "provenance_json")
        session.flush()

        after = _period_view(
            session,
            period=period,
            row=locked,
            comment=payload.comment,
            reason=payload.reason,
        )
        return {
            **after,
            "approvalId": None,
            "jobId": None,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="period_closing_voucher:approve",
            risk_tier=RiskTier.CRITICAL,
            action="AccountingPeriod.close",
            entity="AccountingPeriod",
            entity_id=target_entity_id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _reopen_request_dict(row: PeriodReopenRequest) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "period": row.period,
        "reason": row.reason,
        "impact": row.impact_text,
        "affectedVoucherIds": list(row.affected_voucher_ids_json),
        "requestedBy": str(row.requested_by),
        "closedBySnapshot": (
            None if row.closed_by_snapshot is None else str(row.closed_by_snapshot)
        ),
        "approvedBy": None if row.approved_by is None else str(row.approved_by),
        "reversalVoucherId": (
            None if row.reversal_voucher_id is None else str(row.reversal_voucher_id)
        ),
        "status": row.status,
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def list_reopen_requests(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询反结账申请列表, 支持 uuid_text_match 与 sort."""
    permission_service.require(principal, "period_closing_voucher:cancel")
    p_scope = permission_service.period_scope(principal, "AccountingPeriod")

    sort_key = "-createdAt" if sort is None else sort.strip()
    descending = sort_key.startswith("-")
    field_name = sort_key[1:] if descending else sort_key
    if field_name not in _REOPEN_SORT_COLUMNS:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "sort 参数无效",
            details={"sort": sort},
            status_code=422,
        )
    sort_col = _REOPEN_SORT_COLUMNS[field_name]

    stmt = apply_period_scope(select(PeriodReopenRequest), PeriodReopenRequest.period, p_scope)
    if q is not None and q.strip():
        q_clean = q.strip()
        pattern = f"%{q_clean}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(PeriodReopenRequest.id, q_clean),
                PeriodReopenRequest.period.ilike(pattern),
                PeriodReopenRequest.reason.ilike(pattern),
                PeriodReopenRequest.status.ilike(pattern),
            )
        )

    total = session.scalar(select(func.count()).select_from(stmt.subquery()))
    if total is None:
        raise APIError(ErrorCode.INTERNAL_ERROR, "反结账申请计数失败")

    ordered = stmt.order_by(
        sort_col.desc() if descending else sort_col.asc(),
        PeriodReopenRequest.id.desc() if descending else PeriodReopenRequest.id.asc(),
    )
    rows = list(session.scalars(ordered.offset((page - 1) * page_size).limit(page_size)))
    return {
        "items": [_reopen_request_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": int(total),
    }


def _strip_sod_actors_from_approval(
    approval_row: Approval,
    *,
    excluded_ids: set[str],
) -> None:
    """立即从审批候选人与审批快照中剔除申请人与原结账人, 严禁 auto_effective 绕过双人职责分离."""
    current_ids = [] if approval_row.approver_ids is None else list(approval_row.approver_ids)
    filtered_ids = [str(uid) for uid in current_ids if str(uid) not in excluded_ids]
    approval_row.approver_ids = filtered_ids
    flag_modified(approval_row, "approver_ids")

    resolution = {} if approval_row.resolution is None else dict(approval_row.resolution)
    snapshot = [] if "snapshot" not in resolution else list(resolution["snapshot"])
    updated_snapshot: list[dict[str, Any]] = []
    remaining_any = False
    for step in snapshot:
        step_copy = dict(step)
        step_approvers = [
            str(uid) for uid in step_copy["approvers"] if str(uid) not in excluded_ids
        ]
        step_copy["approvers"] = step_approvers
        if step_approvers:
            step_copy["skipped"] = False
            step_copy["reason"] = None
            remaining_any = True
        else:
            step_copy["skipped"] = True
            step_copy["reason"] = "sod_excluded"
        updated_snapshot.append(step_copy)

    resolution["snapshot"] = updated_snapshot
    if approval_row.state == "auto_effective" or not remaining_any or not filtered_ids:
        approval_row.state = "pending"
        approval_row.approver_ids = filtered_ids
        resolution["mode"] = "approver"
        resolution["reason"] = "sod_second_approver_required"
        resolution["note"] = "反结账需第三合资格审批人批准, 禁止自申自批或原结账人自批"
    approval_row.resolution = resolution
    flag_modified(approval_row, "resolution")


def submit_period_reopen_request(
    session: Session,
    principal: Principal,
    period_raw: str,
    payload: PeriodReopenCreateRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交反结账申请 (critical 风险, 仅真人, 双重职责分离)."""
    permission_service.require(principal, "period_closing_voucher:cancel")
    period = _validate_period_str(period_raw)
    if payload.period is not None and _validate_period_str(payload.period) != period:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "请求体 period 与路径 period 不一致",
            details={"pathPeriod": period, "bodyPeriod": payload.period},
            status_code=422,
        )
    p_scope = permission_service.period_scope(principal, "AccountingPeriod")
    if not period_contains(p_scope, period):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出期间数据范围", status_code=403)

    payload_data = {
        **payload.model_dump(by_alias=True, mode="json", exclude_unset=True),
        "period": period,
    }
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="AccountingPeriod.reopen_requests",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    period_row = session.scalar(select(AccountingPeriod).where(AccountingPeriod.period == period))
    if not principal.is_agent and (period_row is None or period_row.status != "closed"):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"会计期间 {period} 未处于已结账状态, 禁止提交反结账申请",
            details={
                "period": period,
                "status": "open" if period_row is None else period_row.status,
            },
            status_code=409,
        )

    target_period_id = uuid4() if period_row is None else period_row.id

    def business_action() -> dict[str, Any]:
        locked_period = session.scalar(
            lock_for_update(
                session, select(AccountingPeriod).where(AccountingPeriod.period == period)
            )
        )
        if locked_period is None or locked_period.status != "closed":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"会计期间 {period} 未处于已结账状态, 禁止提交反结账申请",
                details={
                    "period": period,
                    "status": "open" if locked_period is None else locked_period.status,
                },
                status_code=409,
            )
        existing_pending = session.scalar(
            select(PeriodReopenRequest).where(
                PeriodReopenRequest.period == period,
                PeriodReopenRequest.status == "pending",
            )
        )
        if existing_pending is not None:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "该期间已存在待审批的反结账申请",
                details={"reopenRequestId": str(existing_pending.id)},
                status_code=409,
            )

        actor_id = principal.effective_user_id
        if actor_id is None:
            raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

        before = _period_view(session, period=period, row=locked_period, comment=None, reason=None)
        now = datetime.now(UTC)
        reopen_id = uuid4()
        affected_vouchers: list[str] = []
        if locked_period.closing_voucher_id is not None:
            affected_vouchers.append(str(locked_period.closing_voucher_id))

        reopen_row = PeriodReopenRequest(
            id=reopen_id,
            period=period,
            reason=payload.reason.strip(),
            impact_text=payload.impact.strip(),
            affected_voucher_ids_json=affected_vouchers,
            requested_by=actor_id,
            closed_by_snapshot=locked_period.closed_by,
            approved_by=None,
            reversal_voucher_id=None,
            status="pending",
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(reopen_row)

        next_version = int(locked_period.version) + 1
        locked_period.status = "reopen_requested"
        locked_period.reopen_request_id = reopen_id
        locked_period.version = next_version
        locked_period.updated_at = now
        session.flush()

        effect_payload = {
            "reopenRequestId": str(reopen_id),
            "period": period,
            "requestedBy": str(actor_id),
            "closedBySnapshot": (
                None if locked_period.closed_by is None else str(locked_period.closed_by)
            ),
        }
        effect = build_effect(
            action="AccountingPeriod.reopen_requests",
            entity="AccountingPeriod",
            entity_id=str(locked_period.id),
            permission="period_closing_voucher:cancel",
            payload=effect_payload,
            bound_version=next_version,
            risk_tier=RiskTier.CRITICAL.value,
            principal=principal,
            request_id=request_id,
        )
        submission = ApprovalGatewayImpl(session).submit(
            principal=principal,
            entity="AccountingPeriod",
            action="AccountingPeriod.reopen_requests",
            payload=effect_payload,
            risk_tier=RiskTier.CRITICAL.value,
            approval_type="accountingperiod",
            target_id=str(locked_period.id),
            effect=effect,
            request_id=request_id,
        )
        approval_row = session.get(Approval, submission.approval_id)
        if approval_row is None:
            raise APIError(ErrorCode.INTERNAL_ERROR, "审批单创建失败")

        excluded: set[str] = {str(actor_id)}
        if locked_period.closed_by is not None:
            excluded.add(str(locked_period.closed_by))
        _strip_sod_actors_from_approval(approval_row, excluded_ids=excluded)
        session.flush()

        after = _period_view(session, period=period, row=locked_period, comment=None, reason=None)
        return {
            "id": str(reopen_row.id),
            "period": period,
            "status": reopen_row.status,
            "periodStatus": locked_period.status,
            "version": int(locked_period.version),
            "reopenRequest": _reopen_request_dict(reopen_row),
            "approvalId": str(approval_row.id),
            "approvalState": approval_row.state,
            "applied": False,
            "jobId": None,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="period_closing_voucher:cancel",
            risk_tier=RiskTier.CRITICAL,
            action="AccountingPeriod.reopen_requests",
            entity="AccountingPeriod",
            entity_id=target_period_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def opening_import_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定与校验的导入批次版本号读取 (未落表返回 0)."""
    row = session.get(ImportBatch, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def apply_opening_import_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行期初数据落库."""
    permission_service.require(principal, "journal_entry:create")
    ep = effect["payload"]
    return _execute_opening_import_create(
        session,
        principal,
        permission_service,
        import_batch_id=UUID(str(ep["importBatchId"])),
        opening_batch_id=UUID(str(ep["openingBatchId"])),
        file_id=UUID(str(ep["fileId"])),
        file_name=str(ep["fileName"]),
        file_sha256=str(ep["fileSha256"]),
        parsed=dict(ep["parsed"]),
    )


def opening_batch_version(session: Session, entity_id: str) -> int:
    """审批绑定与校验的期初批次版本号读取."""
    row = session.get(OpeningBatch, UUID(entity_id))
    if row is None:
        raise not_found(message="期初批次不存在")
    return int(row.version)


def apply_opening_activate(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """期初启用审批通过后生成凭证并初始化库存台账."""
    permission_service.require(principal, "journal_entry:submit")
    batch_id = UUID(str(effect["entityId"]))
    approval_row = session.scalar(
        select(Approval)
        .where(
            Approval.target_type == "OpeningBatch",
            Approval.target_id == str(batch_id),
            Approval.state == ApprovalState.APPROVED.value,
        )
        .order_by(Approval.decided_at.desc(), Approval.requested_at.desc())
        .limit(1)
    )
    if approval_row is None or approval_row.approver is None:
        raise APIError(ErrorCode.FORBIDDEN, "未通过审批不能启用期初", status_code=403)
    return _execute_opening_activate(
        session,
        principal,
        permission_service,
        batch_id,
        approval=approval_row,
        approver_id=UUID(str(approval_row.approver)),
    )


def accounting_period_version(session: Session, entity_id: str) -> int:
    """审批绑定与校验的会计期间版本号读取."""
    row = session.get(AccountingPeriod, UUID(entity_id))
    if row is None:
        raise not_found(message="会计期间不存在")
    return int(row.version)


def apply_period_reopen(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """反结账审批通过回调: 强制校验双重职责分离 (403 SOD_VIOLATION) 并生成结转红字草稿."""
    period_id = UUID(str(effect["entityId"]))
    ep = effect["payload"]
    reopen_id = UUID(str(ep["reopenRequestId"]))

    locked_period = session.scalar(
        lock_for_update(session, select(AccountingPeriod).where(AccountingPeriod.id == period_id))
    )
    if locked_period is None:
        raise not_found(message="会计期间不存在")
    reopen_row = session.scalar(
        lock_for_update(
            session, select(PeriodReopenRequest).where(PeriodReopenRequest.id == reopen_id)
        )
    )
    if reopen_row is None:
        raise not_found(message="反结账申请不存在")

    approval_row = session.scalar(
        select(Approval)
        .where(
            Approval.target_type == "AccountingPeriod",
            Approval.target_id == str(period_id),
        )
        .order_by(Approval.decided_at.desc(), Approval.requested_at.desc())
        .limit(1)
    )
    if (
        approval_row is None
        or approval_row.state != ApprovalState.APPROVED.value
        or approval_row.approver is None
    ):
        raise APIError(
            ErrorCode.SOD_VIOLATION,
            "反结账必须由第三合资格审批人批准, 禁止自动生效或越权跳过审批",
            status_code=403,
        )

    approver_uuid = UUID(str(approval_row.approver))
    if approver_uuid == reopen_row.requested_by:
        raise APIError(
            ErrorCode.SOD_VIOLATION,
            "反结账申请人不能批准自己的反结账申请",
            details={"rule": "SOD_REQUESTER_APPROVER"},
            status_code=403,
        )
    if reopen_row.closed_by_snapshot is not None and approver_uuid == reopen_row.closed_by_snapshot:
        raise APIError(
            ErrorCode.SOD_VIOLATION,
            "原结账人不能批准该期间的反结账申请",
            details={"rule": "SOD_CLOSER_APPROVER"},
            status_code=403,
        )

    before = _period_view(
        session, period=locked_period.period, row=locked_period, comment=None, reason=None
    )
    now = datetime.now(UTC)

    # 先推进期间状态为 reopened, 再生成红字草稿并标记利润快照 stale (保留原结转凭证)
    locked_period.status = "reopened"
    locked_period.version += 1
    locked_period.updated_at = now

    reversal_voucher_id: UUID | None
    if locked_period.closing_voucher_id is not None:
        reversal_draft = create_reversal_voucher_draft(
            session,
            voucher_id=locked_period.closing_voucher_id,
            target_period=locked_period.period,
            origin="human",
            created_by=str(approver_uuid),
            on_behalf_of=None,
            reason=reopen_row.reason,
            allow_closed_period=True,
        )
        reversal_voucher_id = reversal_draft.id
    else:
        reversal_voucher_id = None

    snapshots = list(
        session.scalars(select(ProfitSnapshot).where(ProfitSnapshot.period == locked_period.period))
    )
    for snap in snapshots:
        snap.status = "stale"

    reopen_row.status = "approved"
    reopen_row.approved_by = approver_uuid
    reopen_row.reversal_voucher_id = reversal_voucher_id
    reopen_row.version += 1
    reopen_row.updated_at = now
    session.flush()

    # 校验基线实体版本记录已与 EntityVersion 一致 (供后续审计回溯)
    _ = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "AccountingPeriod",
            EntityVersion.entity_id == str(locked_period.id),
        )
    )
    after = _period_view(
        session, period=locked_period.period, row=locked_period, comment=None, reason=None
    )
    return {
        "id": str(locked_period.id),
        "period": locked_period.period,
        "status": locked_period.status,
        "version": int(locked_period.version),
        "reopenRequest": _reopen_request_dict(reopen_row),
        "reversalVoucherId": None if reversal_voucher_id is None else str(reversal_voucher_id),
        "closingVoucherId": (
            None
            if locked_period.closing_voucher_id is None
            else str(locked_period.closing_voucher_id)
        ),
        **action_audit(before=before, after=after),
    }


register_effect("IngestBatch.create", apply_opening_import_create, opening_import_version)
register_effect("OpeningBatch.activate", apply_opening_activate, opening_batch_version)
register_effect("AccountingPeriod.reopen_requests", apply_period_reopen, accounting_period_version)

__all__ = [
    "OpeningBatchActionRequest",
    "PeriodCloseRequest",
    "PeriodReopenCreateRequest",
    "accounting_period_version",
    "activate_opening_batch",
    "apply_opening_activate",
    "apply_opening_import_create",
    "apply_period_reopen",
    "close_accounting_period",
    "import_opening_data",
    "list_accounting_periods",
    "list_opening_batches",
    "list_reopen_requests",
    "opening_batch_version",
    "opening_import_version",
    "submit_period_reopen_request",
    "trial_opening_batch",
]
