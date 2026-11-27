"""销售订单、多渠道投影与履约查询只读 JSON API。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Path。
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal
from crosserp.sales.orders import (
    get_sales_order,
    list_sales_channels,
    list_sales_fulfillment,
    list_sales_orders,
)

router = APIRouter(tags=["订单与售后"])


@router.get("/sales/orders")
@api_endpoint(
    entity="SalesOrder",
    action="SalesOrder.list",
    permission="sales_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_sales_orders(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询销售订单列表 (店铺与仓库双维过滤)."""
    with Session(request.app.state.database_engine) as session:
        return list_sales_orders(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/sales/orders/{id}")
@api_endpoint(
    entity="SalesOrder",
    action="SalesOrder.get",
    permission="sales_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_sales_order_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询销售订单详情 (含订单行、双维过滤及买家联系字段脱敏)."""
    with Session(request.app.state.database_engine) as session:
        return get_sales_order(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.get("/sales/channels")
@api_endpoint(
    entity="SalesChannel",
    action="SalesChannel.list",
    permission="sales_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_sales_channels(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """查询销售渠道 (基于 Store 的只读汇总投影)."""
    with Session(request.app.state.database_engine) as session:
        return list_sales_channels(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/sales/fulfillment")
@api_endpoint(
    entity="SalesOrder",
    action="SalesOrder.list",
    permission="sales_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_sales_fulfillment(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """履约视角销售订单分页列表。"""
    with Session(request.app.state.database_engine) as session:
        return list_sales_fulfillment(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


__all__ = [
    "get_sales_channels",
    "get_sales_fulfillment",
    "get_sales_order_by_id",
    "get_sales_orders",
    "router",
]
