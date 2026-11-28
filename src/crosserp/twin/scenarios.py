"""数字孪生快照、推演副本、基线对比、转草稿与归档领域服务."""

# 统一错误消息与实体目录说明沿用项目中文口径.
# ruff: noqa: RUF001

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import ConfigDict, Field, StrictInt, StrictStr, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import lock_for_update
from crosserp.db.schema import (
    CashTransaction,
    DemandFactor,
    EntityVersion,
    InventoryDoc,
    InventoryDocLine,
    Listing,
    MappingRule,
    PurchaseOrder,
    PurchaseOrderLine,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    SalesOrder,
    SalesOrderLine,
    Sku,
    StockBalance,
    StockCount,
    StockCountLine,
    Store,
    Supplier,
    TwinScenario,
    TwinSnapshot,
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
    resolve_posting_accounts,
)
from crosserp.ontology.catalog import ActionTypeDef, load_catalog
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import (
    ActionDispatcher,
    AutonomyDecision,
    RiskTier,
    action_audit,
    can_ai_execute,
)
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionDenied, PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

_CATALOG = load_catalog()
_BASE_CURRENCY = "CNY"
_DEFAULT_HORIZON_DAYS = 30
_DEFAULT_FEE_RATE = Decimal("0.1500")
_DEFAULT_PRICE = Decimal("100.0000")
_DEFAULT_UNIT_COST = Decimal("40.0000")
_DEFAULT_DAILY_SALES = Decimal("1.0000")
_MINOR_QUANTUM = Decimal("0.0001")

_ALLOWED_SNAPSHOT_KINDS = frozenset({"daily", "period_close", "event", "manual"})
_FORBIDDEN_SIMULATE_PREFIXES = ("Voucher.",)
_FORBIDDEN_SIMULATE_ACTIONS = frozenset(
    {
        "AccountingPeriod.close",
        "AccountingPeriod.reopen",
        "AccountingPeriod.reopen_requests",
        "ExpenseClaim.pay",
        "EmployeeAdvance.pay",
        "EmployeeAdvance.repay",
        "Clearing.submit",
        "Clearing.post",
        "InventoryDoc.post",
        "InventoryDoc.reverse",
        "StockCount.post",
        "PurchaseReceipt.post",
        "OpeningBatch.activate",
        "VatReturn.submit",
        "ExportRebateCase.submit",
        "ExportRebateCase.receive_refund",
    }
)
_FORBIDDEN_SIMULATE_VERBS = frozenset(
    {"post", "pay", "repay", "close", "reverse", "void", "export", "send", "activate"}
)


class TwinSnapshotCreateInput(CamelModel):
    """手动打快照请求模型(兼容 OpenAPI Record)."""

    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        extra="allow",
    )

    kind: Literal["daily", "period_close", "event", "manual"] = Field(default="manual")
    as_of: datetime | None = Field(default=None, alias="asOf")
    scope: list[StrictStr] | None = Field(default=None)

    @field_validator("as_of", mode="before")
    @classmethod
    def _reject_numeric_as_of(cls, value: Any) -> Any:
        if type(value) in {int, float, bool}:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "asOf 必须是合法 ISO-8601 日期时间字符串",
                details={"field": "asOf"},
                status_code=422,
            )
        return value

    @field_validator("as_of")
    @classmethod
    def _require_aware_as_of(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "asOf 必须包含时区信息",
                details={"field": "asOf"},
                status_code=422,
            )
        return None if value is None else value.astimezone(UTC)


class TwinScenarioCreateInput(CamelModel):
    """新建推演副本请求模型(对应 OpenAPI TwinScenarioCreate)."""

    name: StrictStr = Field(min_length=1, max_length=128)
    base_snapshot_id: StrictStr | None = Field(default=None, alias="baseSnapshotId", max_length=64)
    assumptions: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("推演名称不能为空")
        return cleaned


class TwinSimulatedActionInput(CamelModel):
    """单条模拟动作入参(对应 OpenAPI TwinSimulateInput.actions[])."""

    action_id: StrictStr = Field(alias="actionId", min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("action_id")
    @classmethod
    def _validate_action_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("actionId 不能为空")
        return cleaned


class TwinSimulateInput(CamelModel):
    """在推演副本上模拟实体动作请求模型(对应 OpenAPI TwinSimulateInput)."""

    actions: list[TwinSimulatedActionInput] = Field(min_length=1)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class TwinPromoteInput(CamelModel):
    """将选定模拟动作转为真实草稿请求模型(对应 OpenAPI TwinPromoteInput)."""

    action_indexes: list[StrictInt] = Field(alias="actionIndexes", min_length=1)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("action_indexes")
    @classmethod
    def _validate_indexes(cls, value: list[int]) -> list[int]:
        seen: set[int] = set()
        for idx in value:
            if idx < 0:
                raise ValueError("actionIndexes 不得包含负数")
            if idx in seen:
                raise ValueError("actionIndexes 不得包含重复下标")
            seen.add(idx)
        return value


class TwinActionInput(CamelModel):
    """归档等通用动作请求模型(对应 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class _TwinUndoRestore:
    """兼容平台 UndoRestoreRegistry 协议, 为 TwinSnapshot/TwinScenario 提供本地支持."""

    def supports(self, entity_type: str) -> bool:
        if entity_type in {"TwinSnapshot", "TwinScenario"}:
            return True
        return CATALOG_UNDO_RESTORE.supports(entity_type)

    def restorable_fields(self, entity_type: str) -> frozenset[str]:
        if entity_type == "TwinScenario":
            return frozenset({"status", "assumptions", "simulatedActions", "results"})
        if entity_type == "TwinSnapshot":
            return frozenset()
        return CATALOG_UNDO_RESTORE.restorable_fields(entity_type)

    def restore(
        self, session: Session, entity_type: str, entity_id: str, before: dict[str, Any]
    ) -> None:
        if entity_type == "TwinScenario":
            row = session.get(TwinScenario, UUID(entity_id))
            if row is None:
                raise not_found(message="推演场景不存在")
            if row.status in {"promoted", "archived"}:
                raise APIError(
                    ErrorCode.SCENARIO_READ_ONLY,
                    "已转草稿或已归档的推演场景不可回退",
                    status_code=409,
                )
            if "status" in before:
                row.status = str(before["status"])
            if "assumptions" in before:
                row.assumptions_json = dict(before["assumptions"])
                flag_modified(row, "assumptions_json")
            if "simulatedActions" in before:
                row.simulated_actions_json = list(before["simulatedActions"])
                flag_modified(row, "simulated_actions_json")
            if "results" in before:
                row.results_json = dict(before["results"])
                flag_modified(row, "results_json")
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


_TWIN_UNDO_RESTORE = _TwinUndoRestore()


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    return make_action_dispatcher(
        session,
        permission_service,
        undo_restore=_TWIN_UNDO_RESTORE,
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _parse_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id.strip())
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_input_uuid(raw_id: str, *, field_name: str) -> UUID:
    try:
        return UUID(raw_id.strip())
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 必须是合法 UUID",
            details={"field": field_name},
            status_code=422,
        ) from exc


def _parse_decimal(value: Any, *, field_name: str) -> Decimal:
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
                ErrorCode.VALIDATION_FAILED,
                f"{field_name} 必须是有限数值",
                details={"field": field_name},
                status_code=422,
            )
        return value
    if type(value) is str:
        cleaned = value.strip()
        if not cleaned:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"{field_name} 不能为空",
                details={"field": field_name},
                status_code=422,
            )
        try:
            parsed = Decimal(cleaned)
        except InvalidOperation as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"{field_name} 数值格式非法",
                details={"field": field_name},
                status_code=422,
            ) from exc
        if not parsed.is_finite():
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"{field_name} 必须是有限数值",
                details={"field": field_name},
                status_code=422,
            )
        return parsed
    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        f"{field_name} 必须是十进制字符串或整数",
        details={"field": field_name},
        status_code=422,
    )


def _validate_no_float(value: Any, *, path: str) -> None:
    if type(value) is float:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "禁止传入浮点数, 请使用整数或十进制字符串",
            details={"field": path},
            status_code=422,
        )
    if type(value) is dict:
        for k, v in value.items():
            _validate_no_float(v, path=f"{path}.{k}")
    elif type(value) is list:
        for idx, item in enumerate(value):
            _validate_no_float(item, path=f"{path}[{idx}]")


def _quantize_4(value: Decimal) -> Decimal:
    return value.quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)


def _format_dec_4(value: Decimal) -> str:
    return format(_quantize_4(value), "f")


def _money_obj(amount_minor: int, currency: str) -> dict[str, Any]:
    return {"amountMinor": int(amount_minor), "currency": currency}


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _require_effective_user_id(principal: Principal) -> UUID:
    user_id = principal.effective_user_id
    if user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    return user_id


def _check_twin_scopes(
    principal: Principal, permission_service: PermissionService, entity: str
) -> tuple[StoreScope, WarehouseScope]:
    s_scope = permission_service.store_scope(principal, entity)
    w_scope = permission_service.warehouse_scope(principal, entity)
    return s_scope, w_scope


def _resolve_requested_scope(
    requested_scope: list[str] | None,
    *,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> tuple[list[str], StoreScope, WarehouseScope]:
    if requested_scope is None or len(requested_scope) == 0:
        labels: list[str] = []
        if isinstance(s_scope, AllStores):
            labels.append("stores:all")
        else:
            for sid_str in sorted(str(item) for item in s_scope):
                labels.append(f"store:{sid_str}")
        if isinstance(w_scope, AllWarehouses):
            labels.append("warehouses:all")
        else:
            for wid_str in sorted(str(item) for item in w_scope):
                labels.append(f"warehouse:{wid_str}")
        return labels, s_scope, w_scope

    selected_stores: set[UUID] = set()
    selected_warehouses: set[UUID] = set()
    normalized: list[str] = []
    for raw_item in requested_scope:
        token = raw_item.strip()
        if not token:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "scope 项不能为空",
                details={"field": "scope"},
                status_code=422,
            )
        if token == "all":
            if not isinstance(s_scope, AllStores) or not isinstance(w_scope, AllWarehouses):
                raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)
            normalized.append("all")
            continue
        if token.startswith("store:"):
            sid = _parse_input_uuid(token[6:], field_name="scope")
            if not store_contains(s_scope, sid):
                raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
            selected_stores.add(sid)
            normalized.append(f"store:{sid}")
            continue
        if token.startswith("warehouse:"):
            wid = _parse_input_uuid(token[10:], field_name="scope")
            if not warehouse_contains(w_scope, wid):
                raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
            selected_warehouses.add(wid)
            normalized.append(f"warehouse:{wid}")
            continue
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的 scope 标记: {token}",
            details={"field": "scope", "token": token},
            status_code=422,
        )

    eff_store: StoreScope = frozenset(selected_stores) if selected_stores else s_scope
    eff_wh: WarehouseScope = frozenset(selected_warehouses) if selected_warehouses else w_scope
    return normalized, eff_store, eff_wh


def _collect_baseline_state(
    session: Session,
    *,
    as_of: datetime,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    assumptions: Mapping[str, Any],
) -> dict[str, Any]:
    """只读采集当前真实库基线状态, 严格遵循数据范围且零写入."""
    horizon_days = _DEFAULT_HORIZON_DAYS
    if "horizonDays" in assumptions and assumptions["horizonDays"] is not None:
        raw_h = assumptions["horizonDays"]
        if type(raw_h) is not int or raw_h < 1 or raw_h > 366:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "horizonDays 必须是 1..366 的整数",
                details={"field": "assumptions.horizonDays"},
                status_code=422,
            )
        horizon_days = raw_h

    currency = _BASE_CURRENCY
    if "currency" in assumptions and assumptions["currency"] is not None:
        raw_ccy = assumptions["currency"]
        if type(raw_ccy) is not str or len(raw_ccy.strip()) != 3:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "currency 必须是 3 位币种代码",
                details={"field": "assumptions.currency"},
                status_code=422,
            )
        currency = raw_ccy.strip().upper()

    wh_stmt = apply_warehouse_scope(
        select(StockBalance).where(StockBalance.warehouse_id != TRANSIT_WAREHOUSE_ID),
        StockBalance.warehouse_id,
        w_scope,
    )
    balances = list(session.scalars(wh_stmt.order_by(StockBalance.id.asc())))

    total_stock_qty = 0
    total_stock_value = Decimal("0.0000")
    visible_warehouse_ids: set[str] = set()
    for bal in balances:
        total_stock_qty += int(bal.on_hand)
        unit_cost = Decimal(bal.moving_avg_unit_cost)
        total_stock_value += Decimal(int(bal.on_hand)) * unit_cost
        visible_warehouse_ids.add(str(bal.warehouse_id))

    avg_unit_cost = _DEFAULT_UNIT_COST
    if total_stock_qty > 0 and total_stock_value > Decimal("0"):
        avg_unit_cost = _quantize_4(total_stock_value / Decimal(total_stock_qty))

    listing_stmt = apply_store_scope(
        select(Listing).where(Listing.status == "active"),
        Listing.store_id,
        s_scope,
    )
    listings = list(session.scalars(listing_stmt.order_by(Listing.id.asc())))
    visible_store_ids: set[str] = {str(item.store_id) for item in listings}

    avg_price = _DEFAULT_PRICE
    if listings:
        total_price = sum((Decimal(item.price) for item in listings), Decimal("0.0000"))
        avg_price = _quantize_4(total_price / Decimal(len(listings)))

    window_start = as_of - timedelta(days=30)
    order_stmt = apply_store_scope(
        select(SalesOrderLine.qty, SalesOrder.store_id)
        .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
        .where(
            SalesOrder.ordered_at >= window_start,
            SalesOrder.ordered_at <= as_of,
            SalesOrder.status != "cancelled",
        ),
        SalesOrder.store_id,
        s_scope,
    )
    order_rows = session.execute(order_stmt).all()
    sold_30d = 0
    for qty, st_id in order_rows:
        sold_30d += int(qty)
        visible_store_ids.add(str(st_id))

    if "dailySalesQty" in assumptions and assumptions["dailySalesQty"] is not None:
        daily_sales_qty = _parse_decimal(
            assumptions["dailySalesQty"], field_name="assumptions.dailySalesQty"
        )
        if daily_sales_qty <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "dailySalesQty 必须大于 0",
                details={"field": "assumptions.dailySalesQty"},
                status_code=422,
            )
    elif sold_30d > 0:
        daily_sales_qty = _quantize_4(Decimal(sold_30d) / Decimal(30))
    else:
        daily_sales_qty = _DEFAULT_DAILY_SALES

    fee_rate = _DEFAULT_FEE_RATE
    if "feeRate" in assumptions and assumptions["feeRate"] is not None:
        fee_rate = _parse_decimal(assumptions["feeRate"], field_name="assumptions.feeRate")
        if fee_rate < 0 or fee_rate >= 1:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "feeRate 必须在 [0, 1) 区间",
                details={"field": "assumptions.feeRate"},
                status_code=422,
            )

    cash_stmt = apply_store_scope(
        select(CashTransaction.base_amount, CashTransaction.store_id).where(
            CashTransaction.value_date <= as_of.date()
        ),
        CashTransaction.store_id,
        s_scope,
    )
    cash_rows = session.execute(cash_stmt).all()
    base_cash = Decimal("0.0000")
    for amt, cash_store_id in cash_rows:
        base_cash += Decimal(amt)
        if cash_store_id is not None:
            visible_store_ids.add(str(cash_store_id))

    if "initialCashMinor" in assumptions and assumptions["initialCashMinor"] is not None:
        raw_cash_minor = assumptions["initialCashMinor"]
        if type(raw_cash_minor) is not int:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "initialCashMinor 必须是整数",
                details={"field": "assumptions.initialCashMinor"},
                status_code=422,
            )
        base_cash = Decimal(raw_cash_minor).scaleb(-4)

    state_input = {
        "asOf": as_of.astimezone(UTC).isoformat(),
        "currency": currency,
        "horizonDays": horizon_days,
        "initialStockQty": total_stock_qty,
        "addedStockQty": 0,
        "dailySalesQty": _format_dec_4(daily_sales_qty),
        "avgPrice": _format_dec_4(avg_price),
        "avgUnitCost": _format_dec_4(avg_unit_cost),
        "feeRate": _format_dec_4(fee_rate),
        "baseCash": _format_dec_4(base_cash),
        "extraCashOutflow": "0.0000",
        "extraCost": "0.0000",
        "storeIds": sorted(visible_store_ids),
        "warehouseIds": sorted(visible_warehouse_ids),
    }
    return _evaluate_projection(state_input)


def _evaluate_projection(state: Mapping[str, Any]) -> dict[str, Any]:
    """根据确定性库存-现金-毛利公式计算指标(全 Decimal 与万分位整数)."""
    currency = str(state["currency"])
    horizon_days = int(state["horizonDays"])
    initial_stock = int(state["initialStockQty"])
    added_stock = int(state["addedStockQty"])
    supply_qty = max(0, initial_stock + added_stock)

    daily_sales = Decimal(str(state["dailySalesQty"]))
    avg_price = Decimal(str(state["avgPrice"]))
    avg_unit_cost = Decimal(str(state["avgUnitCost"]))
    fee_rate = Decimal(str(state["feeRate"]))
    base_cash = Decimal(str(state["baseCash"]))
    extra_cash_outflow = Decimal(str(state["extraCashOutflow"]))
    extra_cost = Decimal(str(state["extraCost"]))

    stock_days = _quantize_4(Decimal(supply_qty) / daily_sales) if daily_sales > 0 else Decimal("0")
    demand_qty = daily_sales * Decimal(horizon_days)
    sellable_qty = min(Decimal(supply_qty), demand_qty)
    revenue = sellable_qty * avg_price
    platform_fee = revenue * fee_rate
    cogs = sellable_qty * avg_unit_cost
    gross_profit = revenue - platform_fee - cogs - extra_cost
    projected_cash = base_cash + revenue - platform_fee - extra_cash_outflow

    cash_minor = to_amount_minor(projected_cash)
    gross_profit_minor = to_amount_minor(gross_profit)
    return {
        **dict(state),
        "totalStockQty": supply_qty,
        "stockDays": _format_dec_4(stock_days),
        "cashMinor": cash_minor,
        "grossProfitMinor": gross_profit_minor,
        "cash": _money_obj(cash_minor, currency),
        "grossProfit": _money_obj(gross_profit_minor, currency),
    }


def _compute_diff(baseline: Mapping[str, Any], projected: Mapping[str, Any]) -> dict[str, Any]:
    currency = str(projected["currency"])
    base_days = Decimal(str(baseline["stockDays"]))
    proj_days = Decimal(str(projected["stockDays"]))
    stock_days_delta = _format_dec_4(proj_days - base_days)
    cash_delta_minor = int(projected["cashMinor"]) - int(baseline["cashMinor"])
    gross_profit_delta_minor = int(projected["grossProfitMinor"]) - int(
        baseline["grossProfitMinor"]
    )
    return {
        "currency": currency,
        "stockDaysDelta": stock_days_delta,
        "cashDeltaMinor": cash_delta_minor,
        "grossProfitDeltaMinor": gross_profit_delta_minor,
        "cashDelta": _money_obj(cash_delta_minor, currency),
        "grossProfitDelta": _money_obj(gross_profit_delta_minor, currency),
        "totalStockQtyDelta": int(projected["totalStockQty"]) - int(baseline["totalStockQty"]),
    }


def _snapshot_dict(row: TwinSnapshot, *, version: int) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "asOf": row.as_of.astimezone(UTC).isoformat(),
        "kind": row.kind,
        "scope": list(row.scope_json),
        "hash": row.hash,
        "version": int(version),
    }


def _scenario_dict(row: TwinScenario) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "baseSnapshotId": None if row.base_snapshot_id is None else str(row.base_snapshot_id),
        "status": row.status,
        "assumptions": dict(row.assumptions_json),
        "simulatedActions": list(row.simulated_actions_json),
        "results": dict(row.results_json),
        "promotedRefs": list(row.promoted_refs_json),
        "owner": str(row.owner_id),
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _scenario_scope_ids(session: Session, row: TwinScenario) -> tuple[set[UUID], set[UUID]]:
    store_ids: set[UUID] = set()
    warehouse_ids: set[UUID] = set()
    if row.base_snapshot_id is not None:
        snap = session.get(TwinSnapshot, row.base_snapshot_id)
        if snap is not None and isinstance(snap.scope_json, Sequence):
            for token in snap.scope_json:
                if type(token) is str and token.startswith("store:"):
                    store_ids.add(UUID(token[6:]))
                elif type(token) is str and token.startswith("warehouse:"):
                    warehouse_ids.add(UUID(token[10:]))
    assumptions = row.assumptions_json
    if isinstance(assumptions, Mapping):
        if "storeId" in assumptions and type(assumptions["storeId"]) is str:
            store_ids.add(UUID(assumptions["storeId"]))
        if "warehouseId" in assumptions and type(assumptions["warehouseId"]) is str:
            warehouse_ids.add(UUID(assumptions["warehouseId"]))
    return store_ids, warehouse_ids


def _require_scenario_visible(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    row: TwinScenario,
    *,
    entity: str,
) -> tuple[StoreScope, WarehouseScope]:
    s_scope, w_scope = _check_twin_scopes(principal, permission_service, entity)
    caller_id = _require_effective_user_id(principal)
    store_ids, warehouse_ids = _scenario_scope_ids(session, row)
    for sid in store_ids:
        if not store_contains(s_scope, sid):
            raise not_found(message="推演场景不存在")
    for wid in warehouse_ids:
        if not warehouse_contains(w_scope, wid):
            raise not_found(message="推演场景不存在")
    if row.owner_id == caller_id:
        return s_scope, w_scope
    if isinstance(s_scope, AllStores) and isinstance(w_scope, AllWarehouses):
        return s_scope, w_scope
    if not store_ids and not warehouse_ids:
        raise not_found(message="推演场景不存在")
    return s_scope, w_scope


def _check_snapshot_visible(
    principal: Principal,
    permission_service: PermissionService,
    snap: TwinSnapshot,
    *,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> None:
    caller_id = _require_effective_user_id(principal)
    has_explicit_dim = False
    if isinstance(snap.scope_json, Sequence):
        for token in snap.scope_json:
            if type(token) is not str:
                continue
            if token == "all":
                has_explicit_dim = True
                if not isinstance(s_scope, AllStores) or not isinstance(w_scope, AllWarehouses):
                    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)
            elif token.startswith("store:"):
                has_explicit_dim = True
                sid = _parse_input_uuid(token[6:], field_name="baseSnapshotId")
                if not store_contains(s_scope, sid):
                    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
            elif token.startswith("warehouse:"):
                has_explicit_dim = True
                wid = _parse_input_uuid(token[10:], field_name="baseSnapshotId")
                if not warehouse_contains(w_scope, wid):
                    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if (
        not has_explicit_dim
        and snap.created_by != caller_id
        and (not isinstance(s_scope, AllStores) or not isinstance(w_scope, AllWarehouses))
    ):
        raise not_found(message="孪生快照不存在")


def create_snapshot(
    session: Session,
    principal: Principal,
    payload: TwinSnapshotCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """POST /twin/snapshots 手动生成数字孪生基线快照(low 风险, 零正式库写入)."""
    permission_service.require(principal, "report:create")
    s_scope, w_scope = _check_twin_scopes(principal, permission_service, "TwinSnapshot")
    actor_id = _require_effective_user_id(principal)

    raw_payload = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    _validate_no_float(raw_payload, path="body")
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=raw_payload,
            action="TwinSnapshot.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if payload.kind not in _ALLOWED_SNAPSHOT_KINDS:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "不支持的快照类型",
            details={"field": "kind"},
            status_code=422,
        )

    scope_labels, eff_store, eff_wh = _resolve_requested_scope(
        payload.scope, s_scope=s_scope, w_scope=w_scope
    )
    snap_id = uuid4()
    as_of = payload.as_of if payload.as_of is not None else datetime.now(UTC)

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        state_json = _collect_baseline_state(
            session,
            as_of=as_of,
            s_scope=eff_store,
            w_scope=eff_wh,
            assumptions={},
        )
        digest = _sha256_json(state_json)
        row = TwinSnapshot(
            id=snap_id,
            as_of=as_of,
            kind=payload.kind,
            hash=digest,
            scope_json=scope_labels,
            state_json=state_json,
            created_by=actor_id,
            created_at=now,
            provenance_json=_provenance(principal, "TwinSnapshot.create"),
        )
        session.add(row)
        session.flush()
        detail = _snapshot_dict(row, version=1)
        return {**detail, **action_audit(before={}, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="report:create",
            risk_tier=RiskTier.LOW,
            action="TwinSnapshot.create",
            entity="TwinSnapshot",
            entity_id=snap_id,
            payload=raw_payload,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def create_scenario(
    session: Session,
    principal: Principal,
    payload: TwinScenarioCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """POST /twin/scenarios 从快照或当前状态派生隔离推演副本(low 风险)."""
    permission_service.require(principal, "report:create")
    s_scope, w_scope = _check_twin_scopes(principal, permission_service, "TwinScenario")
    actor_id = _require_effective_user_id(principal)

    raw_payload = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    _validate_no_float(raw_payload, path="body")
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=raw_payload,
            action="TwinScenario.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    assumptions = dict(payload.assumptions)
    if "storeId" in assumptions and assumptions["storeId"] is not None:
        sid = _parse_input_uuid(str(assumptions["storeId"]), field_name="assumptions.storeId")
        if not store_contains(s_scope, sid):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    if "warehouseId" in assumptions and assumptions["warehouseId"] is not None:
        wid = _parse_input_uuid(
            str(assumptions["warehouseId"]), field_name="assumptions.warehouseId"
        )
        if not warehouse_contains(w_scope, wid):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)

    base_snapshot_uuid: UUID | None
    base_snapshot_row: TwinSnapshot | None
    if payload.base_snapshot_id is None:
        base_snapshot_uuid = None
        base_snapshot_row = None
    else:
        base_snapshot_uuid = _parse_input_uuid(
            payload.base_snapshot_id, field_name="baseSnapshotId"
        )
        base_snapshot_row = session.get(TwinSnapshot, base_snapshot_uuid)
        if base_snapshot_row is None:
            raise not_found(message="基线快照不存在")
        _check_snapshot_visible(
            principal, permission_service, base_snapshot_row, s_scope=s_scope, w_scope=w_scope
        )

    scenario_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        if base_snapshot_row is not None:
            base_state = dict(base_snapshot_row.state_json)
            if assumptions:
                merged_input = dict(base_state)
                if "horizonDays" in assumptions and assumptions["horizonDays"] is not None:
                    raw_h = assumptions["horizonDays"]
                    if type(raw_h) is not int or raw_h < 1 or raw_h > 366:
                        raise APIError(
                            ErrorCode.VALIDATION_FAILED,
                            "horizonDays 必须是 1..366 的整数",
                            status_code=422,
                        )
                    merged_input["horizonDays"] = raw_h
                if "feeRate" in assumptions and assumptions["feeRate"] is not None:
                    rate = _parse_decimal(assumptions["feeRate"], field_name="assumptions.feeRate")
                    if rate < 0 or rate >= 1:
                        raise APIError(
                            ErrorCode.VALIDATION_FAILED,
                            "feeRate 必须在 [0, 1) 区间",
                            status_code=422,
                        )
                    merged_input["feeRate"] = _format_dec_4(rate)
                if "dailySalesQty" in assumptions and assumptions["dailySalesQty"] is not None:
                    ds = _parse_decimal(
                        assumptions["dailySalesQty"], field_name="assumptions.dailySalesQty"
                    )
                    if ds <= 0:
                        raise APIError(
                            ErrorCode.VALIDATION_FAILED, "dailySalesQty 必须大于 0", status_code=422
                        )
                    merged_input["dailySalesQty"] = _format_dec_4(ds)
                baseline = _evaluate_projection(merged_input)
            else:
                baseline = _evaluate_projection(base_state)
        else:
            baseline = _collect_baseline_state(
                session,
                as_of=now,
                s_scope=s_scope,
                w_scope=w_scope,
                assumptions=assumptions,
            )

        results = {
            "baseline": baseline,
            "projected": baseline,
            "diff": _compute_diff(baseline, baseline),
        }
        row = TwinScenario(
            id=scenario_id,
            name=payload.name,
            base_snapshot_id=base_snapshot_uuid,
            status="draft",
            assumptions_json=assumptions,
            simulated_actions_json=[],
            results_json=results,
            promoted_refs_json=[],
            owner_id=actor_id,
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "TwinScenario.create"),
        )
        session.add(row)
        session.flush()
        detail = _scenario_dict(row)
        return {**detail, **action_audit(before={}, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="report:create",
            risk_tier=RiskTier.LOW,
            action="TwinScenario.create",
            entity="TwinScenario",
            entity_id=scenario_id,
            payload=raw_payload,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_scenario(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    scenario_id_raw: str,
) -> dict[str, Any]:
    """GET /twin/scenarios/{id} 查询推演详情与假设(none 风险, 只读)."""
    permission_service.require(principal, "report:read")
    scenario_id = _parse_uuid(scenario_id_raw, message="推演场景不存在")
    row = session.get(TwinScenario, scenario_id)
    if row is None:
        raise not_found(message="推演场景不存在")
    _require_scenario_visible(session, principal, permission_service, row, entity="TwinScenario")
    return permission_service.serialize(principal, _scenario_dict(row), {})


def read_scenario_diff(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    scenario_id_raw: str,
) -> dict[str, Any]:
    """GET /twin/scenarios/{id}/diff 推演结果与基线对比(库存天数、现金、毛利)."""
    permission_service.require(principal, "report:read")
    scenario_id = _parse_uuid(scenario_id_raw, message="推演场景不存在")
    row = session.get(TwinScenario, scenario_id)
    if row is None:
        raise not_found(message="推演场景不存在")
    _require_scenario_visible(session, principal, permission_service, row, entity="TwinScenario")
    results = dict(row.results_json)
    baseline = dict(results["baseline"])
    projected = dict(results["projected"])
    diff = _compute_diff(baseline, projected)
    payload = {
        "scenarioId": str(row.id),
        "name": row.name,
        "status": row.status,
        "baseSnapshotId": None if row.base_snapshot_id is None else str(row.base_snapshot_id),
        "baseline": {
            "stockDays": baseline["stockDays"],
            "totalStockQty": int(baseline["totalStockQty"]),
            "cashMinor": int(baseline["cashMinor"]),
            "grossProfitMinor": int(baseline["grossProfitMinor"]),
            "cash": baseline["cash"],
            "grossProfit": baseline["grossProfit"],
        },
        "projected": {
            "stockDays": projected["stockDays"],
            "totalStockQty": int(projected["totalStockQty"]),
            "cashMinor": int(projected["cashMinor"]),
            "grossProfitMinor": int(projected["grossProfitMinor"]),
            "cash": projected["cash"],
            "grossProfit": projected["grossProfit"],
        },
        "stockDaysDelta": diff["stockDaysDelta"],
        "cashDeltaMinor": diff["cashDeltaMinor"],
        "grossProfitDeltaMinor": diff["grossProfitDeltaMinor"],
        "cashDelta": diff["cashDelta"],
        "grossProfitDelta": diff["grossProfitDelta"],
        "totalStockQtyDelta": diff["totalStockQtyDelta"],
        "actionCount": len(row.simulated_actions_json),
    }
    return permission_service.serialize(principal, payload, {})


def _is_forbidden_simulate_action(action_id: str) -> bool:
    if action_id.startswith(_FORBIDDEN_SIMULATE_PREFIXES):
        return True
    if action_id in _FORBIDDEN_SIMULATE_ACTIONS:
        return True
    if "." in action_id:
        verb = action_id.split(".", 1)[1]
        if verb in _FORBIDDEN_SIMULATE_VERBS:
            return True
    return False


def _extract_store_ids(session: Session, params: Mapping[str, Any]) -> list[UUID]:
    ids: list[UUID] = []
    if "storeId" in params and params["storeId"] is not None:
        ids.append(_parse_input_uuid(str(params["storeId"]), field_name="params.storeId"))
    if "listingId" in params and params["listingId"] is not None:
        lid = _parse_input_uuid(str(params["listingId"]), field_name="params.listingId")
        listing = session.get(Listing, lid)
        if listing is None:
            raise not_found(message="Listing 不存在")
        ids.append(listing.store_id)
    return ids


def _extract_warehouse_ids(params: Mapping[str, Any]) -> list[UUID]:
    ids: list[UUID] = []
    for key in ("warehouseId", "sourceWarehouseId", "destinationWarehouseId"):
        if key in params and params[key] is not None:
            ids.append(_parse_input_uuid(str(params[key]), field_name=f"params.{key}"))
    if "warehouseIds" in params and params["warehouseIds"] is not None:
        raw_list = params["warehouseIds"]
        if type(raw_list) is not list:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "warehouseIds 必须是数组",
                details={"field": "params.warehouseIds"},
                status_code=422,
            )
        for item in raw_list:
            ids.append(_parse_input_uuid(str(item), field_name="params.warehouseIds"))
    return ids


def _validate_warehouse_not_transit(session: Session, wh_id: UUID) -> Warehouse:
    if wh_id == TRANSIT_WAREHOUSE_ID:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "不得指定系统在途仓",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    wh = session.get(Warehouse, wh_id)
    if wh is None:
        raise not_found(message="仓库不存在")
    if wh.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "不得指定在途类型仓库",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    return wh


def _validate_and_apply_simulated_action(
    session: Session,
    *,
    action_id: str,
    params: Mapping[str, Any],
    sim_state: dict[str, Any],
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> ActionTypeDef:
    """用同一套参数、存在性与数据范围校验模拟动作, 只更新内存中的 sim_state."""
    if _is_forbidden_simulate_action(action_id):
        raise APIError(
            ErrorCode.SCENARIO_READ_ONLY,
            f"推演副本禁止执行写账、过账或付款动作: {action_id}",
            details={"actionId": action_id},
            status_code=409,
        )
    action_def = _CATALOG.action_by_id.get(action_id)
    if action_def is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"未知实体动作: {action_id}",
            details={"actionId": action_id},
            status_code=422,
        )
    if action_def.kind == "查询":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"推演仅支持命令动作: {action_id}",
            details={"actionId": action_id},
            status_code=422,
        )

    for sid in _extract_store_ids(session, params):
        if session.get(Store, sid) is None:
            raise not_found(message="店铺不存在")
        if not store_contains(s_scope, sid):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    for wid in _extract_warehouse_ids(params):
        _validate_warehouse_not_transit(session, wid)
        if not warehouse_contains(w_scope, wid):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)

    if action_id in {"PurchaseOrder.create", "ReplenishmentPlan.convert"}:
        if "supplierId" in params and params["supplierId"] is not None:
            sup_id = _parse_input_uuid(str(params["supplierId"]), field_name="params.supplierId")
            supplier = session.get(Supplier, sup_id)
            if supplier is None:
                raise not_found(message="供应商不存在")
            if supplier.status != "active":
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "仅已启用的供应商可参与采购推演",
                    details={"field": "params.supplierId"},
                    status_code=422,
                )
        add_qty, spend = _parse_procurement_impact(session, params, sim_state=sim_state)
        sim_state["addedStockQty"] = int(sim_state["addedStockQty"]) + add_qty
        outflow = Decimal(str(sim_state["extraCashOutflow"])) + spend
        sim_state["extraCashOutflow"] = _format_dec_4(outflow)
        return action_def

    if action_id == "ReplenishmentPlan.create":
        if "horizonDays" in params and params["horizonDays"] is not None:
            raw_h = params["horizonDays"]
            if type(raw_h) is not int or raw_h < 1 or raw_h > 366:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "horizonDays 必须是 1..366 的整数",
                    details={"field": "params.horizonDays"},
                    status_code=422,
                )
            sim_state["horizonDays"] = raw_h
        add_qty, spend = _parse_procurement_impact(
            session, params, sim_state=sim_state, require_positive_qty=False
        )
        sim_state["addedStockQty"] = int(sim_state["addedStockQty"]) + add_qty
        outflow = Decimal(str(sim_state["extraCashOutflow"])) + spend
        sim_state["extraCashOutflow"] = _format_dec_4(outflow)
        return action_def

    if action_id in {"StockCount.create", "InventoryDoc.create"}:
        delta_qty = 0
        if "deltaQty" in params and params["deltaQty"] is not None:
            if type(params["deltaQty"]) is not int:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "deltaQty 必须是整数",
                    details={"field": "params.deltaQty"},
                    status_code=422,
                )
            delta_qty = int(params["deltaQty"])
        elif "lines" in params and type(params["lines"]) is list:
            for line in params["lines"]:
                if type(line) is dict and "qty" in line:
                    if type(line["qty"]) is not int:
                        raise APIError(
                            ErrorCode.VALIDATION_FAILED, "qty 必须是整数", status_code=422
                        )
                    delta_qty += int(line["qty"])
        sim_state["addedStockQty"] = int(sim_state["addedStockQty"]) + delta_qty
        return action_def

    if action_id in {"Listing.update", "Listing.create"}:
        current_price = Decimal(str(sim_state["avgPrice"]))
        if "price" in params and params["price"] is not None:
            price_val = _extract_price_decimal(params["price"])
            if price_val <= 0:
                raise APIError(ErrorCode.VALIDATION_FAILED, "售价必须大于 0", status_code=422)
            current_price = price_val
        elif "priceDelta" in params and params["priceDelta"] is not None:
            delta = _parse_decimal(params["priceDelta"], field_name="params.priceDelta")
            current_price = current_price + delta
            if current_price <= 0:
                raise APIError(ErrorCode.VALIDATION_FAILED, "调价后售价必须大于 0", status_code=422)
        elif "priceMultiplier" in params and params["priceMultiplier"] is not None:
            mul = _parse_decimal(params["priceMultiplier"], field_name="params.priceMultiplier")
            if mul <= 0:
                raise APIError(ErrorCode.VALIDATION_FAILED, "调价乘数必须大于 0", status_code=422)
            current_price = current_price * mul
        sim_state["avgPrice"] = _format_dec_4(current_price)
        return action_def

    if action_id in {"MappingRule.update", "MappingRule.create", "MappingRule.confirm"}:
        current_rate = Decimal(str(sim_state["feeRate"]))
        if "feeRate" in params and params["feeRate"] is not None:
            rate = _parse_decimal(params["feeRate"], field_name="params.feeRate")
        elif "feeRateDelta" in params and params["feeRateDelta"] is not None:
            rate = current_rate + _parse_decimal(
                params["feeRateDelta"], field_name="params.feeRateDelta"
            )
        else:
            rate = current_rate
        if rate < 0 or rate >= 1:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "feeRate 必须在 [0, 1) 区间",
                details={"field": "params.feeRate"},
                status_code=422,
            )
        sim_state["feeRate"] = _format_dec_4(rate)
        return action_def

    if action_id == "DemandFactor.create":
        if "multiplier" in params and params["multiplier"] is not None:
            mul = _parse_decimal(params["multiplier"], field_name="params.multiplier")
            if mul <= 0:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED, "multiplier 必须大于 0", status_code=422
                )
            new_daily = Decimal(str(sim_state["dailySalesQty"])) * mul
            sim_state["dailySalesQty"] = _format_dec_4(new_daily)
        return action_def

    if action_id == "SkuCost.create":
        if "unitCost" in params and params["unitCost"] is not None:
            cost = _parse_decimal(params["unitCost"], field_name="params.unitCost")
            if cost <= 0:
                raise APIError(ErrorCode.VALIDATION_FAILED, "unitCost 必须大于 0", status_code=422)
            sim_state["avgUnitCost"] = _format_dec_4(cost)
        return action_def

    if action_id in {"Shipment.create", "Shipment.charges"}:
        if "shippingCost" in params and params["shippingCost"] is not None:
            ship_cost = _parse_decimal(params["shippingCost"], field_name="params.shippingCost")
            if ship_cost < 0:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED, "shippingCost 不能为负", status_code=422
                )
            sim_state["extraCost"] = _format_dec_4(Decimal(str(sim_state["extraCost"])) + ship_cost)
            sim_state["extraCashOutflow"] = _format_dec_4(
                Decimal(str(sim_state["extraCashOutflow"])) + ship_cost
            )
        return action_def

    return action_def


def _extract_price_decimal(raw_price: Any) -> Decimal:
    if type(raw_price) is dict and "amountMinor" in raw_price:
        minor = raw_price["amountMinor"]
        if type(minor) is not int:
            raise APIError(ErrorCode.VALIDATION_FAILED, "amountMinor 必须是整数", status_code=422)
        return Decimal(minor).scaleb(-4)
    return _parse_decimal(raw_price, field_name="params.price")


def _parse_procurement_impact(
    session: Session,
    params: Mapping[str, Any],
    *,
    sim_state: Mapping[str, Any],
    require_positive_qty: bool = True,
) -> tuple[int, Decimal]:
    default_cost = Decimal(str(sim_state["avgUnitCost"]))
    if "lines" in params and params["lines"] is not None:
        raw_lines = params["lines"]
        if type(raw_lines) is not list or len(raw_lines) == 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "lines 必须是非空数组",
                details={"field": "params.lines"},
                status_code=422,
            )
        total_qty = 0
        total_spend = Decimal("0.0000")
        for idx, line in enumerate(raw_lines):
            if type(line) is not dict:
                raise APIError(ErrorCode.VALIDATION_FAILED, "lines 单行必须是对象", status_code=422)
            if "internalSku" in line and line["internalSku"] is not None:
                sku_code = str(line["internalSku"]).strip()
                if not sku_code:
                    raise APIError(
                        ErrorCode.VALIDATION_FAILED, "internalSku 不能为空", status_code=422
                    )
                exists_sku = session.scalar(
                    select(Sku.id).where(Sku.internal_sku == sku_code).limit(1)
                )
                if exists_sku is None:
                    raise APIError(
                        ErrorCode.VALIDATION_FAILED,
                        "SKU 不存在",
                        details={"index": idx, "internalSku": sku_code},
                        status_code=422,
                    )
            if "qty" not in line or type(line["qty"]) is not int or line["qty"] < 1:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "采购行 qty 必须是正整数",
                    details={"index": idx},
                    status_code=422,
                )
            unit_price = (
                _parse_decimal(line["unitPrice"], field_name="unitPrice")
                if "unitPrice" in line and line["unitPrice"] is not None
                else default_cost
            )
            if unit_price <= 0:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "unitPrice 必须大于 0",
                    details={"index": idx},
                    status_code=422,
                )
            qty = int(line["qty"])
            total_qty += qty
            total_spend += Decimal(qty) * unit_price
        return total_qty, total_spend

    qty = 0
    if "qty" in params and params["qty"] is not None:
        if type(params["qty"]) is not int or params["qty"] < 0:
            raise APIError(ErrorCode.VALIDATION_FAILED, "qty 必须是非负整数", status_code=422)
        qty = int(params["qty"])
    if require_positive_qty and qty <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "采购动作必须提供正整数 qty 或非空 lines",
            status_code=422,
        )
    unit_price = (
        _parse_decimal(params["unitPrice"], field_name="params.unitPrice")
        if "unitPrice" in params and params["unitPrice"] is not None
        else default_cost
    )
    if unit_price <= 0:
        raise APIError(ErrorCode.VALIDATION_FAILED, "unitPrice 必须大于 0", status_code=422)
    return qty, Decimal(qty) * unit_price


def simulate_scenario(
    session: Session,
    principal: Principal,
    scenario_id_raw: str,
    payload: TwinSimulateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """POST /twin/scenarios/{id}/simulate 在推演副本上模拟动作, 严禁写任何正式业务表."""
    permission_service.require(principal, "report:create")
    scenario_id = _parse_uuid(scenario_id_raw, message="推演场景不存在")
    row = session.scalar(
        lock_for_update(session, select(TwinScenario).where(TwinScenario.id == scenario_id))
    )
    if row is None:
        raise not_found(message="推演场景不存在")
    s_scope, w_scope = _require_scenario_visible(
        session, principal, permission_service, row, entity="TwinScenario"
    )

    raw_payload = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    _validate_no_float(raw_payload, path="body")
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=raw_payload,
            action="TwinScenario.simulate",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status in {"archived", "promoted"}:
        raise APIError(
            ErrorCode.SCENARIO_READ_ONLY,
            "推演场景已归档或已转为草稿，只读禁止推演",
            details={"status": row.status},
            status_code=409,
        )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(TwinScenario).where(TwinScenario.id == scenario_id))
        )
        assert locked is not None
        before = _scenario_dict(locked)
        results = dict(locked.results_json)
        baseline = dict(results["baseline"])
        sim_state = dict(results["projected"])
        recorded_actions = list(locked.simulated_actions_json)

        for item in payload.actions:
            params = dict(item.params)
            action_def = _validate_and_apply_simulated_action(
                session,
                action_id=item.action_id,
                params=params,
                sim_state=sim_state,
                s_scope=s_scope,
                w_scope=w_scope,
            )
            recorded_actions.append(
                {
                    "actionId": item.action_id,
                    "entity": action_def.entity,
                    "params": params,
                    "simulatedAt": datetime.now(UTC).isoformat(),
                }
            )

        projected = _evaluate_projection(sim_state)
        diff = _compute_diff(baseline, projected)
        now = datetime.now(UTC)
        locked.status = "simulated"
        locked.simulated_actions_json = recorded_actions
        locked.results_json = {"baseline": baseline, "projected": projected, "diff": diff}
        locked.version = int(locked.version) + 1
        locked.updated_at = now
        locked.provenance_json = _provenance(principal, "TwinScenario.simulate")
        flag_modified(locked, "simulated_actions_json")
        flag_modified(locked, "results_json")
        session.flush()

        after = _scenario_dict(locked)
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="report:create",
            risk_tier=RiskTier.LOW,
            action="TwinScenario.simulate",
            entity="TwinScenario",
            entity_id=row.id,
            payload=raw_payload,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _require_action_permission(
    principal: Principal,
    permission_service: PermissionService,
    action_def: ActionTypeDef,
) -> None:
    declared = action_def.permission
    if type(declared) is str:
        permission_service.require(principal, declared)
        return
    perms = permission_service.current_permissions(principal)
    matched = next((item for item in declared if item in perms), None)
    if matched is None:
        raise PermissionDenied(declared[0])
    permission_service.require(principal, matched)


def _validate_promote_targets(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    scenario: TwinScenario,
    action_indexes: Sequence[int],
) -> list[tuple[int, dict[str, Any], ActionTypeDef]]:
    """逐条重验选中模拟动作的目标权限点、数据范围、AI 风险档与业务合法性."""
    simulated = list(scenario.simulated_actions_json)
    selected: list[tuple[int, dict[str, Any], ActionTypeDef]] = []
    for idx in action_indexes:
        if idx < 0 or idx >= len(simulated):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "actionIndexes 包含越界下标",
                details={"index": idx, "total": len(simulated)},
                status_code=422,
            )
        entry = dict(simulated[idx])
        action_id = str(entry["actionId"])
        params = (
            dict(entry["params"]) if "params" in entry and type(entry["params"]) is dict else {}
        )

        if _is_forbidden_simulate_action(action_id):
            raise APIError(
                ErrorCode.SCENARIO_READ_ONLY,
                f"禁止将写账或过账动作转为草稿: {action_id}",
                details={"actionId": action_id, "index": idx},
                status_code=409,
            )
        action_def = _CATALOG.action_by_id.get(action_id)
        if action_def is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"未知目标动作: {action_id}",
                details={"actionId": action_id, "index": idx},
                status_code=422,
            )

        if principal.is_agent:
            decision = can_ai_execute(action_def.risk_tier)
            if not action_def.ai_callable or decision is AutonomyDecision.REJECT:
                raise APIError(
                    ErrorCode.AI_AUTONOMY_CAPPED,
                    f"智能体无权把高危或人工专属动作转为草稿: {action_id}",
                    details={"actionId": action_id, "riskTier": action_def.risk_tier},
                    status_code=403,
                )

        _require_action_permission(principal, permission_service, action_def)

        store_ids = _extract_store_ids(session, params)
        if store_ids:
            target_s_scope = permission_service.store_scope(principal, action_def.entity)
            for sid in store_ids:
                if not store_contains(target_s_scope, sid):
                    raise APIError(
                        ErrorCode.DATA_SCOPE_DENIED,
                        "目标动作超出店铺数据范围",
                        details={"actionId": action_id, "storeId": str(sid)},
                        status_code=403,
                    )

        wh_ids = _extract_warehouse_ids(params)
        if wh_ids:
            target_w_scope = permission_service.warehouse_scope(principal, action_def.entity)
            for wid in wh_ids:
                _validate_warehouse_not_transit(session, wid)
                if not warehouse_contains(target_w_scope, wid):
                    raise APIError(
                        ErrorCode.DATA_SCOPE_DENIED,
                        "目标动作超出仓库数据范围",
                        details={"actionId": action_id, "warehouseId": str(wid)},
                        status_code=403,
                    )

        selected.append((idx, entry, action_def))
    return selected


def _record_draft_entity_version(
    session: Session,
    *,
    principal: Principal,
    entity_type: str,
    entity_id: UUID,
    action_id: str,
    after_json: dict[str, Any],
) -> None:
    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type=entity_type,
            entity_id=str(entity_id),
            version=1,
            changed_at=datetime.now(UTC),
            actor_type="agent" if principal.is_agent else "human",
            actor_id=principal.user_id,
            on_behalf_of=principal.on_behalf_of,
            delegation_id=principal.delegation_id,
            run_id=principal.run_id,
            is_subagent=principal.is_subagent,
            channel=principal.channel,
            action_id=action_id,
            before_json=None,
            after_json=after_json,
            diff_json=after_json,
        )
    )


def _create_draft_for_action(
    session: Session,
    *,
    principal: Principal,
    scenario: TwinScenario,
    index: int,
    entry: Mapping[str, Any],
    action_def: ActionTypeDef,
) -> dict[str, Any]:
    """根据已通过复核的模拟动作生成真实业务草稿(绝不绕过审批过账)."""
    now = datetime.now(UTC)
    actor_id = _require_effective_user_id(principal)
    action_id = action_def.id
    params = dict(entry["params"]) if "params" in entry and type(entry["params"]) is dict else {}
    origin = "agent" if principal.is_agent else "human"
    provenance = {
        **_provenance(principal, action_id),
        "scenarioId": str(scenario.id),
        "actionIndex": index,
    }

    if action_id in {"PurchaseOrder.create", "ReplenishmentPlan.convert"}:
        if "supplierId" in params and params["supplierId"] is not None:
            supplier_id = _parse_input_uuid(
                str(params["supplierId"]), field_name="params.supplierId"
            )
        else:
            resolved_supplier = session.scalar(
                select(Supplier.id).where(Supplier.status == "active").limit(1)
            )
            if resolved_supplier is None:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "转采购单草稿缺少可用供应商 supplierId",
                    status_code=422,
                )
            supplier_id = resolved_supplier
        supplier_row = session.get(Supplier, supplier_id)
        if supplier_row is None:
            raise not_found(message="供应商不存在")
        if supplier_row.status != "active":
            raise APIError(ErrorCode.VALIDATION_FAILED, "仅已启用的供应商可建草稿", status_code=422)

        wh_id = (
            None
            if "warehouseId" not in params or params["warehouseId"] is None
            else _parse_input_uuid(str(params["warehouseId"]), field_name="params.warehouseId")
        )
        if wh_id is not None:
            _validate_warehouse_not_transit(session, wh_id)

        currency = str(params["currency"]).strip().upper() if "currency" in params else "CNY"
        fx_rate = Decimal("1.0000") if currency == "CNY" else Decimal(str(params["rate"]))
        raw_lines = params["lines"] if "lines" in params and type(params["lines"]) is list else []
        if not raw_lines:
            sku_code = (
                str(params["internalSku"]).strip()
                if "internalSku" in params and params["internalSku"] is not None
                else "DEFAULT-SKU"
            )
            qty = int(params["qty"]) if "qty" in params else 1
            unit_price = (
                str(params["unitPrice"]) if "unitPrice" in params else str(_DEFAULT_UNIT_COST)
            )
            raw_lines = [{"internalSku": sku_code, "qty": qty, "unitPrice": unit_price}]

        po_id = uuid4()
        total_amount = Decimal("0.0000")
        base_total_amount = Decimal("0.0000")
        po_lines: list[PurchaseOrderLine] = []
        for line_no, item in enumerate(raw_lines, start=1):
            qty = int(item["qty"])
            price_str = (
                str(item["unitPrice"])
                if "unitPrice" in item and item["unitPrice"] is not None
                else str(_DEFAULT_UNIT_COST)
            )
            line_amt = _quantize_4(Decimal(qty) * Decimal(price_str))
            base_amt = _quantize_4(line_amt * fx_rate)
            total_amount += line_amt
            base_total_amount += base_amt
            po_lines.append(
                PurchaseOrderLine(
                    id=uuid4(),
                    po_id=po_id,
                    line_no=line_no,
                    internal_sku=str(item["internalSku"]).strip(),
                    qty=qty,
                    received_qty=0,
                    returned_qty=0,
                    unit_price=price_str,
                    expected_at=now + timedelta(days=14),
                    line_amount=line_amt,
                    base_line_amount=base_amt,
                )
            )
        po = PurchaseOrder(
            id=po_id,
            supplier_id=supplier_id,
            warehouse_id=wh_id,
            currency=currency,
            fx_rate=None if currency == "CNY" else fx_rate,
            status="draft",
            total_amount=total_amount,
            base_total_amount=base_total_amount,
            origin=origin,
            from_plan_line_id=None,
            from_rfq_id=None,
            provenance_json=provenance,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(po)
        for line_row in po_lines:
            session.add(line_row)
        session.flush()
        _record_draft_entity_version(
            session,
            principal=principal,
            entity_type="PurchaseOrder",
            entity_id=po.id,
            action_id="PurchaseOrder.create",
            after_json={"id": str(po.id), "status": po.status},
        )
        return {
            "index": index,
            "actionId": action_id,
            "entity": "PurchaseOrder",
            "id": str(po.id),
            "status": po.status,
        }

    if action_id == "ReplenishmentPlan.create":
        wh_ids: list[str] = []
        if "warehouseIds" in params and type(params["warehouseIds"]) is list:
            wh_ids = [str(x) for x in params["warehouseIds"]]
        elif "warehouseId" in params and params["warehouseId"] is not None:
            wh_ids = [str(params["warehouseId"])]
        else:
            first_wh = session.scalar(
                select(Warehouse.id).where(Warehouse.kind != "transit").limit(1)
            )
            if first_wh is not None:
                wh_ids = [str(first_wh)]
        horizon = int(params["horizonDays"]) if "horizonDays" in params else _DEFAULT_HORIZON_DAYS
        plan_id = uuid4()
        plan = ReplenishmentPlan(
            id=plan_id,
            horizon_days=horizon,
            warehouse_ids_json=wh_ids,
            status="ready",
            input_hash=_sha256_json(
                {"scenarioId": str(scenario.id), "index": index, "params": params}
            ),
            job_id=None,
            created_by=actor_id,
            provenance_json=provenance,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(plan)
        if wh_ids:
            sku_code = (
                str(params["internalSku"]).strip()
                if "internalSku" in params and params["internalSku"] is not None
                else "DEFAULT-SKU"
            )
            qty = int(params["qty"]) if "qty" in params else 0
            session.add(
                ReplenishmentPlanLine(
                    id=uuid4(),
                    plan_id=plan_id,
                    warehouse_id=UUID(wh_ids[0]),
                    internal_sku=sku_code,
                    daily_scaled=10000,
                    safety_days=14,
                    lead_time_days=14,
                    available=0,
                    in_transit_qty=0,
                    open_po_qty=0,
                    safety_stock=14,
                    demand_factor_id=None,
                    multiplier="1",
                    suggested_qty=qty,
                    rounded_qty=qty,
                    frozen=False,
                    converted_po_id=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.flush()
        _record_draft_entity_version(
            session,
            principal=principal,
            entity_type="ReplenishmentPlan",
            entity_id=plan.id,
            action_id="ReplenishmentPlan.create",
            after_json={"id": str(plan.id), "status": plan.status},
        )
        return {
            "index": index,
            "actionId": action_id,
            "entity": "ReplenishmentPlan",
            "id": str(plan.id),
            "status": plan.status,
        }

    if action_id == "StockCount.create":
        if "warehouseId" in params and params["warehouseId"] is not None:
            wh_id = _parse_input_uuid(str(params["warehouseId"]), field_name="params.warehouseId")
        else:
            wh_id = session.scalar(select(Warehouse.id).where(Warehouse.kind != "transit").limit(1))
            if wh_id is None:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED, "缺少可用仓库 warehouseId", status_code=422
                )
        _validate_warehouse_not_transit(session, wh_id)
        count_id = uuid4()
        count_row = StockCount(
            id=count_id,
            warehouse_id=wh_id,
            status="draft",
            note=f"来自推演 {scenario.name}",
            version=1,
            created_by=actor_id,
            created_at=now,
            updated_at=now,
            posted_at=None,
        )
        session.add(count_row)
        balances = list(
            session.scalars(
                select(StockBalance).where(
                    StockBalance.warehouse_id == wh_id, StockBalance.on_hand != 0
                )
            )
        )
        for line_no, bal in enumerate(balances, start=1):
            session.add(
                StockCountLine(
                    id=uuid4(),
                    count_id=count_id,
                    line_no=line_no,
                    internal_sku=bal.internal_sku,
                    batch_id=bal.batch_id,
                    book_qty=bal.on_hand,
                    count_qty=None,
                )
            )
        session.flush()
        _record_draft_entity_version(
            session,
            principal=principal,
            entity_type="StockCount",
            entity_id=count_row.id,
            action_id="StockCount.create",
            after_json={"id": str(count_row.id), "status": count_row.status},
        )
        return {
            "index": index,
            "actionId": action_id,
            "entity": "StockCount",
            "id": str(count_row.id),
            "status": count_row.status,
        }

    if action_id == "InventoryDoc.create":
        wh_id = (
            _parse_input_uuid(str(params["warehouseId"]), field_name="params.warehouseId")
            if "warehouseId" in params and params["warehouseId"] is not None
            else session.scalar(select(Warehouse.id).where(Warehouse.kind != "transit").limit(1))
        )
        if wh_id is None:
            raise APIError(ErrorCode.VALIDATION_FAILED, "缺少可用仓库 warehouseId", status_code=422)
        _validate_warehouse_not_transit(session, wh_id)
        doc_id = uuid4()
        doc_kind = str(params["kind"]) if "kind" in params else "in"
        doc = InventoryDoc(
            id=doc_id,
            kind=doc_kind,
            warehouse_id=wh_id,
            source_warehouse_id=None,
            destination_warehouse_id=None,
            status="draft",
            reverse_reason=None,
            version=1,
            created_by=actor_id,
            created_at=now,
            updated_at=now,
            posted_at=None,
            reversed_at=None,
        )
        session.add(doc)
        sku_code = str(params["internalSku"]).strip() if "internalSku" in params else "DEFAULT-SKU"
        qty = int(params["qty"]) if "qty" in params else 1
        session.add(
            InventoryDocLine(
                id=uuid4(),
                doc_id=doc_id,
                line_no=1,
                internal_sku=sku_code,
                qty=qty,
                batch_id=None,
                amount_minor=None,
                currency=_BASE_CURRENCY,
                posted_amount_minor=None,
            )
        )
        session.flush()
        _record_draft_entity_version(
            session,
            principal=principal,
            entity_type="InventoryDoc",
            entity_id=doc.id,
            action_id="InventoryDoc.create",
            after_json={"id": str(doc.id), "status": doc.status},
        )
        return {
            "index": index,
            "actionId": action_id,
            "entity": "InventoryDoc",
            "id": str(doc.id),
            "status": doc.status,
        }

    if action_id == "DemandFactor.create":
        scope_kind = str(params["scopeKind"]) if "scopeKind" in params else "sku"
        scope_target = str(params["scopeTarget"]) if "scopeTarget" in params else "DEFAULT-SKU"
        multiplier = str(params["multiplier"]) if "multiplier" in params else "1.0"
        today = now.date()
        factor = DemandFactor(
            id=uuid4(),
            scope=f"{scope_kind}:{scope_target}",
            scope_kind=scope_kind,
            scope_target=scope_target,
            multiplier=multiplier,
            valid_from=today,
            valid_to=today + timedelta(days=30),
            status="draft",
            proposed_by=actor_id,
            approved_by=None,
            approved_at=None,
            provenance_json=provenance,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(factor)
        session.flush()
        _record_draft_entity_version(
            session,
            principal=principal,
            entity_type="DemandFactor",
            entity_id=factor.id,
            action_id="DemandFactor.create",
            after_json={"id": str(factor.id), "status": factor.status},
        )
        return {
            "index": index,
            "actionId": action_id,
            "entity": "DemandFactor",
            "id": str(factor.id),
            "status": factor.status,
        }

    if action_id in {"ReconIssue.draft_voucher", "Settlement.split_draft_voucher"}:
        store_id = (
            _parse_input_uuid(str(params["storeId"]), field_name="params.storeId")
            if "storeId" in params and params["storeId"] is not None
            else None
        )
        period = str(params["period"]) if "period" in params else now.strftime("%Y-%m")
        amount = (
            _parse_decimal(params["amount"], field_name="params.amount")
            if "amount" in params
            else Decimal("100.0000")
        )
        accounts = resolve_posting_accounts(allow_placeholder=True)
        debit_acc = accounts["platform_receivable"]
        credit_acc = accounts["sales_revenue"]
        source_ref = f"{scenario.id}:{index}"
        lines = (
            VoucherLineDraft(
                1,
                debit_acc.key,
                debit_acc.code,
                debit_acc.name,
                abs(amount),
                Decimal("0"),
                f"推演转凭证草稿 {scenario.name}",
                source_ref,
            ),
            VoucherLineDraft(
                2,
                credit_acc.key,
                credit_acc.code,
                credit_acc.name,
                Decimal("0"),
                abs(amount),
                f"推演转凭证草稿 {scenario.name}",
                source_ref,
            ),
        )
        voucher = create_balanced_voucher_draft(
            session,
            store_id=store_id,
            period=period,
            source_type="twin_scenario",
            source_id=source_ref,
            currency=_BASE_CURRENCY,
            origin=origin,
            created_by=str(actor_id),
            on_behalf_of=principal.on_behalf_of,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json=provenance,
        )
        return {
            "index": index,
            "actionId": action_id,
            "entity": "Voucher",
            "id": str(voucher.id),
            "status": voucher.state,
        }

    # 默认兜底为草稿 MappingRule (例如调价或费率变更建议草稿), 不改正式生效规则
    rule = MappingRule(
        id=uuid4(),
        rule_key=f"twin-{scenario.id.hex[:8]}-{index}",
        rule_version=f"draft-{uuid4().hex[:8]}",
        kind="twin_draft",
        body_json={"actionId": action_id, "params": params, "scenarioId": str(scenario.id)},
        status="draft",
        verified=False,
        version=1,
        created_at=now,
        updated_at=now,
        created_by=actor_id,
        on_behalf_of=principal.on_behalf_of,
    )
    session.add(rule)
    session.flush()
    _record_draft_entity_version(
        session,
        principal=principal,
        entity_type="MappingRule",
        entity_id=rule.id,
        action_id=action_id,
        after_json={"id": str(rule.id), "status": rule.status},
    )
    return {
        "index": index,
        "actionId": action_id,
        "entity": "MappingRule",
        "id": str(rule.id),
        "status": rule.status,
    }


def _execute_scenario_promote(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    scenario_id: UUID,
    action_indexes: Sequence[int],
) -> dict[str, Any]:
    locked = session.scalar(
        lock_for_update(session, select(TwinScenario).where(TwinScenario.id == scenario_id))
    )
    if locked is None:
        raise not_found(message="推演场景不存在")
    if locked.status == "archived":
        raise APIError(
            ErrorCode.SCENARIO_READ_ONLY,
            "推演场景已归档，禁止转为真实草稿",
            status_code=409,
        )
    if locked.status != "simulated":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已推演状态可转为真实草稿",
            details={"status": locked.status},
            status_code=409,
        )
    selected = _validate_promote_targets(
        session, principal, permission_service, locked, action_indexes
    )
    before = _scenario_dict(locked)
    refs = [
        _create_draft_for_action(
            session,
            principal=principal,
            scenario=locked,
            index=idx,
            entry=entry,
            action_def=action_def,
        )
        for idx, entry, action_def in selected
    ]
    now = datetime.now(UTC)
    locked.promoted_refs_json = refs
    locked.status = "promoted"
    locked.version = int(locked.version) + 1
    locked.updated_at = now
    locked.provenance_json = _provenance(principal, "TwinScenario.promote")
    flag_modified(locked, "promoted_refs_json")
    session.flush()
    after = _scenario_dict(locked)
    return {
        "id": str(locked.id),
        "status": locked.status,
        "version": int(locked.version),
        "approvalId": None,
        "jobId": None,
        "promotedRefs": refs,
        "applied": True,
        **action_audit(before=before, after=after),
    }


def scenario_version(session: Session, entity_id: str) -> int:
    value = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == "TwinScenario",
            EntityVersion.entity_id == entity_id,
        )
    )
    if value is None:
        return 0
    return int(value)


def apply_scenario_promote(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    scenario_id = UUID(str(effect["entityId"]))
    payload = dict(effect["payload"])
    action_indexes = [int(x) for x in payload["actionIndexes"]]
    return _execute_scenario_promote(
        session,
        principal,
        permission_service,
        scenario_id,
        action_indexes,
    )


register_effect("TwinScenario.promote", apply_scenario_promote, scenario_version)


def promote_scenario(
    session: Session,
    principal: Principal,
    scenario_id_raw: str,
    payload: TwinPromoteInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """POST /twin/scenarios/{id}/promote 选定动作转真实草稿(high 风险)."""
    permission_service.require(principal, "report:submit")
    scenario_id = _parse_uuid(scenario_id_raw, message="推演场景不存在")
    row = session.scalar(
        lock_for_update(session, select(TwinScenario).where(TwinScenario.id == scenario_id))
    )
    if row is None:
        raise not_found(message="推演场景不存在")
    _require_scenario_visible(session, principal, permission_service, row, entity="TwinScenario")

    raw_payload = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None and not principal.is_agent:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=raw_payload,
            action="TwinScenario.promote",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status == "archived":
        raise APIError(
            ErrorCode.SCENARIO_READ_ONLY,
            "推演场景已归档，禁止转为真实草稿",
            status_code=409,
        )
    if row.status != "simulated":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已推演状态可转为真实草稿",
            details={"status": row.status},
            status_code=409,
        )

    _validate_promote_targets(session, principal, permission_service, row, payload.action_indexes)

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="report:submit",
            risk_tier=RiskTier.HIGH,
            action="TwinScenario.promote",
            entity="TwinScenario",
            entity_id=row.id,
            payload=raw_payload,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_scenario_promote(
                session,
                principal,
                permission_service,
                row.id,
                payload.action_indexes,
            ),
        ),
    )
    return _attach_audit_log_id(session, entity_id=row.id, dispatched=dispatched)


def archive_scenario(
    session: Session,
    principal: Principal,
    scenario_id_raw: str,
    payload: TwinActionInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """POST /twin/scenarios/{id}/archive 归档推演副本为只读保留(low 风险)."""
    permission_service.require(principal, "report:write")
    scenario_id = _parse_uuid(scenario_id_raw, message="推演场景不存在")
    row = session.scalar(
        lock_for_update(session, select(TwinScenario).where(TwinScenario.id == scenario_id))
    )
    if row is None:
        raise not_found(message="推演场景不存在")
    _require_scenario_visible(session, principal, permission_service, row, entity="TwinScenario")

    raw_payload = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=raw_payload,
            action="TwinScenario.archive",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status == "archived":
        raise APIError(
            ErrorCode.SCENARIO_READ_ONLY,
            "推演场景已归档，不可重复归档",
            status_code=409,
        )
    if row.status not in {"draft", "simulated"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前状态的推演场景不能归档",
            details={"status": row.status},
            status_code=409,
        )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(TwinScenario).where(TwinScenario.id == scenario_id))
        )
        assert locked is not None
        before = _scenario_dict(locked)
        locked.status = "archived"
        locked.version = int(locked.version) + 1
        locked.updated_at = datetime.now(UTC)
        locked.provenance_json = _provenance(principal, "TwinScenario.archive")
        session.flush()
        after = _scenario_dict(locked)
        return {
            "id": str(locked.id),
            "status": locked.status,
            "version": int(locked.version),
            "approvalId": None,
            "jobId": None,
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="report:write",
            risk_tier=RiskTier.LOW,
            action="TwinScenario.archive",
            entity="TwinScenario",
            entity_id=row.id,
            payload=raw_payload,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _attach_audit_log_id(session, entity_id=row.id, dispatched=dispatched)


def _attach_audit_log_id(
    session: Session,
    *,
    entity_id: UUID,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    if "version" not in dispatched or dispatched["version"] is None:
        return dispatched
    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "TwinScenario",
            EntityVersion.entity_id == str(entity_id),
            EntityVersion.version == version_num,
        )
    )
    enriched = dict(dispatched)
    if audit_log_uuid is not None:
        enriched["auditLogId"] = str(audit_log_uuid)
    return enriched


__all__ = [
    "TwinActionInput",
    "TwinPromoteInput",
    "TwinScenarioCreateInput",
    "TwinSimulateInput",
    "TwinSimulatedActionInput",
    "TwinSnapshotCreateInput",
    "apply_scenario_promote",
    "archive_scenario",
    "create_scenario",
    "create_snapshot",
    "get_scenario",
    "promote_scenario",
    "read_scenario_diff",
    "scenario_version",
    "simulate_scenario",
]
