"""总账与成本核算服务: 到岸成本分摊、COGS结转、GRNI暂估余额与库存总账核对."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    Batch,
    CogsRun,
    EntityEvent,
    EntityVersion,
    FxRateDaily,
    LandedCostAllocation,
    LandedCostCharge,
    LandedCostVoucher,
    PurchaseReceipt,
    SalesOrder,
    SalesReturn,
    Shipment,
    ShipmentCharge,
    ShipmentLine,
    Sku,
    StockBalance,
    StockMovement,
    Store,
    Supplier,
    Voucher,
    VoucherLine,
    Warehouse,
)
from crosserp.iam.scope import (
    AllStores,
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_store_scope,
    apply_warehouse_scope,
    store_contains,
    warehouse_contains,
)
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
)
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

_BEIJING_TZ = timezone(timedelta(hours=8))
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_POSITIVE_RATE_RE = re.compile(r"^\d+(?:\.\d{1,8})?$")

_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")
_APPROVED_STATES = ("approved", "auto_effective", "initiator_confirmed")
_OUTBOUND_COGS_SOURCE_TYPES = ("sales_order_ship", "sales_return_dispose", "inventory_doc_out")

_ALLOCATION_BASES = frozenset(
    {"chargeable_weight", "actual_weight", "volume", "qty", "value", "custom"}
)
_CHARGE_TYPES = frozenset({"freight", "duty", "customs", "port", "storage", "accessory"})

_SCALE_DECIMAL = Decimal(10000)
_UNIT_COST_QUANTUM = Decimal("0.0001")
_ZERO_UNIT_COST = "0.0000"

_LCV_SORT_COLUMNS: dict[str, Any] = {
    "id": LandedCostVoucher.id,
    "shipmentId": LandedCostVoucher.shipment_id,
    "period": LandedCostVoucher.period,
    "basis": LandedCostVoucher.basis,
    "status": LandedCostVoucher.status,
    "totalCost": LandedCostVoucher.total_cost,
    "version": LandedCostVoucher.version,
    "createdAt": LandedCostVoucher.created_at,
    "updatedAt": LandedCostVoucher.updated_at,
}

_COGS_SORT_COLUMNS: dict[str, Any] = {
    "id": CogsRun.id,
    "storeId": CogsRun.store_id,
    "period": CogsRun.period,
    "status": CogsRun.status,
    "totalCost": CogsRun.total_cost,
    "version": CogsRun.version,
    "createdAt": CogsRun.created_at,
    "updatedAt": CogsRun.updated_at,
}

_GRNI_SORT_COLUMNS: dict[str, Any] = {
    "id": PurchaseReceipt.id,
    "poId": PurchaseReceipt.po_id,
    "supplierId": PurchaseReceipt.supplier_id,
    "warehouseId": PurchaseReceipt.warehouse_id,
    "occurredAt": PurchaseReceipt.occurred_at,
    "estimatedAmount": PurchaseReceipt.base_total_amount,
}


def _strip_required(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_required(value, field_name)


def _round_half_up_fraction(value: Fraction) -> int:
    """对任意 Fraction 执行纯整数四舍五入 (ROUND_HALF_UP)."""
    sign = -1 if value < 0 else 1
    abs_val = abs(value)
    quotient, remainder = divmod(abs_val.numerator, abs_val.denominator)
    if remainder * 2 >= abs_val.denominator:
        quotient += 1
    return sign * quotient


def _compute_moving_avg_unit_cost(balance_amount_minor: int, balance_qty: int) -> str:
    """使用 Decimal 计算展示用移动加权单价, 禁止浮点."""
    if balance_qty <= 0:
        return _ZERO_UNIT_COST
    unit_cost = (Decimal(balance_amount_minor) / (_SCALE_DECIMAL * Decimal(balance_qty))).quantize(
        _UNIT_COST_QUANTUM,
        rounding=ROUND_HALF_UP,
    )
    return format(unit_cost, "f")


def _money_dict(amount_minor: int, currency: str) -> dict[str, Any]:
    return {"amountMinor": amount_minor, "currency": currency}


def _beijing_month_utc_bounds(period: str) -> tuple[datetime, datetime]:
    """将 YYYY-MM 北京时间自然月转换为左闭右开 UTC 区间 [start_utc, end_utc)."""
    if _PERIOD_RE.fullmatch(period) is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "period 必须是合法的 YYYY-MM 期间格式",
            details={"field": "period"},
            status_code=422,
        )
    year_str, month_str = period.split("-", 1)
    year = int(year_str)
    month = int(month_str)
    start_bj = datetime(year, month, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    if month == 12:
        end_bj = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    else:
        end_bj = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    return start_bj.astimezone(UTC), end_bj.astimezone(UTC)


def _current_beijing_period() -> str:
    return datetime.now(_BEIJING_TZ).strftime("%Y-%m")


def _parse_entity_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_input_uuid(raw_id: str, *, field_name: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 必须是合法 UUID",
            details={"field": field_name},
            status_code=422,
        ) from exc


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _cost_scopes(
    principal: Principal,
    permission_service: PermissionService,
    entity: str,
) -> tuple[StoreScope, WarehouseScope]:
    """统一前置校验店铺+仓库双维范围, 遇未实现维度立即返回 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    s_scope = permission_service.store_scope(principal, entity)
    w_scope = permission_service.warehouse_scope(principal, entity)
    return s_scope, w_scope


def _check_period_not_closed(session: Session, period: str) -> None:
    period_row = session.scalar(select(AccountingPeriod).where(AccountingPeriod.period == period))
    if period_row is not None and period_row.status == "closed":
        raise APIError(
            ErrorCode.PERIOD_CLOSED,
            f"会计期间 {period} 已结账",
            details={"period": period},
            status_code=409,
        )


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    *,
    default_ordering: tuple[Any, ...],
    tie_breaker: Any,
) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return default_ordering
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in columns:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = columns[key]
    return (
        column.desc() if descending else column.asc(),
        tie_breaker.desc() if descending else tie_breaker.asc(),
    )


class MoneyInput(CamelModel):
    """金额输入模型 (对应 OpenAPI Money)."""

    amount_minor: StrictInt = Field(alias="amountMinor", gt=0)
    currency: StrictStr = Field(min_length=3, max_length=3)

    @field_validator("amount_minor")
    @classmethod
    def validate_int64(cls, value: int) -> int:
        if value > 2**63 - 1:
            raise ValueError("amountMinor 超出 int64 上限")
        return value

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        if _CURRENCY_RE.fullmatch(value) is None:
            raise ValueError("currency 必须是 3 位大写字母")
        return value


class LandedCostChargeInput(CamelModel):
    """到岸成本费用行输入模型."""

    charge_type: Literal["freight", "duty", "customs", "port", "storage", "accessory"] = Field(
        alias="chargeType"
    )
    amount: MoneyInput
    rate: StrictStr | None = Field(default=None)
    rate_date: date | None = Field(default=None, alias="rateDate")
    basis: (
        Literal["chargeable_weight", "actual_weight", "volume", "qty", "value", "custom"] | None
    ) = Field(default=None)

    @field_validator("rate_date", mode="before")
    @classmethod
    def validate_rate_date(cls, value: Any) -> Any:
        if value is not None:
            if type(value) is not str and type(value) is not date:
                raise ValueError("rateDate 必须是 YYYY-MM-DD 格式的日期字符串")
            if type(value) is str and _DATE_RE.fullmatch(value) is None:
                raise ValueError("rateDate 必须是 YYYY-MM-DD 格式的日期字符串")
        return value


class LandedCostLineInput(CamelModel):
    """到岸成本分摊行输入模型."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    batch_id: StrictStr | None = Field(default=None, alias="batchId", min_length=1, max_length=64)
    warehouse_id: StrictStr | None = Field(
        default=None, alias="warehouseId", min_length=1, max_length=64
    )
    weight: StrictInt | None = Field(default=None)
    qty_total: StrictInt | None = Field(default=None, alias="qtyTotal")
    qty_sold: StrictInt | None = Field(default=None, alias="qtySold")

    @field_validator("internal_sku")
    @classmethod
    def validate_sku(cls, value: str) -> str:
        return _strip_required(value, "internalSku")

    @field_validator("batch_id")
    @classmethod
    def validate_batch_id(cls, value: str | None) -> str | None:
        return _strip_optional(value, "batchId")

    @field_validator("warehouse_id")
    @classmethod
    def validate_warehouse_id(cls, value: str | None) -> str | None:
        return _strip_optional(value, "warehouseId")


class LandedCostVoucherCreateInput(CamelModel):
    """新建到岸成本分摊单请求模型."""

    shipment_id: StrictStr = Field(alias="shipmentId", min_length=1, max_length=64)
    store_id: StrictStr | None = Field(default=None, alias="storeId", min_length=1, max_length=64)
    period: StrictStr | None = Field(default=None, min_length=7, max_length=7)
    basis: Literal["chargeable_weight", "actual_weight", "volume", "qty", "value", "custom"] = (
        Field(default="chargeable_weight")
    )
    charges: list[LandedCostChargeInput] | None = Field(default=None, min_length=1)
    lines: list[LandedCostLineInput] | None = Field(default=None, min_length=1)

    @field_validator("shipment_id")
    @classmethod
    def validate_shipment_id(cls, value: str) -> str:
        return _strip_required(value, "shipmentId")

    @field_validator("store_id")
    @classmethod
    def validate_store_id(cls, value: str | None) -> str | None:
        return _strip_optional(value, "storeId")

    @field_validator("period")
    @classmethod
    def validate_period(cls, value: str | None) -> str | None:
        if value is not None and _PERIOD_RE.fullmatch(value) is None:
            raise ValueError("period 必须是合法的 YYYY-MM 期间格式")
        return value


class LandedCostActionInput(CamelModel):
    """到岸成本分摊单提交审批请求模型 (对应 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class CogsRunCreateInput(CamelModel):
    """运行成本结转请求模型."""

    period: StrictStr = Field(min_length=7, max_length=7)
    store_id: StrictStr | None = Field(default=None, alias="storeId", min_length=1, max_length=64)
    currency: StrictStr = Field(default="CNY", min_length=3, max_length=3)

    @field_validator("period")
    @classmethod
    def validate_period(cls, value: str) -> str:
        if _PERIOD_RE.fullmatch(value) is None:
            raise ValueError("period 必须是合法的 YYYY-MM 期间格式")
        return value

    @field_validator("store_id")
    @classmethod
    def validate_store_id(cls, value: str | None) -> str | None:
        return _strip_optional(value, "storeId")

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        if value != "CNY":
            raise ValueError("成本结转当前仅支持 CNY 本位币")
        return value


def _is_pending_lcv_submit(row: Approval) -> bool:
    if row.state not in _PENDING_APPROVAL_STATES:
        return False
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] == "LandedCostVoucher.submit"
    return False


def has_pending_lcv_submit_approval(session: Session, lcv_id: UUID) -> bool:
    """判断到岸成本分摊单是否存在未决审批."""
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "LandedCostVoucher",
            Approval.target_id == str(lcv_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    return any(_is_pending_lcv_submit(item) for item in approvals)


def _pending_lcv_ids(session: Session, lcv_ids: Sequence[UUID]) -> set[UUID]:
    if not lcv_ids:
        return set()
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "LandedCostVoucher",
            Approval.target_id.in_([str(item) for item in lcv_ids]),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    pending: set[UUID] = set()
    for item in approvals:
        if _is_pending_lcv_submit(item):
            pending.add(UUID(item.target_id))
    return pending


def _load_lcv_charges(session: Session, lcv_id: UUID) -> list[LandedCostCharge]:
    return list(
        session.scalars(
            select(LandedCostCharge)
            .where(LandedCostCharge.lcv_id == lcv_id)
            .order_by(LandedCostCharge.created_at.asc(), LandedCostCharge.id.asc())
        )
    )


def _load_lcv_allocations(session: Session, lcv_id: UUID) -> list[LandedCostAllocation]:
    return list(
        session.scalars(
            select(LandedCostAllocation)
            .where(LandedCostAllocation.lcv_id == lcv_id)
            .order_by(LandedCostAllocation.created_at.asc(), LandedCostAllocation.id.asc())
        )
    )


def _lcv_charge_dict(row: LandedCostCharge) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "chargeType": row.charge_type,
        "currency": row.currency,
        "amountFc": _money_dict(to_amount_minor(row.amount_fc), row.currency),
        "rateText": row.rate_text,
        "amountCny": _money_dict(to_amount_minor(row.amount_cny), "CNY"),
        "basis": row.basis,
    }


def _lcv_allocation_dict(row: LandedCostAllocation, currency: str) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "batchId": None if row.batch_id is None else str(row.batch_id),
        "internalSku": row.internal_sku,
        "warehouseId": str(row.warehouse_id),
        "weight": int(row.weight),
        "qtyTotal": int(row.qty_total),
        "qtySold": int(row.qty_sold),
        "qtyOnHand": int(row.qty_on_hand),
        "allocated": _money_dict(to_amount_minor(row.amount), currency),
        "toStock": _money_dict(to_amount_minor(row.to_stock), currency),
        "toCogs": _money_dict(to_amount_minor(row.to_cogs), currency),
        "tailFlag": bool(row.tail_flag),
    }


def landed_cost_voucher_dict(
    row: LandedCostVoucher,
    charges: Sequence[LandedCostCharge],
    allocations: Sequence[LandedCostAllocation],
    *,
    projected_status: str,
) -> dict[str, Any]:
    """序列化到岸成本分摊单为匹配 OpenAPI LandedCostVoucher 的字典."""
    return {
        "id": str(row.id),
        "shipmentId": str(row.shipment_id),
        "storeId": None if row.store_id is None else str(row.store_id),
        "period": row.period,
        "status": projected_status,
        "docstatus": int(row.docstatus),
        "basis": row.basis,
        "totalCost": _money_dict(to_amount_minor(row.total_cost), row.currency),
        "tailDifference": _money_dict(to_amount_minor(row.tail_difference), row.currency),
        "voucherId": None if row.voucher_id is None else str(row.voucher_id),
        "version": int(row.version),
        "charges": [_lcv_charge_dict(item) for item in charges],
        "lines": [_lcv_allocation_dict(item, row.currency) for item in allocations],
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _ensure_baseline_lcv_entity_version(
    session: Session,
    row: LandedCostVoucher,
    charges: Sequence[LandedCostCharge],
    allocations: Sequence[LandedCostAllocation],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "LandedCostVoucher",
            EntityVersion.entity_id == str(row.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="LandedCostVoucher",
                entity_id=str(row.id),
                version=int(row.version),
                changed_at=row.created_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="LandedCostVoucher.create",
                before_json=None,
                after_json=landed_cost_voucher_dict(
                    row, charges, allocations, projected_status=row.status
                ),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _lcv_in_scope(
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    shipment: Shipment,
    store_id: UUID | None,
) -> bool:
    if isinstance(w_scope, AllWarehouses):
        wh_ok = True
    else:
        wh_ok = warehouse_contains(w_scope, shipment.origin_warehouse_id) and warehouse_contains(
            w_scope, shipment.destination_warehouse_id
        )
    if not wh_ok:
        return False
    return store_id is None or store_contains(s_scope, store_id)


def _require_lcv_scope(
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    shipment: Shipment,
    store_id: UUID | None,
    *,
    for_read: bool,
) -> None:
    if _lcv_in_scope(s_scope, w_scope, shipment, store_id):
        return
    if for_read:
        raise not_found(message="到岸成本分摊单不存在")
    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)


def _lookup_approved_fx_rate(
    session: Session,
    *,
    from_ccy: str,
    rate_date: date | None,
) -> FxRateDaily:
    stmt = select(FxRateDaily).where(
        FxRateDaily.from_ccy == from_ccy,
        FxRateDaily.to_ccy == "CNY",
        FxRateDaily.status.in_(("approved", "effective")),
    )
    if rate_date is not None:
        stmt = stmt.where(FxRateDaily.rate_date == rate_date)
    stmt = stmt.order_by(FxRateDaily.rate_date.desc(), FxRateDaily.updated_at.desc())
    for candidate in session.scalars(stmt):
        if candidate.source == "manual" and (
            candidate.approved_by is None or candidate.approved_by == candidate.requested_by
        ):
            continue
        return candidate
    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        f"外币 {from_ccy} 缺少有效已审批日汇率",
        details={"rule": "FX_RATE_REQUIRED", "currency": from_ccy},
        status_code=422,
    )


def _resolve_lcv_charges(
    session: Session,
    *,
    shipment: Shipment,
    voucher_basis: str,
    input_charges: Sequence[LandedCostChargeInput] | None,
) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    if input_charges is not None:
        for index, item in enumerate(input_charges):
            currency = item.amount.currency
            amount_fc_minor = item.amount.amount_minor
            charge_basis = voucher_basis if item.basis is None else item.basis
            if currency == "CNY":
                if item.rate is not None:
                    raise APIError(
                        ErrorCode.VALIDATION_FAILED,
                        "CNY 费用行不得提供汇率",
                        details={"rule": "RATE_NOT_ACCEPTED", "index": index},
                        status_code=422,
                    )
                amount_cny_minor = amount_fc_minor
                rate_text = "1"
            elif item.rate is not None:
                if _POSITIVE_RATE_RE.fullmatch(item.rate) is None or Decimal(item.rate) <= 0:
                    raise APIError(
                        ErrorCode.VALIDATION_FAILED,
                        "rate 必须是大于 0 且最多 8 位小数的十进制字符串",
                        details={"field": "rate", "index": index},
                        status_code=422,
                    )
                amount_cny_minor = _round_half_up_fraction(
                    Fraction(amount_fc_minor) * Fraction(item.rate)
                )
                rate_text = item.rate
            else:
                fx_row = _lookup_approved_fx_rate(
                    session, from_ccy=currency, rate_date=item.rate_date
                )
                amount_cny_minor = _round_half_up_fraction(
                    Fraction(amount_fc_minor) * Fraction(fx_row.rate_num, fx_row.rate_den)
                )
                rate_dec = Decimal(fx_row.rate_num) / Decimal(fx_row.rate_den)
                rate_text = format(rate_dec, "f")

            resolved.append(
                {
                    "charge_type": item.charge_type,
                    "currency": currency,
                    "amount_fc_minor": amount_fc_minor,
                    "rate_text": rate_text,
                    "amount_cny_minor": amount_cny_minor,
                    "basis": charge_basis,
                }
            )
    else:
        shipment_charges = list(
            session.scalars(
                select(ShipmentCharge)
                .where(ShipmentCharge.shipment_id == shipment.id)
                .order_by(ShipmentCharge.created_at.asc(), ShipmentCharge.id.asc())
            )
        )
        if not shipment_charges:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "运单缺少可分摊的头程费用项",
                details={"rule": "CHARGES_REQUIRED", "shipmentId": str(shipment.id)},
                status_code=422,
            )
        for charge in shipment_charges:
            amount_fc_minor = to_amount_minor(charge.amount_minor)
            if charge.currency == "CNY":
                amount_cny_minor = amount_fc_minor
                rate_text = "1"
            elif charge.fx_rate is not None and charge.fx_rate > 0:
                amount_cny_minor = to_amount_minor(charge.base_amount_minor)
                rate_text = format(charge.fx_rate, "f")
            else:
                fx_row = _lookup_approved_fx_rate(session, from_ccy=charge.currency, rate_date=None)
                amount_cny_minor = _round_half_up_fraction(
                    Fraction(amount_fc_minor) * Fraction(fx_row.rate_num, fx_row.rate_den)
                )
                rate_dec = Decimal(fx_row.rate_num) / Decimal(fx_row.rate_den)
                rate_text = format(rate_dec, "f")
            resolved.append(
                {
                    "charge_type": charge.charge_type,
                    "currency": charge.currency,
                    "amount_fc_minor": amount_fc_minor,
                    "rate_text": rate_text,
                    "amount_cny_minor": amount_cny_minor,
                    "basis": voucher_basis,
                }
            )

    if sum(item["amount_cny_minor"] for item in resolved) <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "到岸成本分摊总额必须大于 0",
            details={"rule": "POOL_AMOUNT_INVALID"},
            status_code=422,
        )
    return resolved


def _resolve_line_weight(
    session: Session,
    *,
    basis: str,
    internal_sku: str,
    qty_total: int,
    batch_id: UUID | None,
    warehouse_id: UUID,
    shipment_line: ShipmentLine | None,
    explicit_weight: int | None,
) -> int:
    if explicit_weight is not None:
        if explicit_weight <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "分摊权重必须为正整数",
                details={"rule": "ALLOCATION_WEIGHT_INVALID", "internalSku": internal_sku},
                status_code=422,
            )
        return explicit_weight

    if basis == "qty":
        if qty_total <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "按数量分摊时件数必须大于 0",
                details={"rule": "ALLOCATION_WEIGHT_INVALID", "internalSku": internal_sku},
                status_code=422,
            )
        return qty_total

    if basis in {"chargeable_weight", "actual_weight"}:
        sku_row = session.scalar(select(Sku).where(Sku.internal_sku == internal_sku).limit(1))
        if sku_row is None or sku_row.weight_kg is None or sku_row.weight_kg <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"SKU {internal_sku} 缺少有效重量权重, 整单拒绝分摊",
                details={"rule": "ALLOCATION_WEIGHT_INVALID", "internalSku": internal_sku},
                status_code=422,
            )
        grams = int(
            (sku_row.weight_kg * Decimal(1000) * Decimal(qty_total)).to_integral_value(
                rounding=ROUND_HALF_UP
            )
        )
        if grams <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"SKU {internal_sku} 计算重量权重非正",
                details={"rule": "ALLOCATION_WEIGHT_INVALID", "internalSku": internal_sku},
                status_code=422,
            )
        return grams

    if basis == "value":
        if shipment_line is not None and shipment_line.move_amount_minor is not None:
            val_minor = to_amount_minor(shipment_line.move_amount_minor)
            if val_minor > 0:
                return val_minor
        batch_key = "" if batch_id is None else str(batch_id)
        bal = session.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == warehouse_id,
                StockBalance.internal_sku == internal_sku,
                StockBalance.batch_key == batch_key,
            )
        )
        if bal is not None and to_amount_minor(bal.balance_amount_minor) > 0:
            return to_amount_minor(bal.balance_amount_minor)
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"SKU {internal_sku} 缺少有效货值权重",
            details={"rule": "ALLOCATION_WEIGHT_INVALID", "internalSku": internal_sku},
            status_code=422,
        )

    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        f"分摊基准 {basis} 下必须显式提供正整数权重",
        details={"rule": "ALLOCATION_WEIGHT_INVALID", "internalSku": internal_sku, "basis": basis},
        status_code=422,
    )


def _resolve_line_sold_on_hand(
    session: Session,
    *,
    shipment: Shipment,
    warehouse_id: UUID,
    internal_sku: str,
    batch_id: UUID | None,
    qty_total: int,
    explicit_qty_sold: int | None,
) -> tuple[int, int]:
    if explicit_qty_sold is not None:
        if explicit_qty_sold < 0 or explicit_qty_sold > qty_total:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "qtySold 必须介于 0 与 qtyTotal 之间",
                details={"field": "qtySold", "internalSku": internal_sku},
                status_code=422,
            )
        return explicit_qty_sold, qty_total - explicit_qty_sold

    batch_key = "" if batch_id is None else str(batch_id)
    bal = session.scalar(
        select(StockBalance).where(
            StockBalance.warehouse_id == warehouse_id,
            StockBalance.internal_sku == internal_sku,
            StockBalance.batch_key == batch_key,
        )
    )
    if bal is None:
        return 0, qty_total
    qty_on_hand = min(qty_total, max(0, int(bal.on_hand)))
    qty_sold = qty_total - qty_on_hand
    return qty_sold, qty_on_hand


def _compute_lcv_allocations(
    session: Session,
    *,
    shipment: Shipment,
    basis: str,
    pool_minor: int,
    input_lines: Sequence[LandedCostLineInput] | None,
    w_scope: WarehouseScope,
) -> tuple[list[dict[str, Any]], int]:
    """按 07 A-5.2 确定性算法执行权重分摊、尾差修正与在库/已售拆分."""
    shipment_lines = list(
        session.scalars(
            select(ShipmentLine)
            .where(ShipmentLine.shipment_id == shipment.id)
            .order_by(ShipmentLine.line_no.asc(), ShipmentLine.id.asc())
        )
    )
    by_key: dict[tuple[str, UUID | None], ShipmentLine] = {
        (line.internal_sku, line.batch_id): line for line in shipment_lines
    }

    raw_specs: list[dict[str, Any]] = []
    if input_lines is not None:
        for index, item in enumerate(input_lines):
            parsed_batch = (
                None
                if item.batch_id is None
                else _parse_input_uuid(item.batch_id, field_name="batchId")
            )
            if parsed_batch is not None:
                batch_row = session.get(Batch, parsed_batch)
                if batch_row is None or batch_row.internal_sku != item.internal_sku:
                    raise APIError(
                        ErrorCode.VALIDATION_FAILED,
                        "分摊行批次不存在或与 SKU 不匹配",
                        details={"field": "lines", "index": index},
                        status_code=422,
                    )
            if item.warehouse_id is not None:
                wh_id = _parse_input_uuid(item.warehouse_id, field_name="warehouseId")
                wh_row = session.get(Warehouse, wh_id)
                if wh_row is None:
                    raise not_found(message="仓库不存在")
                if not warehouse_contains(w_scope, wh_id):
                    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
            else:
                wh_id = shipment.destination_warehouse_id

            key_exact = (item.internal_sku, parsed_batch)
            key_unbatched = (item.internal_sku, None)
            if key_exact in by_key:
                matched_sl = by_key[key_exact]
            elif key_unbatched in by_key:
                matched_sl = by_key[key_unbatched]
            else:
                matched_sl = None
            if item.qty_total is not None:
                qty_total = item.qty_total
            elif matched_sl is not None:
                qty_total = int(matched_sl.qty)
            else:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "分摊行缺少 qtyTotal 且运单无对应明细行",
                    details={"field": "qtyTotal", "index": index},
                    status_code=422,
                )
            if qty_total <= 0:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "qtyTotal 必须为正整数",
                    details={"field": "qtyTotal", "index": index},
                    status_code=422,
                )
            weight = _resolve_line_weight(
                session,
                basis=basis,
                internal_sku=item.internal_sku,
                qty_total=qty_total,
                batch_id=parsed_batch,
                warehouse_id=wh_id,
                shipment_line=matched_sl,
                explicit_weight=item.weight,
            )
            qty_sold, qty_on_hand = _resolve_line_sold_on_hand(
                session,
                shipment=shipment,
                warehouse_id=wh_id,
                internal_sku=item.internal_sku,
                batch_id=parsed_batch,
                qty_total=qty_total,
                explicit_qty_sold=item.qty_sold,
            )
            raw_specs.append(
                {
                    "batch_id": parsed_batch,
                    "internal_sku": item.internal_sku,
                    "warehouse_id": wh_id,
                    "weight": weight,
                    "qty_total": qty_total,
                    "qty_sold": qty_sold,
                    "qty_on_hand": qty_on_hand,
                }
            )
    else:
        if not shipment_lines:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "头程运单无明细行, 无法分摊",
                details={"rule": "SHIPMENT_LINES_REQUIRED"},
                status_code=422,
            )
        for sl in shipment_lines:
            wh_id = shipment.destination_warehouse_id
            qty_total = int(sl.qty)
            weight = _resolve_line_weight(
                session,
                basis=basis,
                internal_sku=sl.internal_sku,
                qty_total=qty_total,
                batch_id=sl.batch_id,
                warehouse_id=wh_id,
                shipment_line=sl,
                explicit_weight=None,
            )
            qty_sold, qty_on_hand = _resolve_line_sold_on_hand(
                session,
                shipment=shipment,
                warehouse_id=wh_id,
                internal_sku=sl.internal_sku,
                batch_id=sl.batch_id,
                qty_total=qty_total,
                explicit_qty_sold=None,
            )
            raw_specs.append(
                {
                    "batch_id": sl.batch_id,
                    "internal_sku": sl.internal_sku,
                    "warehouse_id": wh_id,
                    "weight": weight,
                    "qty_total": qty_total,
                    "qty_sold": qty_sold,
                    "qty_on_hand": qty_on_hand,
                }
            )

    weight_sum = sum(int(item["weight"]) for item in raw_specs)
    if weight_sum <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "分摊总权重必须大于 0",
            details={"rule": "ALLOCATION_WEIGHT_INVALID"},
            status_code=422,
        )

    rounded = [
        _round_half_up_fraction(Fraction(pool_minor * int(item["weight"]), weight_sum))
        for item in raw_specs
    ]
    tail_minor = pool_minor - sum(rounded)
    tail_idx = max(range(len(rounded)), key=lambda idx: (abs(rounded[idx]), idx))

    allocations: list[dict[str, Any]] = []
    for idx, spec in enumerate(raw_specs):
        is_tail = idx == tail_idx and tail_minor != 0
        alloc_minor = rounded[idx] + (tail_minor if idx == tail_idx else 0)
        if alloc_minor < 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "尾差修正导致分摊行金额为负, 整单拒绝",
                details={"rule": "ALLOCATION_NEGATIVE_LINE", "index": idx},
                status_code=422,
            )
        qty_total = int(spec["qty_total"])
        qty_sold = int(spec["qty_sold"])
        to_cogs_minor = _round_half_up_fraction(Fraction(alloc_minor * qty_sold, qty_total))
        to_stock_minor = alloc_minor - to_cogs_minor
        if to_cogs_minor < 0 or to_stock_minor < 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "在库/已售拆分导致行金额为负, 整单拒绝",
                details={"rule": "ALLOCATION_NEGATIVE_LINE", "index": idx},
                status_code=422,
            )
        allocations.append(
            {
                **spec,
                "amount_minor": alloc_minor,
                "to_stock_minor": to_stock_minor,
                "to_cogs_minor": to_cogs_minor,
                "tail_flag": is_tail,
            }
        )
    return allocations, tail_minor


def list_landed_cost_vouchers(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询到岸成本分摊单列表."""
    permission_service.require(principal, "landed_cost_voucher:read")
    s_scope, w_scope = _cost_scopes(principal, permission_service, "LandedCostVoucher")

    statement = select(LandedCostVoucher).join(
        Shipment, Shipment.id == LandedCostVoucher.shipment_id
    )
    if isinstance(w_scope, AllWarehouses):
        pass
    elif not w_scope:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        statement = statement.where(
            Shipment.origin_warehouse_id.in_(w_scope),
            Shipment.destination_warehouse_id.in_(w_scope),
        )
    if isinstance(s_scope, AllStores):
        pass
    elif not s_scope:
        statement = statement.where(LandedCostVoucher.store_id.is_(None))
    else:
        statement = statement.where(
            or_(
                LandedCostVoucher.store_id.is_(None),
                LandedCostVoucher.store_id.in_(s_scope),
            )
        )
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                uuid_text_match(LandedCostVoucher.id, q),
                uuid_text_match(LandedCostVoucher.shipment_id, q),
                LandedCostVoucher.period.ilike(pattern),
                LandedCostVoucher.status.ilike(pattern),
            )
        )

    ordering = _resolve_ordering(
        sort,
        _LCV_SORT_COLUMNS,
        default_ordering=(LandedCostVoucher.created_at.desc(), LandedCostVoucher.id.asc()),
        tie_breaker=LandedCostVoucher.id,
    )
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    pending_ids = _pending_lcv_ids(session, [row.id for row in rows])
    items = [
        landed_cost_voucher_dict(
            row,
            _load_lcv_charges(session, row.id),
            _load_lcv_allocations(session, row.id),
            projected_status="pending" if row.id in pending_ids else row.status,
        )
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def get_landed_cost_voucher(
    session: Session,
    principal: Principal,
    lcv_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单条到岸成本分摊单详情 (范围外单条返回 404)."""
    permission_service.require(principal, "landed_cost_voucher:read")
    s_scope, w_scope = _cost_scopes(principal, permission_service, "LandedCostVoucher")

    lcv_id = _parse_entity_uuid(lcv_id_raw, message="到岸成本分摊单不存在")
    row = session.get(LandedCostVoucher, lcv_id)
    if row is None:
        raise not_found(message="到岸成本分摊单不存在")
    shipment = session.get(Shipment, row.shipment_id)
    if shipment is None:
        raise not_found(message="到岸成本分摊单不存在")
    _require_lcv_scope(s_scope, w_scope, shipment, row.store_id, for_read=True)

    charges = _load_lcv_charges(session, row.id)
    allocations = _load_lcv_allocations(session, row.id)
    projected = "pending" if has_pending_lcv_submit_approval(session, row.id) else row.status
    return landed_cost_voucher_dict(row, charges, allocations, projected_status=projected)


def create_landed_cost_voucher(
    session: Session,
    principal: Principal,
    payload: LandedCostVoucherCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建到岸成本分摊单草稿 (high 风险, 精确分摊与尾差计算)."""
    permission_service.require(principal, "landed_cost_voucher:create")
    s_scope, w_scope = _cost_scopes(principal, permission_service, "LandedCostVoucher")

    shipment_id = _parse_entity_uuid(payload.shipment_id, message="头程运单不存在")
    shipment = session.get(Shipment, shipment_id)
    if shipment is None:
        raise not_found(message="头程运单不存在")

    if payload.store_id is not None:
        store_uuid = _parse_input_uuid(payload.store_id, field_name="storeId")
        store_row = session.get(Store, store_uuid)
        if store_row is None:
            raise not_found(message="店铺不存在")
    else:
        store_uuid = None

    _require_lcv_scope(s_scope, w_scope, shipment, store_uuid, for_read=False)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="LandedCostVoucher.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    resolved_period = _current_beijing_period() if payload.period is None else payload.period
    _check_period_not_closed(session, resolved_period)

    resolved_charges = _resolve_lcv_charges(
        session,
        shipment=shipment,
        voucher_basis=payload.basis,
        input_charges=payload.charges,
    )
    pool_minor = sum(int(item["amount_cny_minor"]) for item in resolved_charges)
    resolved_allocations, tail_minor = _compute_lcv_allocations(
        session,
        shipment=shipment,
        basis=payload.basis,
        pool_minor=pool_minor,
        input_lines=payload.lines,
        w_scope=w_scope,
    )

    lcv_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = LandedCostVoucher(
            id=lcv_id,
            shipment_id=shipment.id,
            store_id=store_uuid,
            period=resolved_period,
            basis=payload.basis,
            status="draft",
            docstatus=0,
            total_cost=Decimal(pool_minor).scaleb(-4),
            tail_difference=Decimal(tail_minor).scaleb(-4),
            currency="CNY",
            voucher_id=None,
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "LandedCostVoucher.create"),
        )
        session.add(row)
        session.flush()

        charge_rows: list[LandedCostCharge] = []
        for item in resolved_charges:
            c_row = LandedCostCharge(
                id=uuid4(),
                lcv_id=row.id,
                charge_type=str(item["charge_type"]),
                currency=str(item["currency"]),
                amount_fc=Decimal(int(item["amount_fc_minor"])).scaleb(-4),
                rate_text=str(item["rate_text"]),
                amount_cny=Decimal(int(item["amount_cny_minor"])).scaleb(-4),
                basis=str(item["basis"]),
                created_at=now,
            )
            charge_rows.append(c_row)
            session.add(c_row)

        alloc_rows: list[LandedCostAllocation] = []
        for item in resolved_allocations:
            a_row = LandedCostAllocation(
                id=uuid4(),
                lcv_id=row.id,
                batch_id=item["batch_id"],
                internal_sku=str(item["internal_sku"]),
                warehouse_id=item["warehouse_id"],
                weight=int(item["weight"]),
                qty_total=int(item["qty_total"]),
                qty_sold=int(item["qty_sold"]),
                qty_on_hand=int(item["qty_on_hand"]),
                amount=Decimal(int(item["amount_minor"])).scaleb(-4),
                to_stock=Decimal(int(item["to_stock_minor"])).scaleb(-4),
                to_cogs=Decimal(int(item["to_cogs_minor"])).scaleb(-4),
                tail_flag=bool(item["tail_flag"]),
                created_at=now,
            )
            alloc_rows.append(a_row)
            session.add(a_row)
        session.flush()

        detail = landed_cost_voucher_dict(row, charge_rows, alloc_rows, projected_status=row.status)
        return {**detail, **action_audit(before=None, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="landed_cost_voucher:create",
            risk_tier=RiskTier.HIGH,
            action="LandedCostVoucher.create",
            entity="LandedCostVoucher",
            entity_id=lcv_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _apply_to_stock_balance_and_movement(
    session: Session,
    *,
    lcv_id: UUID,
    warehouse_id: UUID,
    internal_sku: str,
    batch_id: UUID | None,
    to_stock_minor: int,
    posted_at: datetime,
) -> None:
    """对 to_stock > 0 追加写入目的仓 StockBalance.balance_amount_minor 与只追加 StockMovement."""
    batch_key = "" if batch_id is None else str(batch_id)
    stmt = select(StockBalance).where(
        StockBalance.warehouse_id == warehouse_id,
        StockBalance.internal_sku == internal_sku,
        StockBalance.batch_key == batch_key,
    )
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    balance = session.scalar(stmt)

    if balance is None:
        new_qty = 0
        new_amount = to_stock_minor
        unit_cost_str = _compute_moving_avg_unit_cost(new_amount, new_qty)
        new_amount_dec = Decimal(new_amount).scaleb(-4)
        session.add(
            StockBalance(
                id=uuid4(),
                warehouse_id=warehouse_id,
                internal_sku=internal_sku,
                batch_id=batch_id,
                batch_key=batch_key,
                on_hand=new_qty,
                reserved=0,
                balance_amount_minor=new_amount_dec,
                currency="CNY",
                moving_avg_unit_cost=unit_cost_str,
                is_sellable=True,
                version=1,
                updated_at=posted_at,
            )
        )
        session.flush()
    else:
        new_qty = int(balance.on_hand)
        old_amount = to_amount_minor(balance.balance_amount_minor)
        new_amount = old_amount + to_stock_minor
        unit_cost_str = _compute_moving_avg_unit_cost(new_amount, new_qty)
        new_amount_dec = Decimal(new_amount).scaleb(-4)
        old_version = int(balance.version)
        result = cast(
            CursorResult[Any],
            session.execute(
                update(StockBalance)
                .where(
                    StockBalance.id == balance.id,
                    StockBalance.version == old_version,
                )
                .values(
                    balance_amount_minor=new_amount_dec,
                    moving_avg_unit_cost=unit_cost_str,
                    version=old_version + 1,
                    updated_at=posted_at,
                )
            ),
        )
        if result.rowcount != 1:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "库存结存发生并发变更, 请重试",
                status_code=409,
            )
        session.expire(balance)

    session.add(
        StockMovement(
            id=uuid4(),
            warehouse_id=warehouse_id,
            internal_sku=internal_sku,
            batch_id=batch_id,
            qty_delta=0,
            value_delta_minor=Decimal(to_stock_minor).scaleb(-4),
            currency="CNY",
            balance_qty=new_qty,
            balance_value_minor=new_amount_dec,
            moving_avg_unit_cost=unit_cost_str,
            source_type="landed_cost_voucher",
            source_id=lcv_id,
            posted_at=posted_at,
        )
    )
    session.flush()


def _execute_lcv_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    lcv_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    s_scope, w_scope = _cost_scopes(principal, permission_service, "LandedCostVoucher")
    stmt = select(LandedCostVoucher).where(LandedCostVoucher.id == lcv_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="到岸成本分摊单不存在")
    shipment = session.get(Shipment, row.shipment_id)
    if shipment is None:
        raise not_found(message="头程运单不存在")
    _require_lcv_scope(s_scope, w_scope, shipment, row.store_id, for_read=False)

    if int(row.version) != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(row.version)},
        )
    if row.status not in {"draft", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿或被驳回的到岸成本分摊单可提交过账",
            status_code=409,
        )
    _check_period_not_closed(session, row.period)

    charges = _load_lcv_charges(session, row.id)
    allocations = _load_lcv_allocations(session, row.id)
    if not allocations:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "到岸成本分摊单无分摊明细行",
            status_code=422,
        )
    for alloc in allocations:
        if not warehouse_contains(w_scope, alloc.warehouse_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)

    before = landed_cost_voucher_dict(row, charges, allocations, projected_status=row.status)

    total_to_stock_minor = sum(to_amount_minor(item.to_stock) for item in allocations)
    total_to_cogs_minor = sum(to_amount_minor(item.to_cogs) for item in allocations)
    total_cost_minor = to_amount_minor(row.total_cost)
    if total_to_stock_minor + total_to_cogs_minor != total_cost_minor or total_cost_minor <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "到岸成本分摊金额合计校验失败",
            status_code=422,
        )

    accounts = resolve_posting_accounts(allow_placeholder=False)
    inv_acc = accounts["inventory"]
    cogs_acc = accounts["cogs"]
    clearing_acc = accounts["landed_cost_clearing"]

    voucher_lines: list[VoucherLineDraft] = []
    line_no = 1
    if total_to_stock_minor > 0:
        voucher_lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=inv_acc.key,
                account_code=inv_acc.code,
                account_name=inv_acc.name,
                debit=Decimal(total_to_stock_minor).scaleb(-4),
                credit=Decimal("0"),
                summary=f"到岸成本分摊入库 {row.id}"[:200],
                source_ref=str(row.id),
            )
        )
        line_no += 1
    if total_to_cogs_minor > 0:
        voucher_lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=cogs_acc.key,
                account_code=cogs_acc.code,
                account_name=cogs_acc.name,
                debit=Decimal(total_to_cogs_minor).scaleb(-4),
                credit=Decimal("0"),
                summary=f"到岸成本分摊已售结转 {row.id}"[:200],
                source_ref=str(row.id),
            )
        )
        line_no += 1
    voucher_lines.append(
        VoucherLineDraft(
            line_no=line_no,
            account_key=clearing_acc.key,
            account_code=clearing_acc.code,
            account_name=clearing_acc.name,
            debit=Decimal("0"),
            credit=Decimal(total_cost_minor).scaleb(-4),
            summary=f"到岸成本分摊清算 {row.id}"[:200],
            source_ref=str(row.id),
        )
    )

    origin = "agent" if principal.is_agent else "human"
    created_by = str(principal.effective_user_id)
    voucher = create_balanced_voucher_draft(
        session,
        store_id=row.store_id,
        period=row.period,
        source_type="landed_cost_voucher",
        source_id=str(row.id),
        currency="CNY",
        origin=origin,
        created_by=created_by,
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=voucher_lines,
        allow_closed_period=False,
        provenance_json=_provenance(principal, "LandedCostVoucher.submit"),
    )

    approval_row = session.scalar(
        select(Approval)
        .where(
            Approval.target_type == "LandedCostVoucher",
            Approval.target_id == str(row.id),
            Approval.state.in_(_APPROVED_STATES),
        )
        .order_by(Approval.requested_at.desc(), Approval.id.desc())
        .limit(1)
    )
    post_approved_voucher(
        session,
        voucher_id=voucher.id,
        approval=approval_row,
        allow_closed_period=False,
    )

    now = datetime.now(UTC)
    for alloc in allocations:
        to_stock_minor = to_amount_minor(alloc.to_stock)
        if to_stock_minor > 0:
            _apply_to_stock_balance_and_movement(
                session,
                lcv_id=row.id,
                warehouse_id=alloc.warehouse_id,
                internal_sku=alloc.internal_sku,
                batch_id=alloc.batch_id,
                to_stock_minor=to_stock_minor,
                posted_at=now,
            )

    row.status = "posted"
    row.docstatus = 1
    row.voucher_id = voucher.id
    row.version = int(row.version) + 1
    row.updated_at = now
    session.flush()

    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="inventory.valuation.posted",
            entity_type="LandedCostVoucher",
            entity_id=str(row.id),
            action_id="LandedCostVoucher.submit",
            payload_json={
                "lcvId": str(row.id),
                "voucherId": str(voucher.id),
                "totalCostMinor": total_cost_minor,
                "toStockMinor": total_to_stock_minor,
                "toCogsMinor": total_to_cogs_minor,
            },
            created_at=now,
        )
    )
    session.flush()

    after = landed_cost_voucher_dict(row, charges, allocations, projected_status=row.status)
    return {**after, **action_audit(before=before, after=after)}


def submit_landed_cost_voucher(
    session: Session,
    principal: Principal,
    lcv_id_raw: str,
    payload: LandedCostActionInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交到岸成本分摊单审批 (high 风险, 审批生效后写凭证、更新库存金额并过账)."""
    permission_service.require(principal, "landed_cost_voucher:submit")
    s_scope, w_scope = _cost_scopes(principal, permission_service, "LandedCostVoucher")

    lcv_id = _parse_entity_uuid(lcv_id_raw, message="到岸成本分摊单不存在")
    row = session.get(LandedCostVoucher, lcv_id)
    if row is None:
        raise not_found(message="到岸成本分摊单不存在")
    shipment = session.get(Shipment, row.shipment_id)
    if shipment is None:
        raise not_found(message="头程运单不存在")
    _require_lcv_scope(s_scope, w_scope, shipment, row.store_id, for_read=False)

    allocations = _load_lcv_allocations(session, row.id)
    for alloc in allocations:
        if not warehouse_contains(w_scope, alloc.warehouse_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="LandedCostVoucher.submit",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status not in {"draft", "rejected"} or has_pending_lcv_submit_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前到岸成本分摊单状态不可提交审批",
            status_code=409,
        )
    _check_period_not_closed(session, row.period)

    charges = _load_lcv_charges(session, row.id)
    _ensure_baseline_lcv_entity_version(session, row, charges, allocations)

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="landed_cost_voucher:submit",
            risk_tier=RiskTier.HIGH,
            action="LandedCostVoucher.submit",
            entity="LandedCostVoucher",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_lcv_submit(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=int(row.version),
            ),
        ),
    )


def landed_cost_voucher_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定时的到岸成本分摊单版本号读取."""
    row = session.get(LandedCostVoucher, UUID(entity_id))
    if row is None:
        raise not_found(message="到岸成本分摊单不存在")
    return int(row.version)


def apply_landed_cost_voucher_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 LandedCostVoucher.submit."""
    return _execute_lcv_submit(
        session,
        principal,
        permission_service,
        UUID(effect["entityId"]),
        expected_version=int(effect["boundVersion"]),
    )


def cogs_run_dict(row: CogsRun) -> dict[str, Any]:
    """序列化成本结转运行为 camelCase 字典."""
    return {
        "id": str(row.id),
        "storeId": None if row.store_id is None else str(row.store_id),
        "period": row.period,
        "status": row.status,
        "voucherId": None if row.voucher_id is None else str(row.voucher_id),
        "totalCost": _money_dict(to_amount_minor(row.total_cost), row.currency),
        "lines": list(row.lines_json),
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _collect_period_cogs_movements(
    session: Session,
    *,
    period: str,
    store_id: UUID | None,
    w_scope: WarehouseScope,
) -> tuple[list[dict[str, Any]], int]:
    start_utc, end_utc = _beijing_month_utc_bounds(period)
    stmt = select(StockMovement).where(
        StockMovement.posted_at >= start_utc,
        StockMovement.posted_at < end_utc,
        StockMovement.qty_delta < 0,
        StockMovement.source_type.in_(_OUTBOUND_COGS_SOURCE_TYPES),
    )
    stmt = apply_warehouse_scope(stmt, StockMovement.warehouse_id, w_scope)
    stmt = stmt.order_by(StockMovement.posted_at.asc(), StockMovement.id.asc())
    movements = list(session.scalars(stmt))

    sku_store_map: dict[str, set[UUID]] = {}
    if store_id is not None:
        for sku_val, s_id in session.execute(
            select(Sku.internal_sku, Sku.store_id).where(Sku.store_id.is_not(None))
        ):
            if s_id is not None:
                sku_store_map.setdefault(sku_val, set()).add(s_id)

    matched_lines: list[dict[str, Any]] = []
    total_minor = 0
    for mv in movements:
        if store_id is not None:
            belongs = False
            if mv.source_type == "sales_order_ship":
                order = session.get(SalesOrder, mv.source_id)
                if order is not None:
                    belongs = order.store_id == store_id
                else:
                    belongs = (
                        mv.internal_sku in sku_store_map
                        and store_id in sku_store_map[mv.internal_sku]
                    )
            elif mv.source_type == "sales_return_dispose":
                ret = session.get(SalesReturn, mv.source_id)
                if ret is not None:
                    belongs = ret.store_id == store_id
                else:
                    belongs = (
                        mv.internal_sku in sku_store_map
                        and store_id in sku_store_map[mv.internal_sku]
                    )
            else:
                belongs = (
                    mv.internal_sku in sku_store_map and store_id in sku_store_map[mv.internal_sku]
                )
            if not belongs:
                continue

        cost_minor = abs(to_amount_minor(mv.value_delta_minor))
        total_minor += cost_minor
        matched_lines.append(
            {
                "movementId": str(mv.id),
                "warehouseId": str(mv.warehouse_id),
                "internalSku": mv.internal_sku,
                "batchId": None if mv.batch_id is None else str(mv.batch_id),
                "qty": abs(int(mv.qty_delta)),
                "amount": _money_dict(cost_minor, mv.currency),
                "sourceType": mv.source_type,
                "sourceId": str(mv.source_id),
                "postedAt": mv.posted_at.astimezone(UTC).isoformat(),
            }
        )
    return matched_lines, total_minor


def list_cogs_runs(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询成本结转运行列表."""
    permission_service.require(principal, "stock_ledger:read")
    s_scope, _w_scope = _cost_scopes(principal, permission_service, "CogsRun")

    statement = select(CogsRun)
    if not isinstance(s_scope, AllStores):
        statement = apply_store_scope(statement, CogsRun.store_id, s_scope)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                uuid_text_match(CogsRun.id, q),
                CogsRun.period.ilike(pattern),
                CogsRun.status.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _COGS_SORT_COLUMNS,
        default_ordering=(CogsRun.created_at.desc(), CogsRun.id.asc()),
        tie_breaker=CogsRun.id,
    )
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [cogs_run_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _execute_cogs_run_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    run_id: UUID,
    period: str,
    store_id: UUID | None,
) -> dict[str, Any]:
    s_scope, w_scope = _cost_scopes(principal, permission_service, "CogsRun")
    if store_id is not None:
        if not store_contains(s_scope, store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    elif not isinstance(s_scope, AllStores):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    _check_period_not_closed(session, period)
    store_clause = CogsRun.store_id.is_(None) if store_id is None else CogsRun.store_id == store_id
    existing = session.scalar(
        select(CogsRun).where(store_clause, CogsRun.period == period).limit(1)
    )
    if existing is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"期间 {period} 已存在成本结转运行",
            details={"existingId": str(existing.id), "period": period},
            status_code=409,
        )

    lines_data, total_minor = _collect_period_cogs_movements(
        session, period=period, store_id=store_id, w_scope=w_scope
    )
    if total_minor <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"期间 {period} 无可结转的出库成本流水",
            details={"rule": "COGS_NO_MOVEMENTS", "period": period},
            status_code=422,
        )

    accounts = resolve_posting_accounts(allow_placeholder=True)
    cogs_acc = accounts["cogs"]
    inv_acc = accounts["inventory"]
    amount_dec = Decimal(total_minor).scaleb(-4)
    voucher_lines = (
        VoucherLineDraft(
            line_no=1,
            account_key=cogs_acc.key,
            account_code=cogs_acc.code,
            account_name=cogs_acc.name,
            debit=amount_dec,
            credit=Decimal("0"),
            summary=f"{period} 销售成本结转 {run_id}"[:200],
            source_ref=str(run_id),
        ),
        VoucherLineDraft(
            line_no=2,
            account_key=inv_acc.key,
            account_code=inv_acc.code,
            account_name=inv_acc.name,
            debit=Decimal("0"),
            credit=amount_dec,
            summary=f"{period} 存货出库结转 {run_id}"[:200],
            source_ref=str(run_id),
        ),
    )
    voucher = create_balanced_voucher_draft(
        session,
        store_id=store_id,
        period=period,
        source_type="cogs_run",
        source_id=str(run_id),
        currency="CNY",
        origin="agent" if principal.is_agent else "human",
        created_by=str(principal.effective_user_id),
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=voucher_lines,
        allow_closed_period=False,
        provenance_json=_provenance(principal, "CogsRun.create"),
    )

    now = datetime.now(UTC)
    row = CogsRun(
        id=run_id,
        store_id=store_id,
        period=period,
        status="vouchered",
        voucher_id=voucher.id,
        total_cost=amount_dec,
        currency="CNY",
        lines_json=lines_data,
        version=1,
        created_by=principal.effective_user_id,
        created_at=now,
        updated_at=now,
        provenance_json=_provenance(principal, "CogsRun.create"),
    )
    session.add(row)
    session.flush()

    detail = cogs_run_dict(row)
    return {**detail, **action_audit(before=None, after=detail)}


def create_cogs_run(
    session: Session,
    principal: Principal,
    payload: CogsRunCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """运行成本结转并经 write_service 生成 Dr cogs / Cr inventory 凭证草稿 (high 风险)."""
    permission_service.require(principal, "journal_entry:create")
    s_scope, w_scope = _cost_scopes(principal, permission_service, "CogsRun")

    if payload.store_id is not None:
        store_uuid = _parse_input_uuid(payload.store_id, field_name="storeId")
        if session.get(Store, store_uuid) is None:
            raise not_found(message="店铺不存在")
        if not store_contains(s_scope, store_uuid):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    else:
        store_uuid = None
        if not isinstance(s_scope, AllStores):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="CogsRun.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    _check_period_not_closed(session, payload.period)
    store_clause = (
        CogsRun.store_id.is_(None) if store_uuid is None else CogsRun.store_id == store_uuid
    )
    if session.scalar(select(CogsRun.id).where(store_clause, CogsRun.period == payload.period)):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"期间 {payload.period} 已存在成本结转运行",
            details={"period": payload.period},
            status_code=409,
        )

    _lines, total_minor = _collect_period_cogs_movements(
        session, period=payload.period, store_id=store_uuid, w_scope=w_scope
    )
    if total_minor <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"期间 {payload.period} 无可结转的出库成本流水",
            details={"rule": "COGS_NO_MOVEMENTS", "period": payload.period},
            status_code=422,
        )

    new_run_id = uuid4()
    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="journal_entry:create",
            risk_tier=RiskTier.HIGH,
            action="CogsRun.create",
            entity="CogsRun",
            entity_id=new_run_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_cogs_run_create(
                session,
                principal,
                permission_service,
                run_id=new_run_id,
                period=payload.period,
                store_id=store_uuid,
            ),
        ),
    )


def cogs_run_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定时的成本结转运行版本号读取 (未落表返回 0)."""
    row = session.get(CogsRun, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def apply_cogs_run_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 CogsRun.create."""
    permission_service.require(principal, "journal_entry:create")
    payload = CogsRunCreateInput.model_validate(effect["payload"])
    run_id = UUID(str(effect["entityId"]))
    if session.get(CogsRun, run_id) is not None:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "成本结转运行已存在",
            details={"expectedVersion": effect["boundVersion"], "actualVersion": 1},
        )
    store_uuid = (
        None
        if payload.store_id is None
        else _parse_input_uuid(payload.store_id, field_name="storeId")
    )
    return _execute_cogs_run_create(
        session,
        principal,
        permission_service,
        run_id=run_id,
        period=payload.period,
        store_id=store_uuid,
    )


def list_grni_balances(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """汇总已收货未完全票到冲销的 PurchaseReceipt 暂估余额."""
    permission_service.require(principal, "purchase_receipt:read")
    _s_scope, w_scope = _cost_scopes(principal, permission_service, "LedgerView")

    if isinstance(w_scope, AllWarehouses):
        pass
    elif not w_scope:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}

    statement = (
        select(PurchaseReceipt, Supplier.name, Warehouse.name)
        .join(Supplier, Supplier.id == PurchaseReceipt.supplier_id)
        .join(Warehouse, Warehouse.id == PurchaseReceipt.warehouse_id)
        .where(PurchaseReceipt.status == "confirmed")
    )
    statement = apply_warehouse_scope(statement, PurchaseReceipt.warehouse_id, w_scope)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                uuid_text_match(PurchaseReceipt.id, q),
                uuid_text_match(PurchaseReceipt.po_id, q),
                Supplier.name.ilike(pattern),
                Warehouse.name.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _GRNI_SORT_COLUMNS,
        default_ordering=(PurchaseReceipt.occurred_at.desc(), PurchaseReceipt.id.asc()),
        tie_breaker=PurchaseReceipt.id,
    )
    receipt_rows = session.execute(statement.order_by(*ordering)).all()

    posted_grni_lines = session.execute(
        select(VoucherLine.source_ref, Voucher.source_id, VoucherLine.debit)
        .join(Voucher, Voucher.id == VoucherLine.voucher_id)
        .where(
            Voucher.state == "posted",
            or_(VoucherLine.account_key == "grni", VoucherLine.account_code == "2202.01"),
            VoucherLine.debit > Decimal("0"),
        )
    ).all()

    invoiced_by_receipt: dict[str, int] = {}
    for source_ref, v_source_id, debit_val in posted_grni_lines:
        debit_minor = to_amount_minor(debit_val)
        key = source_ref if source_ref else v_source_id
        if key in invoiced_by_receipt:
            invoiced_by_receipt[key] += debit_minor
        else:
            invoiced_by_receipt[key] = debit_minor

    unmatched_items: list[dict[str, Any]] = []
    for receipt, supplier_name, warehouse_name in receipt_rows:
        estimated_minor = to_amount_minor(receipt.base_total_amount)
        receipt_key = str(receipt.id)
        invoiced_minor = 0
        if receipt_key in invoiced_by_receipt:
            invoiced_minor = invoiced_by_receipt[receipt_key]
        balance_minor = estimated_minor - invoiced_minor
        if balance_minor <= 0:
            continue
        progress = min(
            100,
            0 if estimated_minor <= 0 else (invoiced_minor * 100) // estimated_minor,
        )
        unmatched_items.append(
            {
                "id": str(receipt.id),
                "receiptId": str(receipt.id),
                "poId": str(receipt.po_id),
                "supplierId": str(receipt.supplier_id),
                "supplierName": supplier_name,
                "warehouseId": str(receipt.warehouse_id),
                "warehouseName": warehouse_name,
                "occurredAt": receipt.occurred_at.astimezone(UTC).isoformat(),
                "originalCurrency": receipt.currency,
                "estimatedAmount": _money_dict(estimated_minor, "CNY"),
                "invoicedAmount": _money_dict(invoiced_minor, "CNY"),
                "balanceAmount": _money_dict(balance_minor, "CNY"),
                "offsetProgress": progress,
                "status": "open" if invoiced_minor == 0 else "partial",
            }
        )

    total = len(unmatched_items)
    offset = (page - 1) * page_size
    paged = unmatched_items[offset : offset + page_size]
    return {"items": paged, "page": page, "pageSize": page_size, "total": total}


def list_inventory_reconciliation(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """实时核对库存台账余额与已过账 VoucherLine (1405 inventory + 1402 inventory_in_transit)."""
    permission_service.require(principal, "stock_ledger:report")
    _s_scope, w_scope = _cost_scopes(principal, permission_service, "LedgerView")

    balance_stmt = select(
        StockBalance.warehouse_id,
        Warehouse.name,
        Warehouse.kind,
        StockBalance.balance_amount_minor,
    ).join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
    balance_stmt = apply_warehouse_scope(balance_stmt, StockBalance.warehouse_id, w_scope)

    ledger_inv_minor = 0
    ledger_transit_minor = 0
    wh_breakdown: dict[UUID, dict[str, Any]] = {}
    for wh_id, wh_name, wh_kind, bal_val in session.execute(balance_stmt).all():
        bal_minor = to_amount_minor(bal_val)
        is_transit = wh_kind == "transit" or wh_id == TRANSIT_WAREHOUSE_ID
        if is_transit:
            ledger_transit_minor += bal_minor
        else:
            ledger_inv_minor += bal_minor
        if wh_id not in wh_breakdown:
            wh_breakdown[wh_id] = {
                "warehouseId": str(wh_id),
                "warehouseName": wh_name,
                "warehouseKind": wh_kind,
                "isTransit": is_transit,
                "ledgerBalanceMinor": bal_minor,
            }
        else:
            wh_breakdown[wh_id]["ledgerBalanceMinor"] += bal_minor

    gl_rows = session.execute(
        select(
            VoucherLine.account_key,
            VoucherLine.account_code,
            VoucherLine.debit,
            VoucherLine.credit,
        )
        .join(Voucher, Voucher.id == VoucherLine.voucher_id)
        .where(
            Voucher.state == "posted",
            or_(
                VoucherLine.account_key.in_(("inventory", "inventory_in_transit")),
                VoucherLine.account_code.in_(("1405", "1402")),
            ),
        )
    ).all()

    gl_inv_minor = 0
    gl_transit_minor = 0
    for acc_key, acc_code, debit_val, credit_val in gl_rows:
        net_minor = to_amount_minor(debit_val) - to_amount_minor(credit_val)
        if acc_key == "inventory_in_transit" or acc_code == "1402":
            gl_transit_minor += net_minor
        else:
            gl_inv_minor += net_minor

    inv_diff_minor = ledger_inv_minor - gl_inv_minor
    transit_diff_minor = ledger_transit_minor - gl_transit_minor

    inv_warehouses = [
        {
            "warehouseId": entry["warehouseId"],
            "warehouseName": entry["warehouseName"],
            "warehouseKind": entry["warehouseKind"],
            "ledgerBalance": _money_dict(int(entry["ledgerBalanceMinor"]), "CNY"),
        }
        for entry in wh_breakdown.values()
        if not entry["isTransit"]
    ]
    transit_warehouses = [
        {
            "warehouseId": entry["warehouseId"],
            "warehouseName": entry["warehouseName"],
            "warehouseKind": entry["warehouseKind"],
            "ledgerBalance": _money_dict(int(entry["ledgerBalanceMinor"]), "CNY"),
        }
        for entry in wh_breakdown.values()
        if entry["isTransit"]
    ]

    all_rows: list[dict[str, Any]] = [
        {
            "id": "inventory-1405",
            "accountKey": "inventory",
            "accountCode": "1405",
            "accountName": "库存商品",
            "ledgerBalance": _money_dict(ledger_inv_minor, "CNY"),
            "glBalance": _money_dict(gl_inv_minor, "CNY"),
            "difference": _money_dict(inv_diff_minor, "CNY"),
            "balanced": inv_diff_minor == 0,
            "status": "matched" if inv_diff_minor == 0 else "difference",
            "warehouses": inv_warehouses,
        },
        {
            "id": "inventory_in_transit-1402",
            "accountKey": "inventory_in_transit",
            "accountCode": "1402",
            "accountName": "在途物资",
            "ledgerBalance": _money_dict(ledger_transit_minor, "CNY"),
            "glBalance": _money_dict(gl_transit_minor, "CNY"),
            "difference": _money_dict(transit_diff_minor, "CNY"),
            "balanced": transit_diff_minor == 0,
            "status": "matched" if transit_diff_minor == 0 else "difference",
            "warehouses": transit_warehouses,
        },
    ]

    if q:
        needle = q.casefold()
        all_rows = [
            item
            for item in all_rows
            if needle in str(item["accountKey"]).casefold()
            or needle in str(item["accountCode"]).casefold()
            or needle in str(item["accountName"]).casefold()
            or any(
                needle in str(wh["warehouseName"]).casefold()
                for wh in cast(list[dict[str, Any]], item["warehouses"])
            )
        ]

    if sort is not None and sort != "":
        descending = sort.startswith("-")
        sort_key = sort[1:] if descending else sort
        if sort_key not in {
            "accountCode",
            "accountKey",
            "ledgerBalance",
            "glBalance",
            "difference",
        }:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
        if sort_key in {"ledgerBalance", "glBalance", "difference"}:
            all_rows.sort(
                key=lambda item: int(cast(dict[str, Any], item[sort_key])["amountMinor"]),
                reverse=descending,
            )
        else:
            all_rows.sort(key=lambda item: str(item[sort_key]), reverse=descending)

    total_ledger = ledger_inv_minor + ledger_transit_minor
    total_gl = gl_inv_minor + gl_transit_minor
    total_diff = total_ledger - total_gl

    offset = (page - 1) * page_size
    paged = all_rows[offset : offset + page_size]
    return {
        "items": paged,
        "page": page,
        "pageSize": page_size,
        "total": len(all_rows),
        "summary": {
            "ledgerBalance": _money_dict(total_ledger, "CNY"),
            "glBalance": _money_dict(total_gl, "CNY"),
            "difference": _money_dict(total_diff, "CNY"),
            "balanced": total_diff == 0,
        },
    }


register_effect(
    "LandedCostVoucher.submit",
    apply_landed_cost_voucher_submit,
    landed_cost_voucher_version,
)
register_effect("CogsRun.create", apply_cogs_run_create, cogs_run_version)

__all__ = [
    "CogsRunCreateInput",
    "LandedCostActionInput",
    "LandedCostChargeInput",
    "LandedCostLineInput",
    "LandedCostVoucherCreateInput",
    "MoneyInput",
    "apply_cogs_run_create",
    "apply_landed_cost_voucher_submit",
    "cogs_run_dict",
    "cogs_run_version",
    "create_cogs_run",
    "create_landed_cost_voucher",
    "get_landed_cost_voucher",
    "has_pending_lcv_submit_approval",
    "landed_cost_voucher_dict",
    "landed_cost_voucher_version",
    "list_cogs_runs",
    "list_grni_balances",
    "list_inventory_reconciliation",
    "list_landed_cost_vouchers",
    "submit_landed_cost_voucher",
]
