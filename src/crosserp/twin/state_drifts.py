"""数字孪生状态视图、同步保真与偏差纠偏领域服务 (P3-02-twin-state-drifts)."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.sku import get_sku
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import parse_amount, to_amount_minor
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    AccountingPeriod,
    AppUser,
    CashTransaction,
    EntityVersion,
    ExpenseClaim,
    ImportBatch,
    Listing,
    Notification,
    PurchaseOrder,
    SalesOrder,
    Shipment,
    ShipmentLine,
    Sku,
    StockBalance,
    StockCount,
    StockCountLine,
    Store,
    TwinDrift,
    TwinSnapshot,
    Voucher,
    Warehouse,
)
from crosserp.exp.scope import ensure_exp_record_visible, resolve_exp_scope
from crosserp.gl.vouchers import get_voucher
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
from crosserp.ledger.write_service import _DRAFT_ACCOUNTS, create_balanced_voucher_draft
from crosserp.logi.shipments import get_shipment
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.proc.orders import get_purchase_order
from crosserp.sales.orders import get_sales_order
from crosserp.vouchers.model import VoucherLineDraft

# 同步频率默认演示配置 (真实使用前需核实)
_SYNC_SOURCES: tuple[dict[str, Any], ...] = (
    {
        "source": "inventory",
        "label": "平台与仓储库存",
        "frequency": "daily",
        "expectedIntervalSeconds": 86400,
        "batchKinds": ("inventory", "stock", "fba_inventory"),
        "entityTypes": ("StockBalance", "InventoryPosition", "Warehouse"),
    },
    {
        "source": "logistics",
        "label": "头程物流轨迹",
        "frequency": "every_6h",
        "expectedIntervalSeconds": 21600,
        "batchKinds": ("logistics", "shipment", "tracking"),
        "entityTypes": ("Shipment",),
    },
    {
        "source": "bank",
        "label": "银行资金流水",
        "frequency": "daily",
        "expectedIntervalSeconds": 86400,
        "batchKinds": ("bank", "cash", "statement"),
        "entityTypes": ("CashTransaction", "Voucher", "ExpenseClaim"),
    },
    {
        "source": "orders",
        "label": "平台销售订单",
        "frequency": "daily",
        "expectedIntervalSeconds": 86400,
        "batchKinds": ("orders", "order", "sales_order"),
        "entityTypes": ("SalesOrder", "Listing", "Sku"),
    },
    {
        "source": "settlements",
        "label": "平台结算账单",
        "frequency": "daily",
        "expectedIntervalSeconds": 86400,
        "batchKinds": ("settlement", "settlements"),
        "entityTypes": ("Settlement", "PurchaseOrder"),
    },
)

_DRIFT_SORT_COLUMNS: dict[str, Any] = {
    "id": TwinDrift.id,
    "detectedAt": TwinDrift.detected_at,
    "createdAt": TwinDrift.created_at,
    "updatedAt": TwinDrift.updated_at,
    "status": TwinDrift.status,
    "entityType": TwinDrift.entity_type,
}

_SNAPSHOT_SORT_COLUMNS: dict[str, Any] = {
    "id": TwinSnapshot.id,
    "asOf": TwinSnapshot.as_of,
    "createdAt": TwinSnapshot.created_at,
    "kind": TwinSnapshot.kind,
}

_INVENTORY_DRIFT_TYPES = frozenset({"StockBalance", "InventoryPosition", "Warehouse", "StockCount"})
_FINANCE_PRIORITY_TYPES = frozenset(
    {
        "Voucher",
        "CashTransaction",
        "Settlement",
        "SalesOrder",
        "PurchaseOrder",
        "ExpenseClaim",
        "Store",
    }
)
_OPEN_DRIFT_STATUSES = ("open", "escalated", "resolving")


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


class TwinDriftResolveRequest(CamelModel):
    """孪生偏差纠偏请求模型."""

    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    note: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    period: StrictStr | None = Field(default=None, min_length=7, max_length=7)
    currency: StrictStr | None = Field(default=None, min_length=3, max_length=3)
    amount: StrictStr | None = Field(default=None, max_length=64)


class TwinDriftAcceptRequest(CamelModel):
    """孪生偏差确认接受请求模型."""

    reason: StrictStr = Field(min_length=1, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    comment: StrictStr | None = Field(default=None, max_length=2000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        return _strip_non_empty(value, "reason")


class TwinDriftEscalateRequest(CamelModel):
    """孪生偏差转交升级请求模型."""

    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    assignee_user_id: UUID | None = Field(default=None, alias="assigneeUserId")
    reason: StrictStr | None = Field(default=None, max_length=2000)
    attempts: list[Any] = Field(default_factory=list)
    evidence: list[Any] = Field(default_factory=list)
    suggestion: Any = Field(default=None)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _require_authenticated_user(principal: Principal) -> UUID:
    user_id = principal.effective_user_id
    if user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    return user_id


def _parse_uuid_or_404(raw_id: str, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_iso_utc(raw_value: str, *, field_name: str) -> datetime:
    cleaned = raw_value.strip()
    if cleaned == "" or cleaned.isdigit():
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 必须是合法的 ISO-8601 UTC 时间",
            details={"field": field_name},
            status_code=422,
        )
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 时间格式无效",
            details={"field": field_name},
            status_code=422,
        ) from exc
    if parsed.tzinfo is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 必须包含时区信息",
            details={"field": field_name},
            status_code=422,
        )
    return parsed.astimezone(UTC)


def _resolve_ordering(
    sort: str,
    columns: dict[str, Any],
    default_ordering: tuple[Any, ...],
    tie_breaker: Any,
) -> tuple[Any, ...]:
    if sort == "":
        return default_ordering
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in columns:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "sort 字段不支持",
            details={"sort": sort},
            status_code=422,
        )
    col = columns[key]
    return (
        col.desc() if descending else col.asc(),
        tie_breaker.desc() if descending else tie_breaker.asc(),
    )


def _apply_nullable_store_scope(statement: Any, column: Any, s_scope: StoreScope) -> Any:
    if isinstance(s_scope, AllStores):
        return statement
    if not s_scope:
        return statement.where(column.is_(None))
    return statement.where(or_(column.is_(None), column.in_(s_scope)))


def _apply_nullable_warehouse_scope(statement: Any, column: Any, w_scope: WarehouseScope) -> Any:
    if isinstance(w_scope, AllWarehouses):
        return statement
    if not w_scope:
        return statement.where(column.is_(None))
    return statement.where(or_(column.is_(None), column.in_(w_scope)))


def _drift_in_scope(row: TwinDrift, s_scope: StoreScope, w_scope: WarehouseScope) -> bool:
    if row.store_id is not None and not store_contains(s_scope, row.store_id):
        return False
    return not (row.warehouse_id is not None and not warehouse_contains(w_scope, row.warehouse_id))


def _ensure_drift_writable_scope(
    principal: Principal,
    permission_service: PermissionService,
    row: TwinDrift,
) -> None:
    s_scope = permission_service.store_scope(principal, "TwinDrift")
    w_scope = permission_service.warehouse_scope(principal, "TwinDrift")
    if row.store_id is not None and not store_contains(s_scope, row.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    if row.warehouse_id is not None and not warehouse_contains(w_scope, row.warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)


def _drift_before_snapshot(row: TwinDrift) -> dict[str, Any]:
    return {
        "status": row.status,
        "handler": row.handler,
        "agentAttempts": int(row.agent_attempts),
        "assigneeUserId": None if row.assignee_user_id is None else str(row.assignee_user_id),
        "correctionRef": row.correction_ref,
        "resolutionNote": row.resolution_note,
        "escalation": row.escalation_json,
        "version": int(row.version),
    }


def twin_drift_dict(row: TwinDrift) -> dict[str, Any]:
    """序列化 TwinDrift 为 OpenAPI camelCase 字典."""
    return {
        "id": str(row.id),
        "handler": row.handler,
        "agentAttempts": int(row.agent_attempts),
        "assigneeUserId": None if row.assignee_user_id is None else str(row.assignee_user_id),
        "moneyImpact": bool(row.money_impact),
        "entityType": row.entity_type,
        "entityId": str(row.entity_id),
        "storeId": None if row.store_id is None else str(row.store_id),
        "warehouseId": None if row.warehouse_id is None else str(row.warehouse_id),
        "field": row.field,
        "systemValue": row.system_value_json,
        "externalValue": row.external_value_json,
        "externalSource": row.external_source,
        "detectedAt": row.detected_at.astimezone(UTC).isoformat(),
        "status": row.status,
        "correctionRef": row.correction_ref,
        "resolutionNote": row.resolution_note,
        "escalation": row.escalation_json,
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }


def twin_snapshot_dict(
    row: TwinSnapshot,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """序列化 TwinSnapshot, 并对 state 中的成本字段按 sku.cost:read 裁剪."""
    state_payload: Any = row.state_json
    if type(row.state_json) is dict and "inventoryValue" in row.state_json:
        state_payload = permission_service.serialize(
            principal,
            dict(row.state_json),
            {"inventoryValue": "sku.cost:read"},
        )
    return {
        "id": str(row.id),
        "asOf": row.as_of.astimezone(UTC).isoformat(),
        "kind": row.kind,
        "hash": row.hash,
        "scope": row.scope_json,
        "state": state_payload,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }


def _ensure_baseline_drift_version(session: Session, row: TwinDrift) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "TwinDrift",
            EntityVersion.entity_id == str(row.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="TwinDrift",
                entity_id=str(row.id),
                version=int(row.version),
                changed_at=row.created_at.astimezone(UTC),
                actor_type="human",
                actor_id=row.created_by,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="TwinDrift.detect",
                before_json=None,
                after_json=twin_drift_dict(row),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _load_store_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    permission_service.require(principal, "report:read")
    s_scope = permission_service.store_scope(principal, "Store")
    row = session.get(Store, entity_id)
    if row is None or not store_contains(s_scope, row.id):
        raise not_found(message="店铺不存在")
    return {
        "id": str(row.id),
        "platform": row.platform,
        "marketplace": row.marketplace,
        "name": row.name,
        "currency": row.currency,
        "legalEntity": row.legal_entity,
        "version": int(row.version),
    }


def _load_sku_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    permission_service.require(principal, "item:read")
    return get_sku(session, principal, entity_id, permission_service=permission_service)


def _load_listing_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    permission_service.require(principal, "listing:read")
    s_scope = permission_service.store_scope(principal, "Listing")
    row = session.get(Listing, entity_id)
    if row is None or not store_contains(s_scope, row.store_id):
        raise not_found(message="Listing 不存在")
    return {
        "id": str(row.id),
        "storeId": str(row.store_id),
        "platformSku": row.platform_sku,
        "asin": row.asin,
        "price": {"amountMinor": to_amount_minor(row.price), "currency": row.currency},
        "status": row.status,
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _load_warehouse_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    permission_service.require(principal, "warehouse:read")
    w_scope = permission_service.warehouse_scope(principal, "Warehouse")
    row = session.get(Warehouse, entity_id)
    if row is None or not warehouse_contains(w_scope, row.id):
        raise not_found(message="仓库不存在")
    return {
        "id": str(row.id),
        "name": row.name,
        "kind": row.kind,
        "country": row.country,
        "owner": row.owner,
        "status": row.status,
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _load_stock_balance_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    permission_service.require(principal, "stock_ledger:read")
    w_scope = permission_service.warehouse_scope(principal, "InventoryPosition")
    row = session.get(StockBalance, entity_id)
    if row is None or not warehouse_contains(w_scope, row.warehouse_id):
        raise not_found(message="库存结存不存在")
    raw = {
        "id": str(row.id),
        "warehouseId": str(row.warehouse_id),
        "internalSku": row.internal_sku,
        "batchId": None if row.batch_id is None else str(row.batch_id),
        "batchKey": row.batch_key,
        "onHand": int(row.on_hand),
        "reserved": int(row.reserved),
        "available": int(row.on_hand) - int(row.reserved),
        "isSellable": bool(row.is_sellable),
        "balanceValue": {
            "amountMinor": to_amount_minor(row.balance_amount_minor),
            "currency": row.currency,
        },
        "movingAverageUnitCost": row.moving_avg_unit_cost,
        "version": int(row.version),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    return permission_service.serialize(
        principal,
        raw,
        {
            "balanceValue": "sku.cost:read",
            "movingAverageUnitCost": "sku.cost:read",
        },
    )


def _load_sales_order_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    return get_sales_order(
        session, principal, str(entity_id), permission_service=permission_service
    )


def _load_purchase_order_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    return get_purchase_order(
        session, principal, str(entity_id), permission_service=permission_service
    )


def _load_shipment_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    return get_shipment(session, principal, str(entity_id), permission_service=permission_service)


def _load_voucher_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    return get_voucher(
        session,
        principal=principal,
        permission_service=permission_service,
        voucher_id=str(entity_id),
    )


def _load_expense_claim_state(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    entity_id: UUID,
) -> dict[str, Any]:
    permission_service.require(principal, "expense_claim:read")
    scope = resolve_exp_scope(
        permission_service,
        principal,
        "ExpenseClaim",
        permission="expense_claim:read",
    )
    row = session.get(ExpenseClaim, entity_id)
    if row is None:
        raise not_found(message="费用报销单不存在")
    ensure_exp_record_visible(scope, employee_id=row.employee_id, department=row.department)
    return {
        "id": str(row.id),
        "claimNo": row.claim_no,
        "employeeId": str(row.employee_id),
        "department": row.department,
        "currency": row.currency,
        "total": {"amountMinor": to_amount_minor(row.total), "currency": row.currency},
        "status": row.status,
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


_SNAPSHOT_FIELD_PERMISSIONS: dict[str, dict[str, str]] = {
    "Sku": {"unitCost": "sku.cost:read", "freightPerUnit": "sku.cost:read"},
    "SalesOrder": {"buyerName": "buyer.contact:read", "buyerEmail": "buyer.contact:read"},
    "StockBalance": {"balanceValue": "sku.cost:read", "movingAverageUnitCost": "sku.cost:read"},
    "InventoryPosition": {
        "balanceValue": "sku.cost:read",
        "movingAverageUnitCost": "sku.cost:read",
    },
}


@dataclass(frozen=True, slots=True)
class _TwinEntitySpec:
    entity_type: str
    version_types: tuple[str, ...]
    loader: Callable[[Session, Principal, PermissionService, UUID], dict[str, Any]]
    model: type[Any]


_TWIN_ENTITY_SPECS: dict[str, _TwinEntitySpec] = {
    "Store": _TwinEntitySpec("Store", ("Store",), _load_store_state, Store),
    "Sku": _TwinEntitySpec("Sku", ("Sku",), _load_sku_state, Sku),
    "Listing": _TwinEntitySpec("Listing", ("Listing",), _load_listing_state, Listing),
    "Warehouse": _TwinEntitySpec("Warehouse", ("Warehouse",), _load_warehouse_state, Warehouse),
    "StockBalance": _TwinEntitySpec(
        "StockBalance",
        ("StockBalance", "InventoryPosition"),
        _load_stock_balance_state,
        StockBalance,
    ),
    "InventoryPosition": _TwinEntitySpec(
        "InventoryPosition",
        ("InventoryPosition", "StockBalance"),
        _load_stock_balance_state,
        StockBalance,
    ),
    "SalesOrder": _TwinEntitySpec(
        "SalesOrder", ("SalesOrder",), _load_sales_order_state, SalesOrder
    ),
    "PurchaseOrder": _TwinEntitySpec(
        "PurchaseOrder", ("PurchaseOrder",), _load_purchase_order_state, PurchaseOrder
    ),
    "Shipment": _TwinEntitySpec("Shipment", ("Shipment",), _load_shipment_state, Shipment),
    "Voucher": _TwinEntitySpec("Voucher", ("Voucher",), _load_voucher_state, Voucher),
    "ExpenseClaim": _TwinEntitySpec(
        "ExpenseClaim", ("ExpenseClaim",), _load_expense_claim_state, ExpenseClaim
    ),
}


def read_twin_overview(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """企业孪生总览: 在调用人店铺+仓库范围内汇总店铺、SKU、库存、在途、资金、人员与新鲜度."""
    permission_service.require(principal, "report:read")
    s_scope = permission_service.store_scope(principal, "TwinState")
    w_scope = permission_service.warehouse_scope(principal, "TwinState")

    store_count = int(
        session.scalar(apply_store_scope(select(func.count(Store.id)), Store.id, s_scope)) or 0
    )
    sku_stmt = apply_store_scope(
        select(func.count(Sku.id)).where(Sku.active.is_(True)),
        Sku.store_id,
        s_scope,
    )
    sku_count = int(session.scalar(sku_stmt) or 0)

    wh_stmt = apply_warehouse_scope(
        select(func.count(Warehouse.id)).where(
            Warehouse.kind != "transit", Warehouse.status == "active"
        ),
        Warehouse.id,
        w_scope,
    )
    warehouse_count = int(session.scalar(wh_stmt) or 0)

    inv_stmt = (
        select(
            func.coalesce(func.sum(StockBalance.on_hand), 0),
            func.coalesce(func.sum(StockBalance.reserved), 0),
        )
        .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
        .where(Warehouse.kind != "transit", StockBalance.is_sellable.is_(True))
    )
    inv_stmt = apply_warehouse_scope(inv_stmt, Warehouse.id, w_scope)
    inv_row = session.execute(inv_stmt).one()
    on_hand_qty = int(inv_row[0])
    reserved_qty = int(inv_row[1])
    available_qty = on_hand_qty - reserved_qty

    val_stmt = (
        select(StockBalance.balance_amount_minor)
        .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
        .where(Warehouse.kind != "transit", StockBalance.is_sellable.is_(True))
    )
    val_stmt = apply_warehouse_scope(val_stmt, Warehouse.id, w_scope)
    inv_value_minor = sum((to_amount_minor(amount) for amount in session.scalars(val_stmt)), 0)

    shipment_stmt = select(Shipment).where(Shipment.status.in_(("planned", "in_transit")))
    shipments = [
        row
        for row in session.scalars(shipment_stmt)
        if warehouse_contains(w_scope, row.origin_warehouse_id)
        and warehouse_contains(w_scope, row.destination_warehouse_id)
    ]

    if isinstance(w_scope, AllWarehouses):
        transit_qty_stmt = (
            select(func.coalesce(func.sum(StockBalance.on_hand), 0))
            .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
            .where(Warehouse.kind == "transit")
        )
        transit_scalar = session.scalar(transit_qty_stmt)
        transit_qty = 0 if transit_scalar is None else int(transit_scalar)
    else:
        transit_wh_stmt = apply_warehouse_scope(
            select(func.coalesce(func.sum(StockBalance.on_hand), 0))
            .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
            .where(Warehouse.kind == "transit"),
            Warehouse.id,
            w_scope,
        )
        transit_wh_scalar = session.scalar(transit_wh_stmt)
        transit_wh_qty = 0 if transit_wh_scalar is None else int(transit_wh_scalar)
        scoped_ship_ids = [row.id for row in shipments]
        if scoped_ship_ids:
            line_scalar = session.scalar(
                select(func.coalesce(func.sum(ShipmentLine.qty), 0)).where(
                    ShipmentLine.shipment_id.in_(scoped_ship_ids)
                )
            )
            transit_line_qty = 0 if line_scalar is None else int(line_scalar)
        else:
            transit_line_qty = 0
        transit_qty = transit_wh_qty + transit_line_qty

    cash_stmt = apply_store_scope(
        select(CashTransaction.base_amount),
        CashTransaction.store_id,
        s_scope,
    )
    cash_rows = list(session.scalars(cash_stmt))
    cash_base_minor = sum((to_amount_minor(amount) for amount in cash_rows), 0)

    active_users = int(
        session.scalar(select(func.count(AppUser.id)).where(AppUser.is_active.is_(True))) or 0
    )

    drift_stmt = select(TwinDrift).where(TwinDrift.status.in_(_OPEN_DRIFT_STATUSES))
    drift_stmt = _apply_nullable_store_scope(drift_stmt, TwinDrift.store_id, s_scope)
    drift_stmt = _apply_nullable_warehouse_scope(drift_stmt, TwinDrift.warehouse_id, w_scope)
    open_drifts = len(list(session.scalars(drift_stmt)))

    latest_snapshot = session.scalar(
        select(TwinSnapshot)
        .order_by(TwinSnapshot.as_of.desc(), TwinSnapshot.created_at.desc())
        .limit(1)
    )
    latest_batch = session.scalar(
        select(ImportBatch).order_by(ImportBatch.imported_at.desc(), ImportBatch.id.desc()).limit(1)
    )

    now = datetime.now(UTC)
    inventory_block: dict[str, Any] = {
        "onHandQty": on_hand_qty,
        "reservedQty": reserved_qty,
        "availableQty": available_qty,
        "inventoryValue": {"amountMinor": inv_value_minor, "currency": "CNY"},
    }
    inventory_block = permission_service.serialize(
        principal,
        inventory_block,
        {"inventoryValue": "sku.cost:read"},
    )

    return {
        "asOf": now.isoformat(),
        "stores": store_count,
        "skus": sku_count,
        "warehouses": warehouse_count,
        "inventory": inventory_block,
        "inTransit": {
            "activeShipments": len(shipments),
            "inTransitQty": transit_qty,
        },
        "funds": {
            "transactionCount": len(cash_rows),
            "netBaseAmount": {"amountMinor": cash_base_minor, "currency": "CNY"},
        },
        "employees": {"activeCount": active_users},
        "openDrifts": open_drifts,
        "freshness": {
            "latestSnapshotAt": (
                None
                if latest_snapshot is None
                else latest_snapshot.as_of.astimezone(UTC).isoformat()
            ),
            "latestImportAt": (
                None
                if latest_batch is None
                else latest_batch.imported_at.astimezone(UTC).isoformat()
            ),
        },
    }


def get_twin_entity_state(
    session: Session,
    principal: Principal,
    *,
    entity_type: str,
    entity_id: str,
    as_of: str,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单个实体的孪生状态; 严格回查对应实体读权限与数据范围, 无权或未知一律 404."""
    _require_authenticated_user(principal)
    permission_service.require(principal, "authenticated")
    if entity_type not in _TWIN_ENTITY_SPECS:
        raise not_found(message="孪生实体类型不存在")
    spec = _TWIN_ENTITY_SPECS[entity_type]
    parsed_id = _parse_uuid_or_404(entity_id, "实体不存在")

    as_of_dt = _parse_iso_utc(as_of, field_name="asOf") if as_of.strip() != "" else None

    try:
        current_state = spec.loader(session, principal, permission_service, parsed_id)
    except APIError as exc:
        if exc.code in {
            ErrorCode.FORBIDDEN,
            ErrorCode.PERMISSION_DENIED,
            ErrorCode.DATA_SCOPE_DENIED,
        }:
            raise not_found(message="实体不存在") from exc
        raise

    if as_of_dt is None:
        return {
            "entityType": entity_type,
            "entityId": str(parsed_id),
            "asOf": datetime.now(UTC).isoformat(),
            "source": "current",
            "state": current_state,
        }

    version_row = session.scalar(
        select(EntityVersion)
        .where(
            EntityVersion.entity_type.in_(spec.version_types),
            EntityVersion.entity_id == str(parsed_id),
            EntityVersion.changed_at <= as_of_dt,
        )
        .order_by(EntityVersion.changed_at.desc(), EntityVersion.version.desc())
        .limit(1)
    )
    if version_row is not None:
        snapshot_state = version_row.after_json
        if type(snapshot_state) is dict:
            field_perms: dict[str, str] = {}
            if entity_type in _SNAPSHOT_FIELD_PERMISSIONS:
                field_perms = _SNAPSHOT_FIELD_PERMISSIONS[entity_type]
            snapshot_state = permission_service.serialize(
                principal,
                dict(snapshot_state),
                field_perms,
            )
        return {
            "entityType": entity_type,
            "entityId": str(parsed_id),
            "asOf": as_of_dt.isoformat(),
            "source": "entity_version",
            "version": int(version_row.version),
            "changedAt": version_row.changed_at.astimezone(UTC).isoformat(),
            "state": snapshot_state,
        }

    row_obj = session.get(spec.model, parsed_id)
    row_created = (
        row_obj.created_at
        if row_obj is not None and "created_at" in spec.model.__table__.c
        else None
    )
    if row_created is not None and row_created.astimezone(UTC) <= as_of_dt:
        return {
            "entityType": entity_type,
            "entityId": str(parsed_id),
            "asOf": as_of_dt.isoformat(),
            "source": "current",
            "state": current_state,
        }
    raise not_found(message="指定时点不存在该实体状态")


def read_twin_sync_status(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询各数据源同步频率、最后同步时间、延迟与保真度 (演示默认频率配置)."""
    permission_service.require(principal, "report:read")
    s_scope = permission_service.store_scope(principal, "TwinState")
    w_scope = permission_service.warehouse_scope(principal, "TwinState")

    drift_stmt = select(TwinDrift).where(TwinDrift.status.in_(_OPEN_DRIFT_STATUSES))
    drift_stmt = _apply_nullable_store_scope(drift_stmt, TwinDrift.store_id, s_scope)
    drift_stmt = _apply_nullable_warehouse_scope(drift_stmt, TwinDrift.warehouse_id, w_scope)
    open_drifts = list(session.scalars(drift_stmt))

    now = datetime.now(UTC)
    sources_view: list[dict[str, Any]] = []
    for cfg in _SYNC_SOURCES:
        latest_batch = session.scalar(
            select(ImportBatch)
            .where(ImportBatch.kind.in_(cfg["batchKinds"]))
            .order_by(ImportBatch.imported_at.desc(), ImportBatch.id.desc())
            .limit(1)
        )
        matched_drifts = [drift for drift in open_drifts if drift.entity_type in cfg["entityTypes"]]
        if latest_batch is None:
            last_sync_at = None
            lag_seconds = None
        else:
            synced_dt = latest_batch.imported_at.astimezone(UTC)
            last_sync_at = synced_dt.isoformat()
            lag_seconds = max(0, int((now - synced_dt).total_seconds()))
        sources_view.append(
            {
                "source": cfg["source"],
                "label": cfg["label"],
                "frequency": cfg["frequency"],
                "expectedIntervalSeconds": cfg["expectedIntervalSeconds"],
                "lastSyncAt": last_sync_at,
                "lagSeconds": lag_seconds,
                "openDrifts": len(matched_drifts),
                "fidelity": "aligned" if not matched_drifts else "drifted",
                "configNotice": "同步频率为演示默认配置, 真实使用前需核实",
            }
        )

    return {
        "asOf": now.isoformat(),
        "totalOpenDrifts": len(open_drifts),
        "sources": sources_view,
    }


def list_twin_drifts(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str,
    sort: str,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前范围可见的孪生偏差列表."""
    permission_service.require(principal, "report:read")
    s_scope = permission_service.store_scope(principal, "TwinDrift")
    w_scope = permission_service.warehouse_scope(principal, "TwinDrift")

    stmt = select(TwinDrift)
    stmt = _apply_nullable_store_scope(stmt, TwinDrift.store_id, s_scope)
    stmt = _apply_nullable_warehouse_scope(stmt, TwinDrift.warehouse_id, w_scope)

    needle = q.strip()
    if needle != "":
        pattern = f"%{needle}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(TwinDrift.id, needle),
                uuid_text_match(TwinDrift.entity_id, needle),
                TwinDrift.entity_type.ilike(pattern),
                TwinDrift.field.ilike(pattern),
                TwinDrift.external_source.ilike(pattern),
                TwinDrift.status.ilike(pattern),
            )
        )

    ordering = _resolve_ordering(
        sort,
        _DRIFT_SORT_COLUMNS,
        (TwinDrift.detected_at.desc(), TwinDrift.id.desc()),
        TwinDrift.id,
    )
    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [twin_drift_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _resolve_warehouse_for_drift(session: Session, row: TwinDrift) -> UUID:
    if row.warehouse_id is not None:
        return row.warehouse_id
    if row.entity_type == "Warehouse":
        return row.entity_id
    if row.entity_type in {"StockBalance", "InventoryPosition"}:
        bal = session.get(StockBalance, row.entity_id)
        if bal is not None:
            return bal.warehouse_id
    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        "库存偏差缺少仓库标识, 无法生成盘点草稿",
        status_code=422,
    )


_NUMERIC_TEXT_RE = re.compile(r"^[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$")


def _extract_decimal_value(raw_value: Any) -> Decimal | None:
    if type(raw_value) is int:
        return Decimal(raw_value)
    if type(raw_value) is str:
        text_val = raw_value.strip()
        if _NUMERIC_TEXT_RE.fullmatch(text_val) is not None:
            return parse_amount(text_val, "us")
    if type(raw_value) is dict and "amountMinor" in raw_value:
        minor = raw_value["amountMinor"]
        if type(minor) is int:
            return Decimal(minor) / Decimal("10000")
    return None


def _resolve_adjustment_amount(
    payload: TwinDriftResolveRequest,
    row: TwinDrift,
) -> Decimal:
    if payload.amount is not None and payload.amount.strip() != "":
        try:
            parsed = abs(parse_amount(payload.amount.strip(), "us"))
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "调整金额格式无效",
                details={"field": "amount"},
                status_code=422,
            ) from exc
        if parsed <= Decimal("0"):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "调整金额必须大于 0",
                details={"field": "amount"},
                status_code=422,
            )
        return parsed
    sys_dec = _extract_decimal_value(row.system_value_json)
    ext_dec = _extract_decimal_value(row.external_value_json)
    if sys_dec is not None and ext_dec is not None:
        diff = abs(ext_dec - sys_dec)
        if diff > Decimal("0"):
            return diff
    return Decimal("1.0000")


def _resolve_draft_period(session: Session, requested_period: str | None, now: datetime) -> str:
    if requested_period is not None and requested_period.strip() != "":
        return requested_period.strip()
    open_period = session.scalar(
        select(AccountingPeriod.period)
        .where(AccountingPeriod.status == "open")
        .order_by(AccountingPeriod.period.desc())
        .limit(1)
    )
    if open_period is not None:
        return str(open_period)
    return now.strftime("%Y-%m")


def _resolve_draft_currency(
    session: Session, requested_currency: str | None, store_id: UUID | None
) -> str:
    if requested_currency is not None and requested_currency.strip() != "":
        return requested_currency.strip().upper()
    if store_id is not None:
        store = session.get(Store, store_id)
        if store is not None:
            return store.currency
    return "CNY"


def _create_stock_count_draft_for_drift(
    session: Session,
    principal: Principal,
    row: TwinDrift,
    *,
    note: str | None,
    now: datetime,
) -> StockCount:
    wh_id = _resolve_warehouse_for_drift(session, row)
    wh_row = session.get(Warehouse, wh_id)
    if wh_row is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "偏差关联仓库不存在", status_code=422)
    draft = StockCount(
        id=uuid4(),
        warehouse_id=wh_id,
        status="draft",
        note=note or f"TwinDrift {row.id} 库存纠偏草稿",
        version=1,
        created_by=principal.effective_user_id,
        created_at=now,
        updated_at=now,
        posted_at=None,
    )
    session.add(draft)
    session.flush()

    target_bal = (
        session.get(StockBalance, row.entity_id)
        if row.entity_type in {"StockBalance", "InventoryPosition"}
        else None
    )
    if target_bal is not None and target_bal.warehouse_id == wh_id:
        ext_qty = row.external_value_json if type(row.external_value_json) is int else None
        session.add(
            StockCountLine(
                id=uuid4(),
                count_id=draft.id,
                line_no=1,
                internal_sku=target_bal.internal_sku,
                batch_id=target_bal.batch_id,
                book_qty=target_bal.on_hand,
                count_qty=ext_qty,
            )
        )
    else:
        balances = list(
            session.scalars(
                select(StockBalance)
                .where(StockBalance.warehouse_id == wh_id, StockBalance.on_hand != 0)
                .order_by(StockBalance.internal_sku.asc(), StockBalance.id.asc())
            )
        )
        for line_no, bal in enumerate(balances, start=1):
            session.add(
                StockCountLine(
                    id=uuid4(),
                    count_id=draft.id,
                    line_no=line_no,
                    internal_sku=bal.internal_sku,
                    batch_id=bal.batch_id,
                    book_qty=bal.on_hand,
                    count_qty=None,
                )
            )
    session.flush()
    return draft


def resolve_twin_drift(
    session: Session,
    principal: Principal,
    *,
    drift_id: str,
    payload: TwinDriftResolveRequest,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """纠偏孪生偏差: 非钱账可直接 closed; 钱账只建盘点/凭证草稿并置 resolving (medium)."""
    _require_authenticated_user(principal)
    permission_service.require(principal, "stock_reconciliation:create")
    parsed_id = _parse_uuid_or_404(drift_id, "孪生偏差不存在")
    row = session.get(TwinDrift, parsed_id)
    if row is None:
        raise not_found(message="孪生偏差不存在")
    _ensure_drift_writable_scope(principal, permission_service, row)
    _ensure_baseline_drift_version(session, row)

    payload_data = payload.model_dump(by_alias=True, mode="json")
    note = payload.note if payload.note is not None else (payload.reason or payload.comment)

    def business_action() -> dict[str, Any]:
        stmt = select(TwinDrift).where(TwinDrift.id == parsed_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="孪生偏差不存在")
        if payload.expected_version is not None and locked.version != payload.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": payload.expected_version,
                    "actualVersion": locked.version,
                },
            )
        if locked.status not in {"open", "escalated"}:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅 open 或 escalated 状态的孪生偏差可以纠偏",
                details={"status": locked.status},
                status_code=409,
            )

        before = _drift_before_snapshot(locked)
        now = datetime.now(UTC)
        draft_meta: dict[str, str] = {}

        if not locked.money_impact:
            locked.status = "resolving"
            locked.handler = "agent" if principal.is_agent else "admin"
            if principal.is_agent:
                locked.agent_attempts = int(locked.agent_attempts) + 1
            locked.correction_ref = f"direct:{locked.entity_type}:{locked.entity_id}"
            locked.resolution_note = note
        else:
            is_inventory = locked.entity_type in _INVENTORY_DRIFT_TYPES or (
                locked.warehouse_id is not None
                and locked.entity_type not in _FINANCE_PRIORITY_TYPES
            )
            if is_inventory:
                count_draft = _create_stock_count_draft_for_drift(
                    session, principal, locked, note=note, now=now
                )
                locked.correction_ref = f"StockCount:{count_draft.id}"
                draft_meta["draftKind"] = "StockCount"
                draft_meta["draftId"] = str(count_draft.id)
            else:
                amount = _resolve_adjustment_amount(payload, locked)
                period = _resolve_draft_period(session, payload.period, now)
                currency = _resolve_draft_currency(session, payload.currency, locked.store_id)
                debit_acct = _DRAFT_ACCOUNTS["fx_diff"]
                credit_acct = _DRAFT_ACCOUNTS["platform_receivable"]
                summary = f"孪生偏差调整 {locked.id}"
                voucher_draft = create_balanced_voucher_draft(
                    session,
                    store_id=locked.store_id,
                    period=period,
                    source_type="twin_drift",
                    source_id=str(locked.id),
                    currency=currency,
                    origin="agent" if principal.is_agent else "human",
                    created_by=str(principal.effective_user_id or "system"),
                    on_behalf_of=principal.on_behalf_of,
                    reverses_voucher_id=None,
                    adjusts_voucher_id=None,
                    lines=(
                        VoucherLineDraft(
                            1,
                            debit_acct.key,
                            debit_acct.code,
                            debit_acct.name,
                            amount,
                            Decimal(0),
                            summary,
                            str(locked.id),
                        ),
                        VoucherLineDraft(
                            2,
                            credit_acct.key,
                            credit_acct.code,
                            credit_acct.name,
                            Decimal(0),
                            amount,
                            summary,
                            str(locked.id),
                        ),
                    ),
                    allow_closed_period=False,
                    provenance_json={
                        "twinDriftId": str(locked.id),
                        "entityType": locked.entity_type,
                        "entityId": str(locked.entity_id),
                        "field": locked.field,
                    },
                )
                locked.correction_ref = f"Voucher:{voucher_draft.id}"
                draft_meta["draftKind"] = "Voucher"
                draft_meta["draftId"] = str(voucher_draft.id)
            locked.status = "resolving"
            locked.handler = "agent" if principal.is_agent else "admin"
            if principal.is_agent:
                locked.agent_attempts = int(locked.agent_attempts) + 1
            locked.resolution_note = note

        locked.version = int(locked.version) + 1
        locked.updated_at = now
        session.flush()
        after = twin_drift_dict(locked)
        return {
            **after,
            **action_audit(before=before, after=after),
            **draft_meta,
        }

    return dict(
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_reconciliation:create",
            risk_tier=RiskTier.MEDIUM,
            action="TwinDrift.resolve",
            entity="TwinDrift",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        )
    )


def accept_twin_drift(
    session: Session,
    principal: Principal,
    *,
    drift_id: str,
    payload: TwinDriftAcceptRequest,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """确认接受偏差: 写原因并置 accepted; 钱账偏差禁止 AI 直接确认 (403 RISK_BLOCKED)."""
    _require_authenticated_user(principal)
    permission_service.require(principal, "stock_reconciliation:approve")
    parsed_id = _parse_uuid_or_404(drift_id, "孪生偏差不存在")
    row = session.get(TwinDrift, parsed_id)
    if row is None:
        raise not_found(message="孪生偏差不存在")
    _ensure_drift_writable_scope(principal, permission_service, row)
    if row.money_impact and principal.is_agent:
        raise APIError(ErrorCode.RISK_BLOCKED, "钱账偏差须人工确认", status_code=403)
    _ensure_baseline_drift_version(session, row)

    payload_data = payload.model_dump(by_alias=True, mode="json")

    def business_action() -> dict[str, Any]:
        stmt = select(TwinDrift).where(TwinDrift.id == parsed_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="孪生偏差不存在")
        if locked.money_impact and principal.is_agent:
            raise APIError(ErrorCode.RISK_BLOCKED, "钱账偏差须人工确认", status_code=403)
        if payload.expected_version is not None and locked.version != payload.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": payload.expected_version,
                    "actualVersion": locked.version,
                },
            )
        if locked.status not in {"open", "escalated"}:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅 open 或 escalated 状态的孪生偏差可以确认接受",
                details={"status": locked.status},
                status_code=409,
            )

        before = _drift_before_snapshot(locked)
        now = datetime.now(UTC)
        locked.status = "accepted"
        locked.handler = "agent" if principal.is_agent else "admin"
        if principal.is_agent:
            locked.agent_attempts = int(locked.agent_attempts) + 1
        locked.resolution_note = payload.reason
        locked.version = int(locked.version) + 1
        locked.updated_at = now
        session.flush()
        after = twin_drift_dict(locked)
        return {
            **after,
            **action_audit(before=before, after=after),
        }

    return dict(
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_reconciliation:approve",
            risk_tier=RiskTier.MEDIUM,
            action="TwinDrift.accept",
            entity="TwinDrift",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        )
    )


def _resolve_escalation_assignee(
    session: Session, row: TwinDrift, payload: TwinDriftEscalateRequest
) -> UUID:
    candidates: list[UUID] = []
    if payload.assignee_user_id is not None:
        candidates.append(payload.assignee_user_id)
    if row.assignee_user_id is not None:
        candidates.append(row.assignee_user_id)
    if type(row.provenance_json) is dict and "batchId" in row.provenance_json:
        raw_batch = row.provenance_json["batchId"]
        if raw_batch is not None and str(raw_batch) != "":
            batch = session.get(ImportBatch, UUID(str(raw_batch)))
            if batch is not None and batch.created_by is not None:
                candidates.append(batch.created_by)
    if row.created_by is not None:
        candidates.append(row.created_by)
    for candidate_id in candidates:
        user = session.get(AppUser, candidate_id)
        if user is not None and user.is_active:
            return user.id
    raise not_found(message="未找到可用的偏差转交负责人")


def escalate_twin_drift(
    session: Session,
    principal: Principal,
    *,
    drift_id: str,
    payload: TwinDriftEscalateRequest,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """转交升级孪生偏差: 写站内 Notification 并置 escalated (medium, 24h 可撤销)."""
    _require_authenticated_user(principal)
    permission_service.require(principal, "stock_reconciliation:create")
    parsed_id = _parse_uuid_or_404(drift_id, "孪生偏差不存在")
    row = session.get(TwinDrift, parsed_id)
    if row is None:
        raise not_found(message="孪生偏差不存在")
    _ensure_drift_writable_scope(principal, permission_service, row)
    _ensure_baseline_drift_version(session, row)

    payload_data = payload.model_dump(by_alias=True, mode="json")

    def business_action() -> dict[str, Any]:
        stmt = select(TwinDrift).where(TwinDrift.id == parsed_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="孪生偏差不存在")
        if payload.expected_version is not None and locked.version != payload.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": payload.expected_version,
                    "actualVersion": locked.version,
                },
            )
        if locked.status != "open":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅 open 状态的孪生偏差可以转交升级",
                details={"status": locked.status},
                status_code=409,
            )

        target_user_id = _resolve_escalation_assignee(session, locked, payload)
        before = _drift_before_snapshot(locked)
        now = datetime.now(UTC)
        notif = Notification(
            id=uuid4(),
            recipient_user_id=target_user_id,
            kind="approval",
            status="unread",
            ref_entity="TwinDrift",
            ref_id=str(locked.id),
            payload_json={
                "driftId": str(locked.id),
                "entityType": locked.entity_type,
                "entityId": str(locked.entity_id),
                "field": locked.field,
                "reason": payload.reason,
            },
            read_at=None,
            created_at=now,
        )
        session.add(notif)
        session.flush()

        attempt_inc = len(payload.attempts) if payload.attempts else 1
        locked.status = "escalated"
        locked.handler = "uploader"
        locked.assignee_user_id = target_user_id
        locked.agent_attempts = int(locked.agent_attempts) + attempt_inc
        locked.escalation_json = {
            "notificationId": str(notif.id),
            "attempts": payload.attempts,
            "evidence": payload.evidence,
            "suggestion": payload.suggestion,
            "reason": payload.reason,
        }
        flag_modified(locked, "escalation_json")
        locked.version = int(locked.version) + 1
        locked.updated_at = now
        session.flush()

        after = twin_drift_dict(locked)
        return {
            **after,
            "notificationId": str(notif.id),
            **action_audit(before=before, after=after),
        }

    return dict(
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_reconciliation:create",
            risk_tier=RiskTier.MEDIUM,
            action="TwinDrift.escalate",
            entity="TwinDrift",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        )
    )


def _snapshot_visible(row: TwinSnapshot, s_scope: StoreScope, w_scope: WarehouseScope) -> bool:
    if isinstance(s_scope, AllStores) and isinstance(w_scope, AllWarehouses):
        return True
    raw_scope = row.scope_json
    if type(raw_scope) is not list:
        return False
    has_store_tag = False
    has_warehouse_tag = False
    for entry in raw_scope:
        if type(entry) is not str:
            continue
        if entry.startswith("store:"):
            has_store_tag = True
            store_uuid = UUID(entry.split(":", 1)[1])
            if not store_contains(s_scope, store_uuid):
                return False
        elif entry.startswith("warehouse:"):
            has_warehouse_tag = True
            wh_uuid = UUID(entry.split(":", 1)[1])
            if not warehouse_contains(w_scope, wh_uuid):
                return False
    if has_store_tag or has_warehouse_tag:
        return True
    # 全局快照 ("all" 或空) 仅在至少具备一个非空范围或全范围时返回
    return bool(s_scope) or bool(w_scope)


def list_twin_snapshots(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str,
    sort: str,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询历史孪生快照."""
    permission_service.require(principal, "report:read")
    s_scope = permission_service.store_scope(principal, "TwinSnapshot")
    w_scope = permission_service.warehouse_scope(principal, "TwinSnapshot")

    stmt = select(TwinSnapshot)
    needle = q.strip()
    if needle != "":
        pattern = f"%{needle}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(TwinSnapshot.id, needle),
                TwinSnapshot.kind.ilike(pattern),
                TwinSnapshot.hash.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _SNAPSHOT_SORT_COLUMNS,
        (TwinSnapshot.as_of.desc(), TwinSnapshot.id.desc()),
        TwinSnapshot.id,
    )
    visible_rows = [
        row
        for row in session.scalars(stmt.order_by(*ordering))
        if _snapshot_visible(row, s_scope, w_scope)
    ]
    total = len(visible_rows)
    start = (page - 1) * page_size
    page_rows = visible_rows[start : start + page_size]
    return {
        "items": [
            twin_snapshot_dict(row, principal=principal, permission_service=permission_service)
            for row in page_rows
        ],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


__all__ = [
    "TwinDriftAcceptRequest",
    "TwinDriftEscalateRequest",
    "TwinDriftResolveRequest",
    "accept_twin_drift",
    "escalate_twin_drift",
    "get_twin_entity_state",
    "list_twin_drifts",
    "list_twin_snapshots",
    "read_twin_overview",
    "read_twin_sync_status",
    "resolve_twin_drift",
    "twin_drift_dict",
    "twin_snapshot_dict",
]
