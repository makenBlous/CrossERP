"""P3-02-twin-scenarios 数字孪生快照与推演副本 7 接口 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal
from crosserp.twin.scenarios import (
    TwinActionInput,
    TwinPromoteInput,
    TwinScenarioCreateInput,
    TwinSimulateInput,
    TwinSnapshotCreateInput,
    archive_scenario,
    create_scenario,
    create_snapshot,
    get_scenario,
    promote_scenario,
    read_scenario_diff,
    simulate_scenario,
)

router = APIRouter(tags=["数字孪生与推演"])


@router.post("/twin/snapshots")
@api_endpoint(
    entity="TwinSnapshot",
    action="TwinSnapshot.create",
    permission="report:create",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_twin_snapshots(
    request: Request,
    body: TwinSnapshotCreateInput = Body(default_factory=TwinSnapshotCreateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """手动生成数字孪生历史快照."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_snapshot(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/twin/scenarios")
@api_endpoint(
    entity="TwinScenario",
    action="TwinScenario.create",
    permission="report:create",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_twin_scenarios(
    request: Request,
    body: TwinScenarioCreateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """从快照或当前状态派生隔离推演副本."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_scenario(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/twin/scenarios/{id}")
@api_endpoint(
    entity="TwinScenario",
    action="TwinScenario.get",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_twin_scenario(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询推演详情与假设."""
    with Session(request.app.state.database_engine) as session:
        return get_scenario(
            session,
            principal,
            permission_service,
            id,
        )


@router.post("/twin/scenarios/{id}/simulate")
@api_endpoint(
    entity="TwinScenario",
    action="TwinScenario.simulate",
    permission="report:create",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_twin_scenario_simulate(
    request: Request,
    id: str = Path(...),
    body: TwinSimulateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """在推演副本上模拟实体动作, 严禁写入正式业务表."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return simulate_scenario(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/twin/scenarios/{id}/diff")
@api_endpoint(
    entity="TwinScenario",
    action="TwinScenario.read_diff",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_twin_scenario_diff(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询推演结果与基线对比(库存天数、现金、毛利)."""
    with Session(request.app.state.database_engine) as session:
        return read_scenario_diff(
            session,
            principal,
            permission_service,
            id,
        )


@router.post("/twin/scenarios/{id}/promote")
@api_endpoint(
    entity="TwinScenario",
    action="TwinScenario.promote",
    permission="report:submit",
    risk_tier="high",
    idempotency="dispatcher",
)
def post_twin_scenario_promote(
    request: Request,
    id: str = Path(...),
    body: TwinPromoteInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """把选定的模拟动作转为真实草稿, 逐条重验权限并走审批."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return promote_scenario(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/twin/scenarios/{id}/archive")
@api_endpoint(
    entity="TwinScenario",
    action="TwinScenario.archive",
    permission="report:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_twin_scenario_archive(
    request: Request,
    id: str = Path(...),
    body: TwinActionInput = Body(default_factory=TwinActionInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """归档推演副本为只读保留."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return archive_scenario(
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
