"""补货计划 JSON API (对应 OpenAPI 6 个补货计划端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.inv.replenishment import (
    ReplenishmentPlanConvertInput,
    ReplenishmentPlanCreateInput,
    ReplenishmentPlanSetLineInput,
    convert_replenishment_plan_line,
    create_replenishment_plan,
    get_latest_replenishment_plan,
    get_replenishment_plan,
    list_replenishment_plans,
    set_replenishment_plan_line,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["库存与补货"])


@router.get("/inventory/replenishment/plans")
@api_endpoint(
    entity="ReplenishmentPlan",
    action="ReplenishmentPlan.list",
    permission="material_request:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_replenishment_plans(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的补货计划版本列表."""
    with Session(request.app.state.database_engine) as session:
        return list_replenishment_plans(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/inventory/replenishment/plans", status_code=202)
@api_endpoint(
    entity="ReplenishmentPlan",
    action="ReplenishmentPlan.create",
    permission="material_request:create",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_inventory_replenishment_plans(
    request: Request,
    body: ReplenishmentPlanCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """运行补货计算生成新计划版本 (low 风险, 返回 202 Job)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_replenishment_plan(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/inventory/replenishment/plans/latest")
@api_endpoint(
    entity="ReplenishmentPlan",
    action="ReplenishmentPlan.read_latest",
    permission="material_request:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_replenishment_plans_latest(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询当前仓库范围可见的最新就绪补货计划."""
    with Session(request.app.state.database_engine) as session:
        return get_latest_replenishment_plan(
            session,
            principal,
            permission_service=permission_service,
        )


@router.get("/inventory/replenishment/plans/{id}")
@api_endpoint(
    entity="ReplenishmentPlan",
    action="ReplenishmentPlan.get",
    permission="material_request:read",
    risk_tier="none",
    idempotency="none",
)
def get_inventory_replenishment_plans_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单个补货计划版本详情."""
    with Session(request.app.state.database_engine) as session:
        return get_replenishment_plan(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.patch("/inventory/replenishment/plans/{id}/lines/{lineId}")
@api_endpoint(
    entity="ReplenishmentPlan",
    action="ReplenishmentPlan.set_lines",
    permission="material_request:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def patch_inventory_replenishment_plans_by_id_lines_by_line_id(
    request: Request,
    id: str = Path(...),
    line_id: str = Path(..., alias="lineId"),
    body: ReplenishmentPlanSetLineInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """冻结或解冻补货计划行 (medium 风险, 支持 24h 撤销)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return set_replenishment_plan_line(
            session,
            principal,
            id,
            line_id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/inventory/replenishment/plans/{id}/lines/{lineId}/convert")
@api_endpoint(
    entity="ReplenishmentPlan",
    action="ReplenishmentPlan.lines_convert",
    permission="material_request:submit",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_inventory_replenishment_plans_by_id_lines_by_line_id_convert(
    request: Request,
    id: str = Path(...),
    line_id: str = Path(..., alias="lineId"),
    body: ReplenishmentPlanConvertInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """将补货计划行转为采购单草稿 (medium 风险, 支持 24h 撤销)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return convert_replenishment_plan_line(
            session,
            principal,
            id,
            line_id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = [
    "get_inventory_replenishment_plans",
    "get_inventory_replenishment_plans_by_id",
    "get_inventory_replenishment_plans_latest",
    "patch_inventory_replenishment_plans_by_id_lines_by_line_id",
    "post_inventory_replenishment_plans",
    "post_inventory_replenishment_plans_by_id_lines_by_line_id_convert",
    "router",
]
