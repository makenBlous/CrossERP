"""采购单 JSON API (对应 OpenAPI 5 个采购单端点)."""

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
from crosserp.proc.orders import (
    PurchaseOrderActionInput,
    PurchaseOrderCreateInput,
    cancel_purchase_order,
    create_purchase_order,
    get_purchase_order,
    list_purchase_orders,
    submit_purchase_order,
)

router = APIRouter(tags=["采购与供应商"])


@router.get("/procurement/orders")
@api_endpoint(
    entity="PurchaseOrder",
    action="PurchaseOrder.list",
    permission="purchase_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_orders(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的采购单列表."""
    with Session(request.app.state.database_engine) as session:
        return list_purchase_orders(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/procurement/orders", status_code=201)
@api_endpoint(
    entity="PurchaseOrder",
    action="PurchaseOrder.create",
    permission="purchase_order:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_procurement_orders(
    request: Request,
    body: PurchaseOrderCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建采购单草稿 (中风险, 支持 24h 撤销删除草稿)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_purchase_order(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/procurement/orders/{id}")
@api_endpoint(
    entity="PurchaseOrder",
    action="PurchaseOrder.get",
    permission="purchase_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_orders_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单个采购单详情."""
    with Session(request.app.state.database_engine) as session:
        return get_purchase_order(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.post("/procurement/orders/{id}/submit")
@api_endpoint(
    entity="PurchaseOrder",
    action="PurchaseOrder.submit",
    permission="purchase_order:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_procurement_orders_by_id_submit(
    request: Request,
    id: str = Path(...),
    body: PurchaseOrderActionInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """采购单提交审批 (高风险, 审批生效前保持草稿状态不变)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_purchase_order(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/procurement/orders/{id}/cancel")
@api_endpoint(
    entity="PurchaseOrder",
    action="PurchaseOrder.cancel",
    permission="purchase_order:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_procurement_orders_by_id_cancel(
    request: Request,
    id: str = Path(...),
    body: PurchaseOrderActionInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """作废采购单 (危风险, 仅真人可执行)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return cancel_purchase_order(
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
    "get_procurement_orders",
    "get_procurement_orders_by_id",
    "post_procurement_orders",
    "post_procurement_orders_by_id_cancel",
    "post_procurement_orders_by_id_submit",
    "router",
]
