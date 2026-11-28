"""供应商对账单 JSON API (对应 OpenAPI 4 个供应商对账单端点)."""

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
from crosserp.proc.statements import (
    SupplierStatementCreateInput,
    SupplierStatementDisputeInput,
    SupplierStatementSubmitInput,
    create_supplier_statement,
    dispute_supplier_statement,
    list_supplier_statements,
    submit_supplier_statement,
)

router = APIRouter(tags=["采购与供应商"])


@router.get("/procurement/statements")
@api_endpoint(
    entity="SupplierStatement",
    action="SupplierStatement.list",
    permission="supplier:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_statements(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询供应商对账单列表."""
    with Session(request.app.state.database_engine) as session:
        return list_supplier_statements(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/procurement/statements", status_code=201)
@api_endpoint(
    entity="SupplierStatement",
    action="SupplierStatement.create",
    permission="supplier:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_procurement_statements(
    request: Request,
    body: SupplierStatementCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按北京时间自然月生成供应商对账单草稿 (201, 中风险: 24h 可撤销删除草稿)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_supplier_statement(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/procurement/statements/{id}/submit")
@api_endpoint(
    entity="SupplierStatement",
    action="SupplierStatement.submit",
    permission="supplier:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_procurement_statements_by_id_submit(
    request: Request,
    id: str = Path(...),
    body: SupplierStatementSubmitInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提交供应商对账单审批 (200, 高风险: 审批生效后由 draft 推进至 confirmed)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_supplier_statement(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/procurement/statements/{id}/dispute")
@api_endpoint(
    entity="SupplierStatement",
    action="SupplierStatement.dispute",
    permission="supplier:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_procurement_statements_by_id_dispute(
    request: Request,
    id: str = Path(...),
    body: SupplierStatementDisputeInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """对已确认的供应商对账单提出异议 (200, 高风险: 仅 confirmed -> disputed, P2 不生成应付)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return dispute_supplier_statement(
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
    "get_procurement_statements",
    "post_procurement_statements",
    "post_procurement_statements_by_id_dispute",
    "post_procurement_statements_by_id_submit",
    "router",
]
