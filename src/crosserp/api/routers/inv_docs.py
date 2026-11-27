"""库存单据(入库、出库、调拨、红字冲销) JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.inv.docs import (
    InventoryDocCreateRequest,
    InventoryDocPostRequest,
    InventoryDocReverseRequest,
    create_inventory_doc,
    get_inventory_doc,
    list_inventory_docs,
    post_inventory_doc,
    reverse_inventory_doc,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["库存与补货"])


@router.get("/inventory/docs")
@api_endpoint(
    entity="InventoryDoc",
    action="InventoryDoc.list",
    permission="stock_entry:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_docs(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的库存单据列表."""
    with Session(request.app.state.database_engine) as session:
        return list_inventory_docs(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/inventory/docs", status_code=201)
@api_endpoint(
    entity="InventoryDoc",
    action="InventoryDoc.create",
    permission="stock_entry:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_inventory_docs(
    request: Request,
    body: InventoryDocCreateRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建入库/出库/调拨草稿."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_inventory_doc(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/inventory/docs/{id}")
@api_endpoint(
    entity="InventoryDoc",
    action="InventoryDoc.get",
    permission="stock_entry:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_docs_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单条库存单据详情."""
    with Session(request.app.state.database_engine) as session:
        return get_inventory_doc(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.post("/inventory/docs/{id}/post")
@api_endpoint(
    entity="InventoryDoc",
    action="InventoryDoc.post",
    permission="stock_entry:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_inventory_docs_by_id_post(
    request: Request,
    id: str = Path(...),
    body: InventoryDocPostRequest = Body(default_factory=InventoryDocPostRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """过账入库或出库单据 (调拨单禁止走本路径)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return post_inventory_doc(
            session,
            principal,
            id,
            body,
            route_kind="doc",
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/inventory/transfers/{id}/post")
@api_endpoint(
    entity="InventoryDoc",
    action="InventoryDoc.post",
    permission="stock_entry:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_inventory_transfers_by_id_post(
    request: Request,
    id: str = Path(...),
    body: InventoryDocPostRequest = Body(default_factory=InventoryDocPostRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """两段式调拨过账 (draft -> in_transit -> posted)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return post_inventory_doc(
            session,
            principal,
            id,
            body,
            route_kind="transfer",
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/inventory/docs/{id}/reverse")
@api_endpoint(
    entity="InventoryDoc",
    action="InventoryDoc.reverse",
    permission="stock_entry:cancel",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_inventory_docs_by_id_reverse(
    request: Request,
    id: str = Path(...),
    body: InventoryDocReverseRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """整单红字冲回已过账或在途库存单据."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return reverse_inventory_doc(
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
    "get_inventory_docs",
    "get_inventory_docs_by_id",
    "post_inventory_docs",
    "post_inventory_docs_by_id_post",
    "post_inventory_docs_by_id_reverse",
    "post_inventory_transfers_by_id_post",
    "router",
]
