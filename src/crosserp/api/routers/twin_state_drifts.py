"""数字孪生状态视图、同步保真与偏差纠偏 JSON API (P3-02-twin-state-drifts, 8 接口)."""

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
from crosserp.twin.state_drifts import (
    TwinDriftAcceptRequest,
    TwinDriftEscalateRequest,
    TwinDriftResolveRequest,
    accept_twin_drift,
    escalate_twin_drift,
    get_twin_entity_state,
    list_twin_drifts,
    list_twin_snapshots,
    read_twin_overview,
    read_twin_sync_status,
    resolve_twin_drift,
)

router = APIRouter(tags=["数字孪生与推演"])


@router.get("/twin/overview")
@api_endpoint(
    entity="TwinState",
    action="TwinState.list",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_twin_overview(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """企业孪生总览: 店铺、SKU、库存、在途、资金、人员的当前状态与新鲜度."""
    with Session(request.app.state.database_engine) as session:
        return read_twin_overview(
            session,
            principal,
            permission_service=permission_service,
        )


@router.get("/twin/state/{type}/{id}")
@api_endpoint(
    entity="TwinState",
    action="TwinState.get",
    permission="authenticated",
    risk_tier="none",
    idempotency="none",
)
def get_twin_state_by_type_and_id(
    request: Request,
    type: str = Path(...),
    id: str = Path(...),
    q_as_of: str = Query("", alias="asOf"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """单个实体孪生状态 (支持 asOf 时点回看; 严格回查目标实体读权限与数据范围)."""
    with Session(request.app.state.database_engine) as session:
        return get_twin_entity_state(
            session,
            principal,
            entity_type=type,
            entity_id=id,
            as_of=q_as_of,
            permission_service=permission_service,
        )


@router.get("/twin/sync-status")
@api_endpoint(
    entity="TwinState",
    action="TwinState.list",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_twin_sync_status(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """各数据源同步频率、最后同步时间、延迟与保真度."""
    with Session(request.app.state.database_engine) as session:
        return read_twin_sync_status(
            session,
            principal,
            permission_service=permission_service,
        )


@router.get("/twin/drifts")
@api_endpoint(
    entity="TwinDrift",
    action="TwinDrift.list",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_twin_drifts(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str = Query(""),
    sort: str = Query(""),
) -> dict[str, Any]:
    """分页查询孪生偏差列表 (按店铺与仓库数据范围过滤)."""
    with Session(request.app.state.database_engine) as session:
        return list_twin_drifts(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/twin/drifts/{id}/resolve")
@api_endpoint(
    entity="TwinDrift",
    action="TwinDrift.resolve",
    permission="stock_reconciliation:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_twin_drift_resolve(
    request: Request,
    id: str = Path(...),
    body: TwinDriftResolveRequest = Body(default_factory=TwinDriftResolveRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """纠偏孪生偏差: 统一流转至 resolving; 钱账仅生成盘点或凭证草稿待审批."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return resolve_twin_drift(
            session,
            principal,
            drift_id=id,
            payload=body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/twin/drifts/{id}/accept")
@api_endpoint(
    entity="TwinDrift",
    action="TwinDrift.accept",
    permission="stock_reconciliation:approve",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_twin_drift_accept(
    request: Request,
    id: str = Path(...),
    body: TwinDriftAcceptRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """确认接受偏差: 写原因; AI 禁止直接确认钱账偏差."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return accept_twin_drift(
            session,
            principal,
            drift_id=id,
            payload=body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/twin/drifts/{id}/escalate")
@api_endpoint(
    entity="TwinDrift",
    action="TwinDrift.escalate",
    permission="stock_reconciliation:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_twin_drift_escalate(
    request: Request,
    id: str = Path(...),
    body: TwinDriftEscalateRequest = Body(default_factory=TwinDriftEscalateRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """转交升级孪生偏差: 写站内通知给负责人或数据源上传人并置 escalated."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return escalate_twin_drift(
            session,
            principal,
            drift_id=id,
            payload=body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/twin/snapshots")
@api_endpoint(
    entity="TwinSnapshot",
    action="TwinSnapshot.list",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_twin_snapshots(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str = Query(""),
    sort: str = Query(""),
) -> dict[str, Any]:
    """分页查询历史孪生快照."""
    with Session(request.app.state.database_engine) as session:
        return list_twin_snapshots(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


__all__ = ["router"]
