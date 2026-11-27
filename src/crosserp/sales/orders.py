"""销售订单、多渠道只读投影、履约查询与双维数据范围共用助手。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC
from typing import Any
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import SalesOrder, SalesOrderLine, Store
from crosserp.iam.scope import (
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_store_scope,
    store_contains,
    warehouse_contains,
)
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_BUYER_FIELD_PERMISSIONS: dict[str, str] = {
    "buyerName": "buyer.contact:read",
    "buyerEmail": "buyer.contact:read",
}

_ORDER_SORT_COLUMNS: dict[str, Any] = {
    "id": SalesOrder.id,
    "orderNo": SalesOrder.order_no,
    "orderedAt": SalesOrder.ordered_at,
    "status": SalesOrder.status,
    "fulfillment": SalesOrder.fulfillment,
    "shippedAt": SalesOrder.shipped_at,
    "createdAt": SalesOrder.created_at,
    "updatedAt": SalesOrder.updated_at,
}

_CHANNEL_SORT_COLUMNS: dict[str, Any] = {
    "id": Store.id,
    "name": Store.name,
    "platform": Store.platform,
    "marketplace": Store.marketplace,
    "currency": Store.currency,
}


def sales_scopes(
    principal: Principal,
    permission_service: PermissionService,
    entity: str,
) -> tuple[StoreScope, WarehouseScope]:
    """同时解析店铺与仓库范围, 确保任一未实现维度触发 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    s_scope = permission_service.store_scope(principal, entity)
    w_scope = permission_service.warehouse_scope(principal, entity)
    return s_scope, w_scope


def order_in_scope(
    row: SalesOrder,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> bool:
    """判定单条销售订单是否落在店铺与仓库双维范围之内。"""
    if not store_contains(s_scope, row.store_id):
        return False
    return not (row.warehouse_id is not None and not warehouse_contains(w_scope, row.warehouse_id))


def _apply_sales_order_scopes(
    statement: Any,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> Any:
    scoped = apply_store_scope(statement, SalesOrder.store_id, s_scope)
    if isinstance(w_scope, AllWarehouses):
        return scoped
    if not w_scope:
        return scoped.where(SalesOrder.warehouse_id.is_(None))
    return scoped.where(
        or_(SalesOrder.warehouse_id.is_(None), SalesOrder.warehouse_id.in_(w_scope))
    )


def _parse_order_uuid(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="销售订单不存在") from exc


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    default_ordering: tuple[Any, ...],
    tie_breaker: Any,
) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return default_ordering
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in columns:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    col = columns[key]
    return (
        col.desc() if descending else col.asc(),
        tie_breaker.desc() if descending else tie_breaker.asc(),
    )


def _sales_order_line_dict(line: SalesOrderLine) -> dict[str, Any]:
    return {
        "id": str(line.id),
        "lineNo": line.line_no,
        "internalSku": line.internal_sku,
        "title": line.title,
        "qty": line.qty,
        "unitPrice": (
            None
            if line.unit_price_amount is None
            else {
                "amountMinor": to_amount_minor(line.unit_price_amount),
                "currency": line.currency,
            }
        ),
    }


def sales_order_dict(
    row: SalesOrder,
    lines: Sequence[SalesOrderLine],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """将 SalesOrder 序列化为 OpenAPI camelCase 字典并裁剪买家联系字段。"""
    record: dict[str, Any] = {
        "id": str(row.id),
        "storeId": str(row.store_id),
        "orderNo": row.order_no,
        "orderedAt": row.ordered_at.astimezone(UTC).isoformat(),
        "status": row.status,
        "fulfillment": row.fulfillment,
        "warehouseId": None if row.warehouse_id is None else str(row.warehouse_id),
        "trackingNo": row.tracking_no,
        "shippedAt": None if row.shipped_at is None else row.shipped_at.astimezone(UTC).isoformat(),
        "refund": {
            "amountMinor": to_amount_minor(row.refund_amount_minor),
            "currency": row.currency,
        },
        "customerId": None if row.customer_id is None else str(row.customer_id),
        "opportunityId": None if row.opportunity_id is None else str(row.opportunity_id),
        "shipmentId": None if row.shipment_id is None else str(row.shipment_id),
        "buyerName": row.buyer_name,
        "buyerEmail": row.buyer_email,
        "version": row.version,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "lines": [_sales_order_line_dict(line) for line in lines],
    }
    return permission_service.serialize(principal, record, _BUYER_FIELD_PERMISSIONS)


def _lines_by_order(
    session: Session, order_ids: Sequence[UUID]
) -> dict[UUID, list[SalesOrderLine]]:
    grouped: dict[UUID, list[SalesOrderLine]] = defaultdict(list)
    if not order_ids:
        return grouped
    rows = session.scalars(
        select(SalesOrderLine)
        .where(SalesOrderLine.order_id.in_(order_ids))
        .order_by(SalesOrderLine.order_id.asc(), SalesOrderLine.line_no.asc())
    )
    for line in rows:
        grouped[line.order_id].append(line)
    return grouped


def list_sales_orders(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """按店铺与仓库双维范围分页查询销售订单列表。"""
    permission_service.require(principal, "sales_order:read")
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesOrder")
    statement = _apply_sales_order_scopes(select(SalesOrder), s_scope, w_scope)
    if q is not None and q != "":
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                SalesOrder.order_no.like(pattern),
                SalesOrder.tracking_no.like(pattern),
                SalesOrder.status.like(pattern),
                SalesOrder.fulfillment.like(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _ORDER_SORT_COLUMNS,
        (SalesOrder.ordered_at.desc(), SalesOrder.id.asc()),
        SalesOrder.id,
    )
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    lines_map = _lines_by_order(session, [row.id for row in rows])
    items = [
        sales_order_dict(row, lines_map[row.id], principal, permission_service) for row in rows
    ]
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_sales_order(
    session: Session,
    principal: Principal,
    raw_order_id: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单条销售订单详情; 无权或范围外一律返回 404."""
    permission_service.require(principal, "sales_order:read")
    s_scope, w_scope = sales_scopes(principal, permission_service, "SalesOrder")
    order_id = _parse_order_uuid(raw_order_id)
    row = session.get(SalesOrder, order_id)
    if row is None or not order_in_scope(row, s_scope, w_scope):
        raise not_found(message="销售订单不存在")
    lines = list(
        session.scalars(
            select(SalesOrderLine)
            .where(SalesOrderLine.order_id == row.id)
            .order_by(SalesOrderLine.line_no.asc())
        )
    )
    return sales_order_dict(row, lines, principal, permission_service)


def list_sales_channels(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """Store 的多渠道只读投影 (08 §15.7): 拦截未实现维度后按店铺范围过滤并聚合订单数."""
    permission_service.require(principal, "sales_order:read")
    permission_service.warehouse_scope(principal, "Store")
    s_scope = permission_service.store_scope(principal, "Store")
    statement = apply_store_scope(select(Store), Store.id, s_scope)
    if q is not None and q != "":
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                Store.name.like(pattern),
                Store.platform.like(pattern),
                Store.marketplace.like(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _CHANNEL_SORT_COLUMNS,
        (Store.name.asc(), Store.id.asc()),
        Store.id,
    )
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    stores = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    store_ids = [store.id for store in stores]
    stats_map: dict[UUID, tuple[int, int, int]] = {store_id: (0, 0, 0) for store_id in store_ids}
    if store_ids:
        agg_rows = session.execute(
            select(
                SalesOrder.store_id,
                func.count(SalesOrder.id),
                func.sum(case((SalesOrder.status == "pending", 1), else_=0)),
                func.sum(case((SalesOrder.status == "shipped", 1), else_=0)),
            )
            .where(SalesOrder.store_id.in_(store_ids))
            .group_by(SalesOrder.store_id)
        ).all()
        for store_id, order_count, pending_count, shipped_count in agg_rows:
            stats_map[store_id] = (
                int(order_count),
                0 if pending_count is None else int(pending_count),
                0 if shipped_count is None else int(shipped_count),
            )
    items: list[dict[str, Any]] = []
    for store in stores:
        order_count, pending_count, shipped_count = stats_map[store.id]
        items.append(
            {
                "id": str(store.id),
                "storeId": str(store.id),
                "name": store.name,
                "platform": store.platform,
                "marketplace": store.marketplace,
                "currency": store.currency,
                "legalEntity": store.legal_entity,
                "version": store.version,
                "orderCount": order_count,
                "pendingCount": pending_count,
                "shippedCount": shipped_count,
            }
        )
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def list_sales_fulfillment(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """履约视角销售订单分页列表, 遵循双维数据范围与买家字段脱敏."""
    return list_sales_orders(
        session,
        principal,
        page=page,
        page_size=page_size,
        q=q,
        sort=sort,
        permission_service=permission_service,
    )


__all__ = [
    "get_sales_order",
    "list_sales_channels",
    "list_sales_fulfillment",
    "list_sales_orders",
    "order_in_scope",
    "sales_order_dict",
    "sales_scopes",
]
