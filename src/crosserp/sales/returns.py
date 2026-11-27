"""销售退货登记(medium/可撤销)与退货处置(high/按原出库成本入库或报废)领域服务."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    EntityEvent,
    EntityVersion,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    SalesReturnLine,
    StockMovement,
    Warehouse,
)
from crosserp.iam.scope import (
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_store_scope,
    store_contains,
    warehouse_contains,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.sales.orders import sales_order_dict, sales_scopes

_SORT_COLUMNS: dict[str, Any] = {
    "id": SalesReturn.id,
    "status": SalesReturn.status,
    "disposition": SalesReturn.disposition,
    "disposedAt": SalesReturn.disposed_at,
    "createdAt": SalesReturn.created_at,
    "updatedAt": SalesReturn.updated_at,
}

_RETURNABLE_ORDER_STATUSES = frozenset({"shipped", "partially_refunded"})
_DISPOSABLE_RETURN_STATUSES = frozenset({"registered", "received"})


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


class SalesReturnLineInput(CamelModel):
    """退货明细行输入 (对应 OpenAPI SalesReturnCreateInput.lines[])."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    qty: StrictInt = Field(ge=1)

    @field_validator("internal_sku")
    @classmethod
    def strip_and_validate_sku(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("internalSku 不能为空白")
        return cleaned


class SalesReturnCreateInput(CamelModel):
    """登记退货请求模型 (对应 OpenAPI SalesReturnCreateInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    lines: list[SalesReturnLineInput] = Field(min_length=1)


class SalesReturnDisposeInput(CamelModel):
    """退货处置请求模型 (对应 OpenAPI SalesReturnDisposeInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    disposition: Literal["restock", "scrap", "vendor"]
    occurred_at: datetime = Field(alias="occurredAt")
    warehouse_id: UUID | None = Field(default=None, alias="warehouseId")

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
        raise not_found(message="销售订单不存在") from exc


def _parse_return_uuid(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="销售退货单不存在") from exc


def _load_order_lines(session: Session, order_id: UUID) -> list[SalesOrderLine]:
    return list(
        session.scalars(
            select(SalesOrderLine)
            .where(SalesOrderLine.order_id == order_id)
            .order_by(SalesOrderLine.line_no.asc())
        )
    )


def _load_return_lines(session: Session, return_id: UUID) -> list[SalesReturnLine]:
    return list(
        session.scalars(
            select(SalesReturnLine)
            .where(SalesReturnLine.return_id == return_id)
            .order_by(SalesReturnLine.line_no.asc())
        )
    )


def _return_lines_by_return(
    session: Session, return_ids: Sequence[UUID]
) -> dict[UUID, list[SalesReturnLine]]:
    grouped: dict[UUID, list[SalesReturnLine]] = defaultdict(list)
    if not return_ids:
        return grouped
    rows = session.scalars(
        select(SalesReturnLine)
        .where(SalesReturnLine.return_id.in_(return_ids))
        .order_by(SalesReturnLine.return_id.asc(), SalesReturnLine.line_no.asc())
    )
    for line in rows:
        grouped[line.return_id].append(line)
    return grouped


def _sales_return_line_dict(line: SalesReturnLine) -> dict[str, Any]:
    return {
        "id": str(line.id),
        "lineNo": line.line_no,
        "internalSku": line.internal_sku,
        "qty": line.qty,
    }


def sales_return_dict(row: SalesReturn, lines: Sequence[SalesReturnLine]) -> dict[str, Any]:
    """将 SalesReturn 序列化为 OpenAPI camelCase 字典."""
    return {
        "id": str(row.id),
        "orderId": str(row.order_id),
        "storeId": str(row.store_id),
        "warehouseId": None if row.warehouse_id is None else str(row.warehouse_id),
        "status": row.status,
        "disposition": row.disposition,
        "disposedAt": None
        if row.disposed_at is None
        else row.disposed_at.astimezone(UTC).isoformat(),
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "lines": [_sales_return_line_dict(line) for line in lines],
    }


def _apply_sales_return_scopes(
    statement: Any,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> Any:
    scoped = apply_store_scope(statement, SalesReturn.store_id, s_scope)
    if isinstance(w_scope, AllWarehouses):
        return scoped
    if not w_scope:
        return scoped.where(SalesReturn.warehouse_id.is_(None))
    return scoped.where(
        or_(SalesReturn.warehouse_id.is_(None), SalesReturn.warehouse_id.in_(w_scope))
    )


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (SalesReturn.created_at.desc(), SalesReturn.id.desc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    col = _SORT_COLUMNS[key]
    return (
        col.desc() if descending else col.asc(),
        SalesReturn.id.desc() if descending else SalesReturn.id.asc(),
    )


def _ensure_order_baseline_entity_version(
    session: Session,
    order: SalesOrder,
    lines: Sequence[SalesOrderLine],
    principal: Principal,
    permission_service: PermissionService,
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "SalesOrder",
            EntityVersion.entity_id == str(order.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="SalesOrder",
                entity_id=str(order.id),
                version=int(order.version),
                changed_at=order.created_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="SalesOrder.create",
                before_json=None,
                after_json=sales_order_dict(order, lines, principal, permission_service),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _ensure_return_baseline_entity_version(
    session: Session,
    ret: SalesReturn,
    lines: Sequence[SalesReturnLine],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "SalesReturn",
            EntityVersion.entity_id == str(ret.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="SalesReturn",
                entity_id=str(ret.id),
                version=int(ret.version),
                changed_at=ret.created_at,
                actor_type="human",
                actor_id=ret.created_by,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="SalesReturn.create",
                before_json=None,
                after_json=sales_return_dict(ret, lines),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _validate_order_access(
    session: Session,
    order_id: UUID,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    *,
    lock_row: bool,
) -> SalesOrder:
    stmt = select(SalesOrder).where(SalesOrder.id == order_id)
    if lock_row and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    order = session.scalar(stmt)
    if order is None:
        raise not_found(message="销售订单不存在")
    if not store_contains(s_scope, order.store_id):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出店铺数据范围",
            details={"orderId": str(order.id)},
            status_code=403,
        )
    if order.warehouse_id is not None and not warehouse_contains(w_scope, order.warehouse_id):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出仓库数据范围",
            details={"orderId": str(order.id)},
            status_code=403,
        )
    return order


def _validate_return_create_lines(
    session: Session,
    order: SalesOrder,
    order_lines: Sequence[SalesOrderLine],
    input_lines: Sequence[SalesReturnLineInput],
) -> None:
    if order.status not in _RETURNABLE_ORDER_STATUSES:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已发货或部分退款的销售订单允许登记退货",
            details={"orderId": str(order.id), "status": order.status},
            status_code=409,
        )

    seen_skus: set[str] = set()
    for item in input_lines:
        if item.internal_sku in seen_skus:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "退货明细存在重复 SKU",
                details={"field": "lines", "internalSku": item.internal_sku},
                status_code=422,
            )
        seen_skus.add(item.internal_sku)

    ordered_qty_by_sku: dict[str, int] = defaultdict(int)
    for ol in order_lines:
        ordered_qty_by_sku[ol.internal_sku] += ol.qty

    returned_rows = session.execute(
        select(SalesReturnLine.internal_sku, func.sum(SalesReturnLine.qty))
        .join(SalesReturn, SalesReturn.id == SalesReturnLine.return_id)
        .where(
            SalesReturn.order_id == order.id,
            SalesReturn.status != "cancelled",
        )
        .group_by(SalesReturnLine.internal_sku)
    ).all()
    already_returned: dict[str, int] = defaultdict(int)
    for sku, total in returned_rows:
        if total is not None:
            already_returned[str(sku)] = int(total)

    for item in input_lines:
        if item.internal_sku not in ordered_qty_by_sku:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "退货 SKU 不在原销售订单明细中",
                details={
                    "field": "lines",
                    "orderId": str(order.id),
                    "internalSku": item.internal_sku,
                },
                status_code=422,
            )
        ordered_qty = ordered_qty_by_sku[item.internal_sku]
        prior_qty = already_returned[item.internal_sku]
        if prior_qty + item.qty > ordered_qty:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "累计退货数量超过原订单数量",
                details={
                    "orderId": str(order.id),
                    "internalSku": item.internal_sku,
                    "orderedQty": ordered_qty,
                    "alreadyReturnedQty": prior_qty,
                    "requestedQty": item.qty,
                },
                status_code=422,
            )


def _format_return_create_response(
    session: Session,
    order_id: UUID,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "SalesOrder",
            EntityVersion.entity_id == str(order_id),
            EntityVersion.version == version_num,
        )
    )
    response: dict[str, Any] = {
        "id": str(dispatched["id"]),
        "returnId": str(dispatched["returnId"]),
        "orderId": str(dispatched["orderId"]),
        "storeId": str(dispatched["storeId"]),
        "warehouseId": dispatched["warehouseId"],
        "status": str(dispatched["status"]),
        "disposition": dispatched["disposition"],
        "disposedAt": dispatched["disposedAt"],
        "version": version_num,
        "returnVersion": int(dispatched["returnVersion"]),
        "orderVersion": int(dispatched["orderVersion"]),
        "lines": list(dispatched["lines"]),
        "createdBy": dispatched["createdBy"],
        "createdAt": str(dispatched["createdAt"]),
        "updatedAt": str(dispatched["updatedAt"]),
        "approvalId": dispatched["approvalId"],
        "jobId": dispatched["jobId"],
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    if "undoId" in dispatched:
        response["undoId"] = dispatched["undoId"]
    return response


def _validate_dispose_access(
    session: Session,
    return_id: UUID,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    *,
    disposition: str,
    warehouse_id: UUID | None,
    lock_row: bool,
) -> tuple[SalesReturn, SalesOrder]:
    """校验退货单存在性、所属订单、双维范围及 restock 仓库合法性与范围."""
    stmt = select(SalesReturn).where(SalesReturn.id == return_id)
    if lock_row and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    ret = session.scalar(stmt)
    if ret is None:
        raise not_found(message="销售退货单不存在")

    order = session.get(SalesOrder, ret.order_id)
    if order is None:
        raise not_found(message="关联销售订单不存在")

    ret_id_text = str(ret.id)
    if not store_contains(s_scope, ret.store_id) or not store_contains(s_scope, order.store_id):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出店铺数据范围",
            details={"returnId": ret_id_text},
            status_code=403,
        )
    if ret.warehouse_id is not None and not warehouse_contains(w_scope, ret.warehouse_id):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出仓库数据范围",
            details={"returnId": ret_id_text},
            status_code=403,
        )
    if order.warehouse_id is not None and not warehouse_contains(w_scope, order.warehouse_id):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出仓库数据范围",
            details={"returnId": ret_id_text},
            status_code=403,
        )

    if disposition == "restock":
        if warehouse_id is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "restock 处置必须指定入库仓库",
                details={"rule": "WAREHOUSE_REQUIRED", "returnId": ret_id_text},
                status_code=422,
            )
        warehouse = session.get(Warehouse, warehouse_id)
        if warehouse is None:
            raise not_found(message="目标仓库不存在")
        if warehouse_id == TRANSIT_WAREHOUSE_ID or warehouse.kind == "transit":
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "退货不得入库至系统在途仓",
                details={"rule": "KIND_TRANSIT_FORBIDDEN", "warehouseId": str(warehouse.id)},
                status_code=422,
            )
        if not warehouse_contains(w_scope, warehouse_id):
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED,
                "超出目标仓库数据范围",
                details={"returnId": ret_id_text, "warehouseId": str(warehouse_id)},
                status_code=403,
            )

    return ret, order


def _execute_sales_return_dispose(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    return_id: UUID,
    expected_version: int,
    disposition: str,
    occurred_utc: datetime,
    warehouse_id: UUID | None,
) -> dict[str, Any]:
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesReturn")
    ret, _ = _validate_dispose_access(
        session,
        return_id,
        s_scope,
        w_scope,
        disposition=disposition,
        warehouse_id=warehouse_id,
        lock_row=True,
    )
    if ret.status not in _DISPOSABLE_RETURN_STATUSES:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前状态的退货单不允许处置",
            details={"returnId": str(ret.id), "status": ret.status},
            status_code=409,
        )
    if ret.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={
                "returnId": str(ret.id),
                "expectedVersion": expected_version,
                "actualVersion": ret.version,
            },
            status_code=409,
        )

    lines = _load_return_lines(session, ret.id)
    if not lines:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "退货单缺少明细行, 无法处置",
            details={"returnId": str(ret.id)},
            status_code=422,
        )

    _ensure_return_baseline_entity_version(session, ret, lines)
    before = sales_return_dict(ret, lines)

    target_warehouse_id: UUID | None
    if disposition == "restock":
        assert warehouse_id is not None
        target_warehouse_id = warehouse_id
        for line in lines:
            movements = list(
                session.scalars(
                    select(StockMovement).where(
                        StockMovement.source_type == "sales_order_ship",
                        StockMovement.source_id == ret.order_id,
                        StockMovement.internal_sku == line.internal_sku,
                    )
                )
            )
            orig_qty = sum(-mv.qty_delta for mv in movements)
            orig_amount_minor = sum(to_amount_minor(-mv.value_delta_minor) for mv in movements)
            if orig_qty <= 0 or orig_amount_minor < 0:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "找不到原订单出库成本流水, 禁止按当前移动加权成本退货入库",
                    details={
                        "rule": "ORIGINAL_ISSUE_MISSING",
                        "returnId": str(ret.id),
                        "orderId": str(ret.order_id),
                        "internalSku": line.internal_sku,
                    },
                    status_code=422,
                )
            restock_amount_minor = (orig_amount_minor * line.qty + orig_qty // 2) // orig_qty
            post_stock_movement(
                session,
                warehouse_id=target_warehouse_id,
                internal_sku=line.internal_sku,
                batch_id=None,
                qty_delta=line.qty,
                value_delta_minor=restock_amount_minor,
                source_type="sales_return_dispose",
                source_id=ret.id,
                posted_at=occurred_utc,
            )

    else:
        target_warehouse_id = None

    now = datetime.now(UTC)
    ret.status = "disposed"
    ret.disposition = disposition
    ret.warehouse_id = target_warehouse_id
    ret.disposed_at = occurred_utc
    ret.version += 1
    ret.updated_at = now
    session.flush()

    after = sales_return_dict(ret, lines)
    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="sales.return.disposed",
            entity_type="SalesReturn",
            entity_id=str(ret.id),
            action_id="SalesReturn.dispose",
            payload_json={
                "returnId": str(ret.id),
                "orderId": str(ret.order_id),
                "storeId": str(ret.store_id),
                "warehouseId": None if ret.warehouse_id is None else str(ret.warehouse_id),
                "disposition": ret.disposition,
                "disposedAt": occurred_utc.isoformat(),
                "version": ret.version,
            },
            created_at=now,
        )
    )
    session.flush()
    return {
        **after,
        **action_audit(before=before, after=after),
    }


def _format_dispose_response(
    session: Session,
    return_id: UUID,
    fallback_version: int,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    if dispatched["applied"] is False:
        return {
            "id": str(return_id),
            "status": str(dispatched["status"]),
            "version": fallback_version,
            "approvalId": str(dispatched["approvalId"]),
            "jobId": None,
            "applied": False,
        }

    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "SalesReturn",
            EntityVersion.entity_id == str(return_id),
            EntityVersion.version == version_num,
        )
    )
    approval_id = None
    if "approvalId" in dispatched:
        approval_id = dispatched["approvalId"]
    response: dict[str, Any] = {
        "id": str(return_id),
        "returnId": str(return_id),
        "orderId": str(dispatched["orderId"]),
        "storeId": str(dispatched["storeId"]),
        "warehouseId": dispatched["warehouseId"],
        "status": str(dispatched["status"]),
        "disposition": dispatched["disposition"],
        "disposedAt": dispatched["disposedAt"],
        "version": version_num,
        "lines": list(dispatched["lines"]),
        "approvalId": approval_id,
        "jobId": None,
        "applied": True,
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    return response


def list_sales_returns(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """按店铺与仓库双维范围分页查询销售退货单列表."""
    permission_service.require(principal, "sales_order:read")
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesReturn")
    statement = _apply_sales_return_scopes(select(SalesReturn), s_scope, w_scope)
    if q is not None and q != "":
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                SalesReturn.status.ilike(pattern),
                SalesReturn.disposition.ilike(pattern),
                SalesReturn.order_id.in_(
                    select(SalesOrder.id).where(SalesOrder.order_no.ilike(pattern))
                ),
                SalesReturn.id.in_(
                    select(SalesReturnLine.return_id).where(
                        SalesReturnLine.internal_sku.ilike(pattern)
                    )
                ),
            )
        )
    ordering = _resolve_ordering(sort)
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    lines_map = _return_lines_by_return(session, [row.id for row in rows])
    items = [sales_return_dict(row, lines_map[row.id]) for row in rows]
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_sales_return(
    session: Session,
    principal: Principal,
    raw_order_id: str,
    payload: SalesReturnCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """登记销售退货 (medium 风险, 24h 可通过 SalesReturn.cancel 撤销)."""
    permission_service.require(principal, "sales_order:write")
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesOrder")
    order_id = _parse_order_uuid(raw_order_id)
    order = _validate_order_access(session, order_id, s_scope, w_scope, lock_row=False)

    payload_data = {
        "orderId": str(order_id),
        "expectedVersion": payload.expected_version,
        "lines": [{"internalSku": item.internal_sku, "qty": item.qty} for item in payload.lines],
    }

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SalesOrder.returns",
        )
        if replay is not None:
            return _format_return_create_response(session, order_id, cast(dict[str, Any], replay))

    order_lines = _load_order_lines(session, order.id)
    _validate_return_create_lines(session, order, order_lines, payload.lines)
    _ensure_order_baseline_entity_version(
        session, order, order_lines, principal, permission_service
    )

    def business_action() -> dict[str, Any]:
        locked_order = _validate_order_access(session, order_id, s_scope, w_scope, lock_row=True)
        locked_order_lines = _load_order_lines(session, locked_order.id)
        _validate_return_create_lines(session, locked_order, locked_order_lines, payload.lines)

        now = datetime.now(UTC)
        return_id = uuid4()
        ret = SalesReturn(
            id=return_id,
            order_id=locked_order.id,
            store_id=locked_order.store_id,
            warehouse_id=None,
            status="received",
            disposition=None,
            disposed_at=None,
            version=1,
            created_by=principal.effective_user_id or principal.user_id,
            created_at=now,
            updated_at=now,
        )
        session.add(ret)
        ret_lines: list[SalesReturnLine] = []
        for idx, item in enumerate(payload.lines, start=1):
            line_row = SalesReturnLine(
                id=uuid4(),
                return_id=return_id,
                line_no=idx,
                internal_sku=item.internal_sku,
                qty=item.qty,
            )
            ret_lines.append(line_row)
            session.add(line_row)

        locked_order.version += 1
        locked_order.updated_at = now
        session.flush()

        ret_snapshot = sales_return_dict(ret, ret_lines)
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="SalesReturn",
                entity_id=str(ret.id),
                version=1,
                changed_at=now,
                actor_type="agent" if principal.is_agent else "human",
                actor_id=principal.user_id,
                on_behalf_of=principal.on_behalf_of,
                delegation_id=principal.delegation_id,
                run_id=principal.run_id,
                is_subagent=principal.is_subagent,
                channel=principal.channel,
                action_id="SalesReturn.create",
                before_json=None,
                after_json=ret_snapshot,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()

        # before 仅带 storeId(及非空 warehouseId) 供 AgentUndo 复核范围, 走 SalesReturn.cancel.
        undo_before: dict[str, Any] = {"storeId": str(locked_order.store_id)}
        if locked_order.warehouse_id is not None:
            undo_before["warehouseId"] = str(locked_order.warehouse_id)

        order_after = sales_order_dict(
            locked_order, locked_order_lines, principal, permission_service
        )
        return {
            **ret_snapshot,
            "returnId": str(ret.id),
            "returnVersion": ret.version,
            "orderVersion": locked_order.version,
            "approvalId": None,
            "jobId": None,
            **action_audit(
                before=undo_before,
                after={**order_after, "createdReturn": ret_snapshot},
            ),
            "undo": {
                "action": "SalesReturn.cancel",
                "payload": {
                    "returnId": str(ret.id),
                    "permission": "sales_order:write",
                },
            },
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="sales_order:write",
            risk_tier=RiskTier.MEDIUM,
            action="SalesOrder.returns",
            entity="SalesOrder",
            entity_id=order.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _format_return_create_response(session, order.id, dispatched)


def dispose_sales_return(
    session: Session,
    principal: Principal,
    raw_return_id: str,
    payload: SalesReturnDisposeInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """销售退货处置 (high 风险: restock 按原出库流水成本入库, scrap/vendor 不入库)."""
    permission_service.require(principal, "delivery_note:submit")
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesReturn")
    return_id = _parse_return_uuid(raw_return_id)
    ret, _ = _validate_dispose_access(
        session,
        return_id,
        s_scope,
        w_scope,
        disposition=payload.disposition,
        warehouse_id=payload.warehouse_id,
        lock_row=False,
    )

    occurred_utc = payload.occurred_at.astimezone(UTC)
    payload_data: dict[str, Any] = {
        "returnId": str(return_id),
        "expectedVersion": payload.expected_version,
        "disposition": payload.disposition,
        "occurredAt": occurred_utc.isoformat(),
        "warehouseId": None if payload.warehouse_id is None else str(payload.warehouse_id),
    }

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SalesReturn.dispose",
        )
        if replay is not None:
            return _format_dispose_response(
                session,
                return_id,
                payload.expected_version,
                cast(dict[str, Any], replay),
            )

    if ret.status not in _DISPOSABLE_RETURN_STATUSES:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前状态的退货单不允许处置",
            details={"returnId": str(ret.id), "status": ret.status},
            status_code=409,
        )
    if ret.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={
                "returnId": str(ret.id),
                "expectedVersion": payload.expected_version,
                "actualVersion": ret.version,
            },
            status_code=409,
        )

    lines = _load_return_lines(session, ret.id)
    _ensure_return_baseline_entity_version(session, ret, lines)

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="delivery_note:submit",
            risk_tier=RiskTier.HIGH,
            action="SalesReturn.dispose",
            entity="SalesReturn",
            entity_id=ret.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_sales_return_dispose(
                session,
                principal,
                permission_service,
                return_id=ret.id,
                expected_version=payload.expected_version,
                disposition=payload.disposition,
                occurred_utc=occurred_utc,
                warehouse_id=payload.warehouse_id,
            ),
        ),
    )
    return _format_dispose_response(session, ret.id, ret.version, dispatched)


def sales_return_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与校验的当前退货单版本号读取."""
    row = session.get(SalesReturn, UUID(entity_id))
    if row is None:
        raise not_found(message="销售退货单不存在")
    return row.version


def apply_sales_return_dispose(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 SalesReturn.dispose."""
    effect_payload = effect["payload"]
    return_id = UUID(str(effect["entityId"]))
    expected_version = int(effect["boundVersion"])
    disposition = str(effect_payload["disposition"])
    occurred_utc = _require_aware_utc(datetime.fromisoformat(str(effect_payload["occurredAt"])))
    raw_warehouse_id = effect_payload["warehouseId"]
    warehouse_id = None if raw_warehouse_id is None else UUID(str(raw_warehouse_id))
    return _execute_sales_return_dispose(
        session,
        principal,
        permission_service,
        return_id=return_id,
        expected_version=expected_version,
        disposition=disposition,
        occurred_utc=occurred_utc,
        warehouse_id=warehouse_id,
    )


register_effect("SalesReturn.dispose", apply_sales_return_dispose, sales_return_version)

__all__ = [
    "SalesReturnCreateInput",
    "SalesReturnDisposeInput",
    "SalesReturnLineInput",
    "apply_sales_return_dispose",
    "create_sales_return",
    "dispose_sales_return",
    "list_sales_returns",
    "sales_return_dict",
    "sales_return_version",
]
