"""工作台只读 JSON API 路由 (对应 OpenAPI 5 个工作台端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query.
# ruff: noqa: B008

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.dash.views import (
    list_dashboard_calendar,
    list_dashboard_periods,
    list_dashboard_todos,
    read_dashboard_home,
    read_dashboard_summary,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["工作台与报表"])


@router.get("/dashboard/home")
@api_endpoint(
    entity="DashboardView",
    action="DashboardView.read_home",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_dashboard_home(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """工作台首页聚合指标 (按店铺+仓库范围过滤后计数)."""
    with Session(request.app.state.database_engine) as session:
        return read_dashboard_home(
            session,
            principal,
            permission_service=permission_service,
        )


@router.get("/dashboard/summary")
@api_endpoint(
    entity="DashboardView",
    action="DashboardView.read_summary",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_dashboard_summary(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    period: str | None = Query(None),
) -> dict[str, Any]:
    """指定北京自然月经营指标汇总 (先范围过滤再聚合计数)."""
    with Session(request.app.state.database_engine) as session:
        return read_dashboard_summary(
            session,
            principal,
            period=period,
            permission_service=permission_service,
        )


@router.get("/dashboard/periods")
@api_endpoint(
    entity="DashboardView",
    action="DashboardView.read_periods",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_dashboard_periods(
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """工作台可选期间 (仅返回当前北京自然月 open)."""
    return list_dashboard_periods(
        principal,
        now_utc=datetime.now(UTC),
        permission_service=permission_service,
    )


@router.get("/dashboard/todos")
@api_endpoint(
    entity="DashboardView",
    action="DashboardView.read_todos",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_dashboard_todos(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前调用人范围内的待办汇总."""
    with Session(request.app.state.database_engine) as session:
        return list_dashboard_todos(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.get("/dashboard/calendar")
@api_endpoint(
    entity="DashboardView",
    action="DashboardView.read_calendar",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_dashboard_calendar(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询经营日历."""
    with Session(request.app.state.database_engine) as session:
        return list_dashboard_calendar(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            now_utc=datetime.now(UTC),
            permission_service=permission_service,
        )


__all__ = [
    "get_dashboard_calendar",
    "get_dashboard_home",
    "get_dashboard_periods",
    "get_dashboard_summary",
    "get_dashboard_todos",
    "router",
]
