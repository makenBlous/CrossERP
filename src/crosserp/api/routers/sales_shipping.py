"""销售订单单笔与批量出库 JSON API (对应 OpenAPI 2 个发货端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal
from crosserp.sales.shipping import (
    SalesOrderBatchShipInput,
    SalesOrderShipInput,
    ship_sales_order,
    ship_sales_orders,
)

router = APIRouter(tags=["订单与售后"])


@router.post("/sales/orders/ship")
@api_endpoint(
    entity="SalesOrder",
    action="SalesOrder.ship",
    permission="delivery_note:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_sales_orders_ship(
    request: Request,
    body: SalesOrderBatchShipInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """批量销售订单发货 (整批原子事务)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return ship_sales_orders(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/sales/orders/{id}/ship")
@api_endpoint(
    entity="SalesOrder",
    action="SalesOrder.ship",
    permission="delivery_note:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_sales_orders_by_id_ship(
    request: Request,
    id: str = Path(...),
    body: SalesOrderShipInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """单个销售订单发货 (扣减履约仓库存)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return ship_sales_order(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = [
    "post_sales_orders_by_id_ship",
    "post_sales_orders_ship",
    "router",
]
