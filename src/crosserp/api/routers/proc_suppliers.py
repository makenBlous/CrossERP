"""采购与供应商 JSON API。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal
from crosserp.proc.suppliers import (
    SupplierCreateInput,
    SupplierStatusInput,
    SupplierUpdateInput,
    batch_status_suppliers,
    create_supplier,
    get_supplier,
    list_procurement_lookups,
    list_suppliers,
    update_supplier,
)

router = APIRouter(tags=["采购与供应商"])


@router.get("/procurement/lookups")
@api_endpoint(
    entity="ProcurementLookup",
    action="ProcurementLookup.list",
    permission="purchase_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_lookups(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """查询采购下拉数据 (供应商, 仓库, SKU)."""
    with Session(request.app.state.database_engine) as session:
        return list_procurement_lookups(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/procurement/suppliers")
@api_endpoint(
    entity="Supplier",
    action="Supplier.list",
    permission="supplier:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_suppliers(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询供应商列表 (包含调用人可见的待审创建 draft 投影)."""
    with Session(request.app.state.database_engine) as session:
        return list_suppliers(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/procurement/suppliers", status_code=201)
@api_endpoint(
    entity="Supplier",
    action="Supplier.create",
    permission="supplier:create",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_procurement_suppliers(
    request: Request,
    body: SupplierCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建供应商 (高风险, 审批生效前不对其他人可见)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_supplier(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/procurement/suppliers/status")
@api_endpoint(
    entity="Supplier",
    action="Supplier.status",
    permission="supplier:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_procurement_suppliers_status(
    request: Request,
    body: SupplierStatusInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """在同一事务内批量启用或停用供应商。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return batch_status_suppliers(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/procurement/suppliers/{id}")
@api_endpoint(
    entity="Supplier",
    action="Supplier.get",
    permission="supplier:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_suppliers_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单个供应商详情。"""
    with Session(request.app.state.database_engine) as session:
        return get_supplier(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.patch("/procurement/suppliers/{id}")
@api_endpoint(
    entity="Supplier",
    action="Supplier.update",
    permission="supplier:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def patch_procurement_suppliers_by_id(
    request: Request,
    id: str = Path(...),
    body: SupplierUpdateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按乐观锁版本修改供应商档案 (高风险, 审批通过后生效)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return update_supplier(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = ["router"]
