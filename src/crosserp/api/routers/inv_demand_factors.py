"""需求因子 JSON API (对应 OpenAPI 3 个需求因子端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.inv.demand_factors import (
    DemandFactorApproveInput,
    DemandFactorCreateInput,
    approve_demand_factor,
    create_demand_factor,
    list_demand_factors,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["库存与补货"])


@router.get("/inventory/replenishment/demand-factors")
@api_endpoint(
    entity="DemandFactor",
    action="DemandFactor.list",
    permission="material_request:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_replenishment_demand_factors(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户数据范围内的需求因子列表."""
    with Session(request.app.state.database_engine) as session:
        return list_demand_factors(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/inventory/replenishment/demand-factors", status_code=201)
@api_endpoint(
    entity="DemandFactor",
    action="DemandFactor.create",
    permission="material_request:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_inventory_replenishment_demand_factors(
    request: Request,
    body: DemandFactorCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提议需求因子 (medium 风险, 支持 24h 撤销删除草稿)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_demand_factor(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/inventory/replenishment/demand-factors/{id}/approve")
@api_endpoint(
    entity="DemandFactor",
    action="DemandFactor.approve",
    permission="material_request:approve",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_inventory_replenishment_demand_factors_by_id_approve(
    request: Request,
    id: str = Path(...),
    body: DemandFactorApproveInput = Body(default_factory=DemandFactorApproveInput),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """批准需求因子 (critical 风险, 仅真人可执行且禁止提议人自批)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return approve_demand_factor(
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
    "get_inventory_replenishment_demand_factors",
    "post_inventory_replenishment_demand_factors",
    "post_inventory_replenishment_demand_factors_by_id_approve",
    "router",
]
