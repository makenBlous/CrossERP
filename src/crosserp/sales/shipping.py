"""销售订单单笔与批量出库领域服务及高风险审批生效回调."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import (
    EntityEvent,
    EntityVersion,
    SalesOrder,
    SalesOrderLine,
    StockBalance,
    Warehouse,
)
from crosserp.iam.scope import StoreScope, WarehouseScope, store_contains, warehouse_contains
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.sales.orders import sales_order_dict, sales_scopes


def _reject_numeric_timestamp(value: Any) -> Any:
    if type(value) in {int, float, bool}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "occurredAt 必须是合法 ISO-8601 日期时间字符串",
            details={"field": "occurredAt"},
            status_code=422,
        )
    return value


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "occurredAt 必须包含时区信息",
            details={"field": "occurredAt"},
            status_code=422,
        )
    return value.astimezone(UTC)


class SalesOrderShipInput(CamelModel):
    """单个销售订单发货请求模型 (对应 OpenAPI SalesOrderShipInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    occurred_at: datetime = Field(alias="occurredAt")

    @field_validator("occurred_at", mode="before")
    @classmethod
    def reject_numeric_occurred_at(cls, value: Any) -> Any:
        return _reject_numeric_timestamp(value)

    @field_validator("occurred_at")
    @classmethod
    def validate_occurred_at(cls, value: datetime) -> datetime:
        return _require_aware_utc(value)


class SalesOrderBatchItemInput(CamelModel):
    """批量发货中的单笔订单条目."""

    id: UUID
    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)


class SalesOrderBatchShipInput(CamelModel):
    """批量销售订单发货请求模型 (对应 OpenAPI SalesOrderBatchShipInput)."""

    orders: list[SalesOrderBatchItemInput] = Field(min_length=1, max_length=50)
    occurred_at: datetime = Field(alias="occurredAt")

    @field_validator("occurred_at", mode="before")
    @classmethod
    def reject_numeric_occurred_at(cls, value: Any) -> Any:
        return _reject_numeric_timestamp(value)

    @field_validator("occurred_at")
    @classmethod
    def validate_occurred_at(cls, value: datetime) -> datetime:
        return _require_aware_utc(value)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _parse_order_uuid(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise APIError(
            ErrorCode.NOT_FOUND,
            "销售订单不存在",
            details={"orderId": raw_id},
            status_code=404,
        ) from exc


def _load_order_lines(session: Session, order_id: UUID) -> list[SalesOrderLine]:
    return list(
        session.scalars(
            select(SalesOrderLine)
            .where(SalesOrderLine.order_id == order_id)
            .order_by(SalesOrderLine.line_no.asc())
        )
    )


def _ensure_baseline_entity_version(
    session: Session,
    row: SalesOrder,
    lines: Sequence[SalesOrderLine],
    principal: Principal,
    permission_service: PermissionService,
) -> None:
    """为投射或测试直插的销售订单补齐基线 EntityVersion, 避免 boundVersion=0 冲突."""
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "SalesOrder",
            EntityVersion.entity_id == str(row.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="SalesOrder",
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
                action_id="SalesOrder.create",
                before_json=None,
                after_json=sales_order_dict(row, lines, principal, permission_service),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _current_entity_version(session: Session, order_id: UUID) -> int:
    value = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == "SalesOrder",
            EntityVersion.entity_id == str(order_id),
        )
    )
    return 0 if value is None else int(value)


def _validate_order_access(
    session: Session,
    order_id: UUID,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    *,
    lock_row: bool,
) -> SalesOrder:
    """校验订单存在性与店铺/仓库双维访问范围(不含业务状态与版本)."""
    stmt = select(SalesOrder).where(SalesOrder.id == order_id)
    if lock_row and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    order = session.scalar(stmt)
    if order is None:
        raise APIError(
            ErrorCode.NOT_FOUND,
            "销售订单不存在",
            details={"orderId": str(order_id)},
            status_code=404,
        )

    order_id_text = str(order.id)
    if order.warehouse_id is None:
        if not store_contains(s_scope, order.store_id):
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED,
                "超出店铺数据范围",
                details={"orderId": order_id_text},
                status_code=403,
            )
        return order

    if not store_contains(s_scope, order.store_id) or not warehouse_contains(
        w_scope, order.warehouse_id
    ):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出数据范围",
            details={"orderId": order_id_text},
            status_code=403,
        )
    return order


def _validate_order_for_ship(
    session: Session,
    order_id: UUID,
    expected_version: int,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    *,
    lock_row: bool,
) -> tuple[SalesOrder, list[SalesOrderLine]]:
    order = _validate_order_access(session, order_id, s_scope, w_scope, lock_row=lock_row)
    order_id_text = str(order.id)
    if order.warehouse_id is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "销售订单缺少履约仓库",
            details={"rule": "WAREHOUSE_REQUIRED", "orderId": order_id_text},
            status_code=422,
        )

    warehouse = session.get(Warehouse, order.warehouse_id)
    if warehouse is None:
        raise APIError(
            ErrorCode.NOT_FOUND,
            "履约仓库不存在",
            details={"orderId": order_id_text, "warehouseId": str(order.warehouse_id)},
            status_code=404,
        )
    if order.warehouse_id == TRANSIT_WAREHOUSE_ID or warehouse.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "销售订单不得从系统在途仓发货",
            details={"rule": "KIND_TRANSIT_FORBIDDEN", "orderId": order_id_text},
            status_code=422,
        )
    if order.fulfillment == "FBA" and warehouse.kind != "FBA":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "FBA 订单必须指定 kind=FBA 的履约仓库",
            details={
                "orderId": order_id_text,
                "warehouseId": str(warehouse.id),
                "warehouseKind": warehouse.kind,
            },
            status_code=422,
        )

    if order.status != "pending":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 pending 状态的销售订单允许发货",
            details={"orderId": order_id_text, "status": order.status},
            status_code=409,
        )
    if order.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={
                "orderId": order_id_text,
                "expectedVersion": expected_version,
                "actualVersion": order.version,
            },
            status_code=409,
        )

    lines = _load_order_lines(session, order.id)
    if not lines:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "销售订单缺少明细行, 无法发货",
            details={"orderId": order_id_text},
            status_code=422,
        )
    return order, lines


def _select_issue_batch_id(
    session: Session,
    warehouse_id: UUID,
    internal_sku: str,
    qty: int,
) -> UUID | None:
    """优先使用足额无批次库存, 否则选取首个足额可售批次, 不足时由 post_stock_movement 拒绝."""
    unbatched = session.scalar(
        select(StockBalance).where(
            StockBalance.warehouse_id == warehouse_id,
            StockBalance.internal_sku == internal_sku,
            StockBalance.batch_key == "",
        )
    )
    if unbatched is not None and unbatched.is_sellable and unbatched.on_hand >= qty:
        return None
    batched = session.scalar(
        select(StockBalance)
        .where(
            StockBalance.warehouse_id == warehouse_id,
            StockBalance.internal_sku == internal_sku,
            StockBalance.batch_id.is_not(None),
            StockBalance.is_sellable.is_(True),
            StockBalance.on_hand >= qty,
        )
        .order_by(StockBalance.updated_at.asc(), StockBalance.batch_key.asc())
    )
    if batched is not None:
        return batched.batch_id
    return None


def _execute_sales_orders_ship(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    order_specs: Sequence[tuple[UUID, int]],
    occurred_utc: datetime,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """在同一事务内逐笔校验、扣减库存、推进状态并落盘审计/版本/事件."""
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesOrder")
    now = datetime.now(UTC)
    audit_recorder = DefaultAuditRecorder(session)

    first_audit: dict[str, Any] = {}
    first_after: dict[str, Any] = {}
    shipped_order_ids: list[str] = []

    for index, (order_id, expected_version) in enumerate(order_specs):
        order, lines = _validate_order_for_ship(
            session,
            order_id,
            expected_version,
            s_scope,
            w_scope,
            lock_row=True,
        )
        _ensure_baseline_entity_version(session, order, lines, principal, permission_service)
        assert order.warehouse_id is not None

        before = sales_order_dict(order, lines, principal, permission_service)
        for line in lines:
            issue_batch_id = _select_issue_batch_id(
                session, order.warehouse_id, line.internal_sku, line.qty
            )
            try:
                post_stock_movement(
                    session,
                    warehouse_id=order.warehouse_id,
                    internal_sku=line.internal_sku,
                    batch_id=issue_batch_id,
                    qty_delta=-line.qty,
                    value_delta_minor=None,
                    source_type="sales_order_ship",
                    source_id=order.id,
                    posted_at=occurred_utc,
                )
            except APIError as exc:
                raise APIError(
                    exc.code,
                    exc.message,
                    details={**exc.details, "orderId": str(order.id)},
                    status_code=exc.status_code,
                ) from exc

        order.status = "shipped"
        order.shipped_at = occurred_utc
        order.version += 1
        order.updated_at = now
        session.flush()

        after = sales_order_dict(order, lines, principal, permission_service)
        order_audit = dict(action_audit(before=before, after=after))
        shipped_order_ids.append(str(order.id))

        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="sales.order.shipped",
                entity_type="SalesOrder",
                entity_id=str(order.id),
                action_id="SalesOrder.ship",
                payload_json={
                    "orderId": str(order.id),
                    "storeId": str(order.store_id),
                    "warehouseId": str(order.warehouse_id),
                    "fulfillment": order.fulfillment,
                    "shippedAt": occurred_utc.isoformat(),
                    "version": order.version,
                },
                created_at=now,
            )
        )

        if index == 0:
            first_audit = order_audit
            first_after = after
        else:
            audit_row = audit_recorder.record(
                principal=principal,
                entity="SalesOrder",
                action="SalesOrder.ship",
                diff=order_audit["diff"],
                request_id=request_id,
                tool_call_id=tool_call_id,
            )
            current_ver = _current_entity_version(session, order.id)
            session.add(
                EntityVersion(
                    id=uuid4(),
                    entity_type="SalesOrder",
                    entity_id=str(order.id),
                    version=current_ver + 1,
                    changed_at=now,
                    actor_type="agent" if principal.is_agent else "human",
                    actor_id=principal.user_id,
                    on_behalf_of=principal.on_behalf_of,
                    delegation_id=principal.delegation_id,
                    run_id=principal.run_id,
                    is_subagent=principal.is_subagent,
                    channel=principal.channel,
                    action_id="SalesOrder.ship",
                    before_json=order_audit["before"],
                    after_json=order_audit["after"],
                    diff_json=order_audit["diff"],
                    audit_log_id=audit_row.id,
                )
            )
            session.flush()

    session.flush()
    return {
        **first_after,
        "shippedOrderIds": shipped_order_ids,
        **first_audit,
    }


def _format_ship_response(
    session: Session,
    entity_id: UUID,
    fallback_version: int,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    if dispatched["applied"] is False:
        return {
            "id": str(entity_id),
            "status": str(dispatched["status"]),
            "version": fallback_version,
            "approvalId": str(dispatched["approvalId"]),
            "jobId": None,
            "applied": False,
        }

    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "SalesOrder",
            EntityVersion.entity_id == str(entity_id),
            EntityVersion.version == version_num,
        )
    )
    approval_id = None
    if "approvalId" in dispatched:
        approval_id = dispatched["approvalId"]
    response: dict[str, Any] = {
        "id": str(entity_id),
        "status": str(dispatched["status"]),
        "version": version_num,
        "approvalId": approval_id,
        "jobId": None,
        "applied": True,
        "shippedOrderIds": list(dispatched["shippedOrderIds"]),
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    return response


def ship_sales_order(
    session: Session,
    principal: Principal,
    raw_order_id: str,
    payload: SalesOrderShipInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """单个销售订单发货 (high 风险, 扣减履约仓库存)."""
    permission_service.require(principal, "delivery_note:submit")
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesOrder")
    order_id = _parse_order_uuid(raw_order_id)
    _validate_order_access(session, order_id, s_scope, w_scope, lock_row=False)

    occurred_utc = payload.occurred_at.astimezone(UTC)
    payload_data = {
        "orderId": str(order_id),
        "expectedVersion": payload.expected_version,
        "occurredAt": occurred_utc.isoformat(),
    }

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SalesOrder.ship",
        )
        if replay is not None:
            return _format_ship_response(
                session, order_id, payload.expected_version, cast(dict[str, Any], replay)
            )

    order, lines = _validate_order_for_ship(
        session,
        order_id,
        payload.expected_version,
        s_scope,
        w_scope,
        lock_row=False,
    )
    _ensure_baseline_entity_version(session, order, lines, principal, permission_service)

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="delivery_note:submit",
            risk_tier=RiskTier.HIGH,
            action="SalesOrder.ship",
            entity="SalesOrder",
            entity_id=order.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_sales_orders_ship(
                session,
                principal,
                permission_service,
                order_specs=[(order.id, payload.expected_version)],
                occurred_utc=occurred_utc,
                request_id=request_id,
                tool_call_id=tool_call_id,
            ),
        ),
    )
    return _format_ship_response(session, order.id, order.version, dispatched)


def ship_sales_orders(
    session: Session,
    principal: Principal,
    payload: SalesOrderBatchShipInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """批量销售订单发货 (high 风险, 整批原子事务)."""
    permission_service.require(principal, "delivery_note:submit")
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesOrder")

    seen_ids: set[UUID] = set()
    for item in payload.orders:
        if item.id in seen_ids:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "批量发货订单列表存在重复订单",
                details={"orderId": str(item.id)},
                status_code=422,
            )
        seen_ids.add(item.id)

    for item in payload.orders:
        _validate_order_access(session, item.id, s_scope, w_scope, lock_row=False)

    occurred_utc = payload.occurred_at.astimezone(UTC)
    payload_data = {
        "orders": [
            {"id": str(item.id), "expectedVersion": item.expected_version}
            for item in payload.orders
        ],
        "occurredAt": occurred_utc.isoformat(),
    }
    first_item = payload.orders[0]

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SalesOrder.ship",
        )
        if replay is not None:
            return _format_ship_response(
                session,
                first_item.id,
                first_item.expected_version,
                cast(dict[str, Any], replay),
            )

    order_specs: list[tuple[UUID, int]] = []
    first_order_version = first_item.expected_version
    for index, item in enumerate(payload.orders):
        order, lines = _validate_order_for_ship(
            session,
            item.id,
            item.expected_version,
            s_scope,
            w_scope,
            lock_row=False,
        )
        _ensure_baseline_entity_version(session, order, lines, principal, permission_service)
        order_specs.append((order.id, item.expected_version))
        if index == 0:
            first_order_version = order.version

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="delivery_note:submit",
            risk_tier=RiskTier.HIGH,
            action="SalesOrder.ship",
            entity="SalesOrder",
            entity_id=first_item.id,
            payload=payload_data,
            expected_version=first_item.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_sales_orders_ship(
                session,
                principal,
                permission_service,
                order_specs=order_specs,
                occurred_utc=occurred_utc,
                request_id=request_id,
                tool_call_id=tool_call_id,
            ),
        ),
    )
    return _format_ship_response(session, first_item.id, first_order_version, dispatched)


def sales_order_ship_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与校验的当前销售订单版本号读取."""
    row = session.get(SalesOrder, UUID(entity_id))
    if row is None:
        raise APIError(
            ErrorCode.NOT_FOUND,
            "销售订单不存在",
            details={"orderId": entity_id},
            status_code=404,
        )
    return row.version


def apply_sales_order_ship(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 SalesOrder.ship (支持单笔与批量)."""
    effect_payload = effect["payload"]
    occurred_utc = _require_aware_utc(datetime.fromisoformat(str(effect_payload["occurredAt"])))
    if "orders" in effect_payload:
        order_specs = [
            (UUID(str(item["id"])), int(item["expectedVersion"]))
            for item in effect_payload["orders"]
        ]
    else:
        order_specs = [(UUID(str(effect["entityId"])), int(effect["boundVersion"]))]
    return _execute_sales_orders_ship(
        session,
        principal,
        permission_service,
        order_specs=order_specs,
        occurred_utc=occurred_utc,
        request_id=effect["requestId"],
        tool_call_id=None,
    )


register_effect("SalesOrder.ship", apply_sales_order_ship, sales_order_ship_version)

__all__ = [
    "SalesOrderBatchItemInput",
    "SalesOrderBatchShipInput",
    "SalesOrderShipInput",
    "apply_sales_order_ship",
    "sales_order_ship_version",
    "ship_sales_order",
    "ship_sales_orders",
]
