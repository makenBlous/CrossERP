"""库存结存、在手现货、流水台账与批次只读查询服务."""

from __future__ import annotations

from datetime import UTC
from typing import Any
from uuid import UUID

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import Batch, StockBalance, StockMovement, Warehouse
from crosserp.iam.scope import AllWarehouses, apply_warehouse_scope
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_BALANCE_COST_FIELDS = {
    "balanceValue": "sku.cost:read",
    "movingAverageUnitCost": "sku.cost:read",
}

_MOVEMENT_COST_FIELDS = {
    "valueDelta": "sku.cost:read",
    "balanceValue": "sku.cost:read",
    "movingAverageUnitCost": "sku.cost:read",
}

_BALANCE_SORT_COLUMNS: dict[str, Any] = {
    "warehouseId": StockBalance.warehouse_id,
    "warehouseKind": Warehouse.kind,
    "internalSku": StockBalance.internal_sku,
    "batchId": StockBalance.batch_key,
    "balanceQty": StockBalance.on_hand,
    "updatedAt": StockBalance.updated_at,
}

_MOVEMENT_SORT_COLUMNS: dict[str, Any] = {
    "id": StockMovement.id,
    "postedAt": StockMovement.posted_at,
    "warehouseId": StockMovement.warehouse_id,
    "internalSku": StockMovement.internal_sku,
    "qtyDelta": StockMovement.qty_delta,
    "balanceQty": StockMovement.balance_qty,
}

_BATCH_SORT_COLUMNS: dict[str, Any] = {
    "id": Batch.id,
    "batchNo": Batch.batch_no,
    "internalSku": Batch.internal_sku,
    "expiresAt": Batch.expires_at,
    "createdAt": Batch.created_at,
    "updatedAt": Batch.updated_at,
}


def _money_payload(amount_minor: int, currency: str) -> dict[str, Any]:
    return {"amountMinor": amount_minor, "currency": currency}


def _apply_sort(
    sort: str | None,
    columns: dict[str, Any],
    *,
    default_ordering: tuple[Any, ...],
    tie_breaker: Any,
) -> tuple[Any, ...]:
    if sort is None:
        return default_ordering
    descending = sort.startswith("-")
    sort_key = sort[1:] if descending else sort
    if sort_key not in columns:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = columns[sort_key]
    return (
        column.desc() if descending else column.asc(),
        tie_breaker.desc() if descending else tie_breaker.asc(),
    )


def list_on_hand(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """按仓库 x SKU 聚合可售现货, 排除系统在途仓与不可售结存."""
    permission_service.require(principal, "stock_ledger:read")
    scope = permission_service.warehouse_scope(principal, "InventoryPosition")

    on_hand_expr = func.sum(StockBalance.on_hand).label("on_hand")
    reserved_expr = func.sum(StockBalance.reserved).label("reserved")
    available_expr = (func.sum(StockBalance.on_hand) - func.sum(StockBalance.reserved)).label(
        "available"
    )

    statement = (
        select(
            StockBalance.warehouse_id,
            StockBalance.internal_sku,
            on_hand_expr,
            reserved_expr,
            available_expr,
        )
        .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
        .where(Warehouse.kind != "transit", StockBalance.is_sellable.is_(True))
    )
    statement = apply_warehouse_scope(statement, Warehouse.id, scope)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(StockBalance.internal_sku.ilike(pattern), Warehouse.name.ilike(pattern))
        )
    statement = statement.group_by(StockBalance.warehouse_id, StockBalance.internal_sku)

    sort_map: dict[str, Any] = {
        "warehouseId": StockBalance.warehouse_id,
        "internalSku": StockBalance.internal_sku,
        "onHand": on_hand_expr,
        "reserved": reserved_expr,
        "available": available_expr,
    }
    ordering = _apply_sort(
        sort,
        sort_map,
        default_ordering=(StockBalance.internal_sku.asc(), StockBalance.warehouse_id.asc()),
        tie_breaker=StockBalance.warehouse_id,
    )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = session.execute(
        statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
    ).all()

    items = [
        {
            "warehouseId": str(row.warehouse_id),
            "internalSku": row.internal_sku,
            "onHand": int(row.on_hand),
            "reserved": int(row.reserved),
            "available": int(row.available),
        }
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def list_balances(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询仓库 x SKU x 批次结存明细, 含在途仓与不可售行; 成本字段受 sku.cost:read 控制."""
    permission_service.require(principal, "stock_ledger:read")
    scope = permission_service.warehouse_scope(principal, "InventoryPosition")

    statement = select(StockBalance, Warehouse.kind).join(
        Warehouse, Warehouse.id == StockBalance.warehouse_id
    )
    statement = apply_warehouse_scope(statement, Warehouse.id, scope)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                StockBalance.internal_sku.ilike(pattern),
                Warehouse.name.ilike(pattern),
                StockBalance.batch_key.ilike(pattern),
            )
        )
    ordering = _apply_sort(
        sort,
        _BALANCE_SORT_COLUMNS,
        default_ordering=(
            StockBalance.internal_sku.asc(),
            StockBalance.warehouse_id.asc(),
            StockBalance.batch_key.asc(),
        ),
        tie_breaker=StockBalance.id,
    )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = session.execute(
        statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
    ).all()

    items: list[dict[str, Any]] = []
    for balance, warehouse_kind in rows:
        record: dict[str, Any] = {
            "warehouseId": str(balance.warehouse_id),
            "warehouseKind": warehouse_kind,
            "internalSku": balance.internal_sku,
            "batchId": str(balance.batch_id) if balance.batch_id is not None else "unbatched",
            "balanceQty": balance.on_hand,
            "balanceValue": _money_payload(
                to_amount_minor(balance.balance_amount_minor), balance.currency
            ),
            "movingAverageUnitCost": balance.moving_avg_unit_cost,
        }
        items.append(permission_service.serialize(principal, record, _BALANCE_COST_FIELDS))

    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def list_stock_movements(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询只追加库存流水/台账, postedAt 输出 UTC ISO-8601, 成本字段受 sku.cost:read 控制."""
    permission_service.require(principal, "stock_ledger:read")
    scope = permission_service.warehouse_scope(principal, "StockMovement")

    statement = apply_warehouse_scope(select(StockMovement), StockMovement.warehouse_id, scope)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                StockMovement.internal_sku.ilike(pattern),
                StockMovement.source_type.ilike(pattern),
            )
        )
    ordering = _apply_sort(
        sort,
        _MOVEMENT_SORT_COLUMNS,
        default_ordering=(StockMovement.posted_at.desc(), StockMovement.id.desc()),
        tie_breaker=StockMovement.id,
    )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )

    items: list[dict[str, Any]] = []
    for row in rows:
        record: dict[str, Any] = {
            "id": str(row.id),
            "postedAt": row.posted_at.astimezone(UTC).isoformat(),
            "warehouseId": str(row.warehouse_id),
            "internalSku": row.internal_sku,
            "batchId": str(row.batch_id) if row.batch_id is not None else None,
            "qtyDelta": row.qty_delta,
            "valueDelta": _money_payload(to_amount_minor(row.value_delta_minor), row.currency),
            "balanceQty": row.balance_qty,
            "balanceValue": _money_payload(to_amount_minor(row.balance_value_minor), row.currency),
            "movingAverageUnitCost": row.moving_avg_unit_cost,
            "refType": row.source_type,
            "refId": str(row.source_id),
        }
        items.append(permission_service.serialize(principal, record, _MOVEMENT_COST_FIELDS))

    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def _batch_dict(row: Batch) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "batchNo": row.batch_no,
        "internalSku": row.internal_sku,
        "expiresAt": row.expires_at.isoformat() if row.expires_at is not None else None,
        "version": row.version,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def list_batches(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询批次与效期; 按仓库范围过滤在授权仓库结存或流水出现过的批次."""
    permission_service.require(principal, "batch:read")
    scope = permission_service.warehouse_scope(principal, "Batch")

    statement = select(Batch)
    if isinstance(scope, AllWarehouses):
        pass
    elif len(scope) == 0:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        authorized_ids: frozenset[UUID] = scope
        has_balance = exists().where(
            StockBalance.batch_id == Batch.id,
            StockBalance.warehouse_id.in_(authorized_ids),
        )
        has_movement = exists().where(
            StockMovement.batch_id == Batch.id,
            StockMovement.warehouse_id.in_(authorized_ids),
        )
        statement = statement.where(or_(has_balance, has_movement))

    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(Batch.batch_no.ilike(pattern), Batch.internal_sku.ilike(pattern))
        )

    ordering = _apply_sort(
        sort,
        _BATCH_SORT_COLUMNS,
        default_ordering=(Batch.created_at.desc(), Batch.id.asc()),
        tie_breaker=Batch.id,
    )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [_batch_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


__all__ = [
    "list_balances",
    "list_batches",
    "list_on_hand",
    "list_stock_movements",
]
