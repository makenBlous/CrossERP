"""销售退货列表、登记退货(medium)与退货处置(high) JSON API (对应 OpenAPI 3 个退货端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal
from crosserp.sales.returns import (
    SalesReturnCreateInput,
    SalesReturnDisposeInput,
    create_sales_return,
    dispose_sales_return,
    list_sales_returns,
)

router = APIRouter(tags=["订单与售后"])


@router.get("/sales/returns")
@api_endpoint(
    entity="SalesReturn",
    action="SalesReturn.list",
    permission="sales_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_sales_returns(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """按店铺与仓库双维范围分页查询销售退货单列表."""
    with Session(request.app.state.database_engine) as session:
        return list_sales_returns(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/sales/orders/{id}/returns", status_code=201)
@api_endpoint(
    entity="SalesOrder",
    action="SalesOrder.returns",
    permission="sales_order:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_sales_orders_by_id_returns(
    request: Request,
    id: str = Path(...),
    body: SalesReturnCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """为已发货订单登记退货单 (不入库, 24h 内可通过撤销取消)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_sales_return(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/sales/returns/{id}/dispose")
@api_endpoint(
    entity="SalesReturn",
    action="SalesReturn.dispose",
    permission="delivery_note:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_sales_returns_by_id_dispose(
    request: Request,
    id: str = Path(...),
    body: SalesReturnDisposeInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """销售退货处置 (high 风险: restock 按原出库流水成本入库, scrap/vendor 不入库)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return dispose_sales_return(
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
    "get_sales_returns",
    "post_sales_orders_by_id_returns",
    "post_sales_returns_by_id_dispose",
    "router",
]
