"""采购退货 JSON API (对应 OpenAPI 3 个采购退货端点)."""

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
from crosserp.proc.returns import (
    PurchaseReturnConfirmInput,
    PurchaseReturnCreateInput,
    confirm_purchase_return,
    create_purchase_return,
    list_purchase_returns,
)

router = APIRouter(tags=["采购与供应商"])


@router.get("/procurement/returns")
@api_endpoint(
    entity="PurchaseReturn",
    action="PurchaseReturn.list",
    permission="purchase_order:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_returns(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的采购退货记录."""
    with Session(request.app.state.database_engine) as session:
        return list_purchase_returns(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/procurement/returns", status_code=201)
@api_endpoint(
    entity="PurchaseReturn",
    action="PurchaseReturn.create",
    permission="purchase_order:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_procurement_returns(
    request: Request,
    body: PurchaseReturnCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建采购退货草稿 (201, 中风险: 24h 可撤销删除草稿, 不扣库存)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_purchase_return(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/procurement/returns/{id}/confirm")
@api_endpoint(
    entity="PurchaseReturn",
    action="PurchaseReturn.confirm",
    permission="purchase_order:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_procurement_returns_by_id_confirm(
    request: Request,
    id: str = Path(...),
    body: PurchaseReturnConfirmInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """确认采购退货 (200, 高风险: 审批生效后按 07 A-5.1 扣减库存并累加 PO 退货数量)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return confirm_purchase_return(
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
    "get_procurement_returns",
    "post_procurement_returns",
    "post_procurement_returns_by_id_confirm",
    "router",
]
