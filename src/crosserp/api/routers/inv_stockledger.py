"""库存结存、在手现货、流水台账与批次只读 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.inv.stockledger import (
    list_balances,
    list_batches,
    list_on_hand,
    list_stock_movements,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["库存与补货"])


@router.get("/inventory/on-hand")
@api_endpoint(
    entity="InventoryPosition",
    action="InventoryPosition.list",
    permission="stock_ledger:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_on_hand(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """可售现货(仓库 x SKU, 不含在途、不按批次)."""
    with Session(request.app.state.database_engine) as session:
        return list_on_hand(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/inventory/balances")
@api_endpoint(
    entity="InventoryPosition",
    action="InventoryPosition.list",
    permission="stock_ledger:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_balances(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """仓库 x SKU x 批次结存, 含在途仓与不可售."""
    with Session(request.app.state.database_engine) as session:
        return list_balances(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/inventory/movements")
@api_endpoint(
    entity="StockMovement",
    action="StockMovement.list",
    permission="stock_ledger:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_movements(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """库存流水(只追加)."""
    with Session(request.app.state.database_engine) as session:
        return list_stock_movements(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/inventory/stock-ledger")
@api_endpoint(
    entity="StockMovement",
    action="StockMovement.list",
    permission="stock_ledger:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_stock_ledger(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """库存台账: 数量、移动加权单价、结存金额(成本字段受字段权限)."""
    with Session(request.app.state.database_engine) as session:
        return list_stock_movements(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/inventory/batches")
@api_endpoint(
    entity="Batch",
    action="Batch.list",
    permission="batch:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_batches(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """批次与效期列表."""
    with Session(request.app.state.database_engine) as session:
        return list_batches(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


__all__ = [
    "get_inventory_balances",
    "get_inventory_batches",
    "get_inventory_movements",
    "get_inventory_on_hand",
    "get_inventory_stock_ledger",
    "router",
]
