"""采购合同 JSON API。"""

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
from crosserp.proc.contracts import (
    PurchaseContractCreateInput,
    PurchaseContractSubmitInput,
    create_purchase_contract,
    get_purchase_contract,
    list_purchase_contracts,
    submit_purchase_contract,
)

router = APIRouter(tags=["采购与供应商"])


@router.get("/procurement/contracts")
@api_endpoint(
    entity="PurchaseContract",
    action="PurchaseContract.list",
    permission="contract:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_contracts(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询采购合同列表."""
    with Session(request.app.state.database_engine) as session:
        return list_purchase_contracts(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/procurement/contracts", status_code=201)
@api_endpoint(
    entity="PurchaseContract",
    action="PurchaseContract.create",
    permission="contract:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_procurement_contracts(
    request: Request,
    body: PurchaseContractCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建采购合同草稿 (中风险, 支持 24h 撤销删除草稿)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_purchase_contract(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/procurement/contracts/{id}")
@api_endpoint(
    entity="PurchaseContract",
    action="PurchaseContract.get",
    permission="contract:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_contracts_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单个采购合同详情."""
    with Session(request.app.state.database_engine) as session:
        return get_purchase_contract(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.post("/procurement/contracts/{id}/submit")
@api_endpoint(
    entity="PurchaseContract",
    action="PurchaseContract.submit",
    permission="contract:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_procurement_contracts_by_id_submit(
    request: Request,
    id: str = Path(...),
    body: PurchaseContractSubmitInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提交采购合同审批 (高风险, 审批生效前保持草稿状态不变)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_purchase_contract(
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
