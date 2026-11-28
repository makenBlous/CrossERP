"""自定义报表定义、运行与敏感导出 JSON API (对应 OpenAPI 5 个端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request, Response
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.dash.reports import (
    ReportCreateInput,
    ReportRunInput,
    create_report,
    export_report_run,
    get_report,
    list_reports,
    run_report,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["工作台与报表"])


@router.get("/reports")
@api_endpoint(
    entity="Report",
    action="Report.list",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_reports(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询自定义报表目录."""
    with Session(request.app.state.database_engine) as session:
        return list_reports(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/reports", status_code=201)
@api_endpoint(
    entity="Report",
    action="Report.create",
    permission="report:write",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_reports(
    request: Request,
    body: ReportCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建自定义报表定义 (201, medium 风险, 可 24h 撤销)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_report(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/reports/runs/{runId}/export")
@api_endpoint(
    entity="Report",
    action="Report.read_runs_export",
    permission="report:export",
    risk_tier="none",
    idempotency="none",
)
def get_reports_runs_by_run_id_export(
    request: Request,
    run_id: str = Path(..., alias="runId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> Response:
    """导出报表运行结果 CSV 流 (校验本人运行记录与 SHA-256, 记敏感导出审计与告警)."""
    with Session(request.app.state.database_engine) as session, session.begin():
        content, filename = export_report_run(
            session,
            principal,
            run_id,
            permission_service=permission_service,
            request_id=request.state.request_id,
        )
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/reports/{id}")
@api_endpoint(
    entity="Report",
    action="Report.get",
    permission="report:read",
    risk_tier="none",
    idempotency="none",
)
def get_reports_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单条自定义报表定义详情."""
    with Session(request.app.state.database_engine) as session:
        return get_report(
            session,
            principal,
            id,
            permission_service=permission_service,
        )


@router.post("/reports/{id}/run", status_code=200)
@api_endpoint(
    entity="Report",
    action="Report.run",
    permission="report:read",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_reports_by_id_run(
    request: Request,
    id: str = Path(...),
    body: ReportRunInput | None = Body(default=None),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """运行自定义报表并保存 UTF-8 CSV 产物 (200, low 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return run_report(
            session,
            principal,
            id,
            body,
            file_storage=request.app.state.file_storage,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = [
    "get_reports",
    "get_reports_by_id",
    "get_reports_runs_by_run_id_export",
    "post_reports",
    "post_reports_by_id_run",
    "router",
]
