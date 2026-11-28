"""总账期初建账、试算启用与期末结账/反结账 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body/File/Form.
# ruff: noqa: B008

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, File, Form, Header, Path, Query, Request, UploadFile
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.gl.periods_opening import (
    OpeningBatchActionRequest,
    PeriodCloseRequest,
    PeriodReopenCreateRequest,
    activate_opening_batch,
    close_accounting_period,
    import_opening_data,
    list_accounting_periods,
    list_opening_batches,
    list_reopen_requests,
    submit_period_reopen_request,
    trial_opening_batch,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["总账与成本核算"])


@router.get("/accounting/opening")
@api_endpoint(
    entity="OpeningBatch",
    action="OpeningBatch.list",
    permission="journal_entry:create",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_opening(
    request: Request,
    period: str | None = Query(None),
    status: str | None = Query(None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询期初批次列表与最新期初信息."""
    with Session(request.app.state.database_engine) as session:
        return list_opening_batches(
            session,
            principal,
            permission_service=permission_service,
            period=period,
            status=status,
        )


@router.post("/accounting/opening/imports", status_code=201)
@api_endpoint(
    entity="IngestBatch",
    action="IngestBatch.create",
    permission="journal_entry:create",
    risk_tier="high",
    idempotency="dispatcher",
)
async def post_accounting_opening_imports(
    request: Request,
    file: Annotated[UploadFile, File(...)],
    meta: str | None = Form(None),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """导入期初数据文件 (JSON/CSV)."""
    _write_guard(request, principal, csrf)
    filename = file.filename
    if filename is None:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件名不能为空", status_code=422)
    content = await file.read()
    with Session(request.app.state.database_engine) as session, session.begin():
        return import_opening_data(
            session,
            principal,
            filename=filename,
            content_type=file.content_type,
            content=content,
            meta_raw=meta,
            file_storage=request.app.state.file_storage,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/accounting/opening/trial")
@api_endpoint(
    entity="OpeningBatch",
    action="OpeningBatch.trial",
    permission="journal_entry:create",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_accounting_opening_trial(
    request: Request,
    body: OpeningBatchActionRequest = Body(default_factory=OpeningBatchActionRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """期初试算平衡校验."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return trial_opening_batch(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/accounting/opening/activate")
@api_endpoint(
    entity="OpeningBatch",
    action="OpeningBatch.activate",
    permission="journal_entry:submit",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_accounting_opening_activate(
    request: Request,
    body: OpeningBatchActionRequest = Body(default_factory=OpeningBatchActionRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """期初启用提交审批并锁定 (仅真人)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return activate_opening_batch(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/accounting/periods")
@api_endpoint(
    entity="AccountingPeriod",
    action="AccountingPeriod.list",
    permission="period_closing_voucher:read",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_periods(
    request: Request,
    period: str | None = Query(None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询会计期间与 7 项结账检查清单."""
    with Session(request.app.state.database_engine) as session:
        return list_accounting_periods(
            session,
            principal,
            permission_service=permission_service,
            period=period,
        )


@router.post("/accounting/periods/{period}/close")
@api_endpoint(
    entity="AccountingPeriod",
    action="AccountingPeriod.close",
    permission="period_closing_voucher:approve",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_accounting_periods_by_period_close(
    request: Request,
    period: str = Path(...),
    body: PeriodCloseRequest = Body(default_factory=PeriodCloseRequest),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """期末结账 (7 项检查清单全通过, 仅真人)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return close_accounting_period(
            session,
            principal,
            period,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/accounting/period-reopen-requests")
@api_endpoint(
    entity="AccountingPeriod",
    action="AccountingPeriod.list",
    permission="period_closing_voucher:cancel",
    risk_tier="none",
    idempotency="none",
)
def get_accounting_period_reopen_requests(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询反结账申请列表."""
    with Session(request.app.state.database_engine) as session:
        return list_reopen_requests(
            session,
            principal,
            permission_service=permission_service,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
        )


@router.post("/accounting/periods/{period}/reopen-requests")
@api_endpoint(
    entity="AccountingPeriod",
    action="AccountingPeriod.reopen_requests",
    permission="period_closing_voucher:cancel",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_accounting_periods_by_period_reopen_requests(
    request: Request,
    period: str = Path(...),
    body: PeriodReopenCreateRequest = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提交反结账申请 (双重职责分离, 仅真人)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return submit_period_reopen_request(
            session,
            principal,
            period,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = [
    "get_accounting_opening",
    "get_accounting_period_reopen_requests",
    "get_accounting_periods",
    "post_accounting_opening_activate",
    "post_accounting_opening_imports",
    "post_accounting_opening_trial",
    "post_accounting_periods_by_period_close",
    "post_accounting_periods_by_period_reopen_requests",
    "router",
]
