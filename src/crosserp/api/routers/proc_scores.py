"""供应商评分 JSON API (对应 OpenAPI 2 个评分端点)."""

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
from crosserp.proc.scores import (
    SupplierScoreRecalculateInput,
    list_supplier_scores,
    recalculate_supplier_scores,
)

router = APIRouter(tags=["采购与供应商"])


@router.get("/procurement/supplier-scores")
@api_endpoint(
    entity="SupplierScore",
    action="SupplierScore.list",
    permission="supplier_scorecard:read",
    risk_tier="none",
    idempotency="none",
)
def get_procurement_supplier_scores(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询已生效供应商 90 日评分记录."""
    with Session(request.app.state.database_engine) as session:
        return list_supplier_scores(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/procurement/supplier-scores/recalculate", status_code=200)
@api_endpoint(
    entity="SupplierScore",
    action="SupplierScore.recalculate",
    permission="supplier_scorecard:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_procurement_supplier_scores_recalculate(
    request: Request,
    body: SupplierScoreRecalculateInput | None = Body(default=None),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按 90 UTC 日窗口重算全部已生效供应商评分 (200, low 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return recalculate_supplier_scores(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = [
    "get_procurement_supplier_scores",
    "post_procurement_supplier_scores_recalculate",
    "router",
]
