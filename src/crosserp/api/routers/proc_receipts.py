"""采购收货 JSON API (对应 OpenAPI 2 个端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal
from crosserp.proc.receipts import (
    PurchaseReceiptCreateInput,
    create_purchase_receipt,
    list_purchase_receipts,
)

router = APIRouter(tags=["采购与供应商"])


@router.get("/procurement/receipts")
@api_endpoint(
    entity="PurchaseReceipt",
    action="PurchaseReceipt.list",
    permission="purchase_receipt:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_receipts(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的采购收货记录."""
    with Session(request.app.state.database_engine) as session:
        return list_purchase_receipts(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/procurement/receipts", status_code=200)
@api_endpoint(
    entity="PurchaseReceipt",
    action="PurchaseReceipt.create",
    permission="purchase_receipt:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_procurement_receipts(
    request: Request,
    body: PurchaseReceiptCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """采购收货入库 (200, 高风险: 审批生效后入库并更新采购单收货进度)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_purchase_receipt(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = [
    "get_procurement_receipts",
    "post_procurement_receipts",
    "router",
]
