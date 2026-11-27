"""订单异常列表、打标签与处置关闭 JSON API(对应 OpenAPI 3 个异常订单端点)."""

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
from crosserp.sales.exceptions import (
    OrderExceptionResolveInput,
    OrderExceptionTagInput,
    list_order_exceptions,
    resolve_order_exception,
    tag_order_exception,
)

router = APIRouter(tags=["订单与售后"])


@router.get("/sales/exceptions")
@api_endpoint(
    entity="OrderException",
    action="OrderException.list",
    permission="sales_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_sales_exceptions(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """按店铺与仓库双维范围分页查询异常订单列表。"""
    with Session(request.app.state.database_engine) as session:
        return list_order_exceptions(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/sales/exceptions/{id}/tag")
@api_endpoint(
    entity="OrderException",
    action="OrderException.tag",
    permission="sales_order:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_sales_exceptions_by_id_tag(
    request: Request,
    id: str = Path(...),
    body: OrderExceptionTagInput = Body(default_factory=OrderExceptionTagInput),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """给异常订单打标签/归类(low 风险, 可撤销)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return tag_order_exception(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/sales/exceptions/{id}/resolve")
@api_endpoint(
    entity="OrderException",
    action="OrderException.resolve",
    permission="sales_order:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_sales_exceptions_by_id_resolve(
    request: Request,
    id: str = Path(...),
    body: OrderExceptionResolveInput = Body(default_factory=OrderExceptionResolveInput),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """关闭异常订单并记录处理结论(medium 风险, 写入每日摘要与可撤销记录)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return resolve_order_exception(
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
    "get_sales_exceptions",
    "post_sales_exceptions_by_id_resolve",
    "post_sales_exceptions_by_id_tag",
    "router",
]
