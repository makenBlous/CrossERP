"""物流运费核对 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.logi.freight import (
    FreightCheckSubmitInput,
    list_freight_checks,
    submit_freight_check,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["物流与头程"])


@router.get("/logistics/fee-checks")
@api_endpoint(
    entity="FreightCheck",
    action="FreightCheck.list",
    permission="shipment:read",
    risk_tier="none",
    idempotency="none",
)
def get_logistics_fee_checks(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """按关联头程运单的双仓范围分页查询运费核对单。"""
    with Session(request.app.state.database_engine) as session:
        return list_freight_checks(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/logistics/fee-checks/{id}/submit")
@api_endpoint(
    entity="FreightCheck",
    action="FreightCheck.submit",
    permission="shipment:write",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_logistics_fee_checks_by_id_submit(
    request: Request,
    id: str = Path(...),
    body: FreightCheckSubmitInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """核对差异提交审批 (high 风险, 审批生效前状态与版本不变)。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_freight_check(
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
    "get_logistics_fee_checks",
    "post_logistics_fee_checks_by_id_submit",
    "router",
]
