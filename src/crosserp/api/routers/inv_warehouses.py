"""仓库档案 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.inv.warehouse import (
    WarehouseCreateRequest,
    WarehouseStatusRequest,
    WarehouseUpdateRequest,
    batch_status_warehouses,
    create_warehouse,
    list_warehouses,
    update_warehouse,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["库存与补货"])


@router.get("/inventory/warehouses")
@api_endpoint(
    entity="Warehouse",
    action="Warehouse.list",
    permission="warehouse:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_warehouses(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户数据范围内的仓库列表."""
    with Session(request.app.state.database_engine) as session:
        return list_warehouses(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/inventory/warehouses", status_code=201)
@api_endpoint(
    entity="Warehouse",
    action="Warehouse.create",
    permission="warehouse:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_inventory_warehouses(
    request: Request,
    body: WarehouseCreateRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建实体仓库 (禁止 kind=transit)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_warehouse(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.patch("/inventory/warehouses/{id}")
@api_endpoint(
    entity="Warehouse",
    action="Warehouse.update",
    permission="warehouse:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def patch_inventory_warehouses_by_id(
    request: Request,
    id: str = Path(...),
    body: WarehouseUpdateRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按乐观锁版本修改仓库信息."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return update_warehouse(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/inventory/warehouses/status")
@api_endpoint(
    entity="Warehouse",
    action="Warehouse.status",
    permission="warehouse:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_inventory_warehouses_status(
    request: Request,
    body: WarehouseStatusRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """在同一事务内批量启用或停用仓库."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return batch_status_warehouses(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = ["router"]
