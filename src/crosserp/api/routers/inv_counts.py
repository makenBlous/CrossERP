"""仓库盘点 JSON API (对应 OpenAPI 6 个盘点端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.inv.counts import (
    StockCountActionRequest,
    StockCountCreateRequest,
    StockCountSetLinesRequest,
    create_stock_count,
    get_stock_count,
    list_stock_counts,
    post_stock_count,
    set_stock_count_lines,
    submit_stock_count,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["库存与补货"])


@router.get("/inventory/counts")
@api_endpoint(
    entity="StockCount",
    action="StockCount.list",
    permission="stock_reconciliation:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_counts(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的盘点单列表."""
    with Session(request.app.state.database_engine) as session:
        return list_stock_counts(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/inventory/counts", status_code=201)
@api_endpoint(
    entity="StockCount",
    action="StockCount.create",
    permission="stock_reconciliation:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_inventory_counts(
    request: Request,
    body: StockCountCreateRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """创建盘点单并快照该仓库结存不为 0 的账面行."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_stock_count(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/inventory/counts/{id}")
@api_endpoint(
    entity="StockCount",
    action="StockCount.get",
    permission="stock_reconciliation:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_counts_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单条盘点单详情."""
    with Session(request.app.state.database_engine) as session:
        return get_stock_count(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.patch("/inventory/counts/{id}/lines")
@api_endpoint(
    entity="StockCount",
    action="StockCount.set_lines",
    permission="stock_reconciliation:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def patch_inventory_counts_by_id_lines(
    request: Request,
    id: str = Path(...),
    body: StockCountSetLinesRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """录入实盘数量."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return set_stock_count_lines(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=request.headers.get("Idempotency-Key"),
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/inventory/counts/{id}/submit")
@api_endpoint(
    entity="StockCount",
    action="StockCount.submit",
    permission="stock_reconciliation:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_inventory_counts_by_id_submit(
    request: Request,
    id: str = Path(...),
    body: StockCountActionRequest = Body(default_factory=StockCountActionRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """盘点结果提交审批."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_stock_count(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/inventory/counts/{id}/post")
@api_endpoint(
    entity="StockCount",
    action="StockCount.post",
    permission="stock_reconciliation:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_inventory_counts_by_id_post(
    request: Request,
    id: str = Path(...),
    body: StockCountActionRequest = Body(default_factory=StockCountActionRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """盘点批准后过账 (仅真人可执行)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return post_stock_count(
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
    "get_inventory_counts",
    "get_inventory_counts_by_id",
    "patch_inventory_counts_by_id_lines",
    "post_inventory_counts",
    "post_inventory_counts_by_id_post",
    "post_inventory_counts_by_id_submit",
    "router",
]
