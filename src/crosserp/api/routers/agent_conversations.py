"""P4-01c 智能体会话、SSE 流式问答、运行步骤与建议闭环 13 接口 JSON API。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body。
# ruff: noqa: B008, RUF002

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from crosserp.agent.conversation_service import (
    ActionReasonInput,
    AgentRunCreateInput,
    AgentSuggestionCreateInput,
    ChatMessageCreateInput,
    SuggestionStepInput,
    ThreadCreateInput,
    cancel_run,
    create_run,
    create_suggestion,
    create_thread,
    dismiss_suggestion,
    format_sse_events,
    get_run,
    list_run_steps,
    list_runs,
    list_suggestions,
    list_thread_messages,
    list_threads,
    record_suggestion_step,
    send_thread_message,
)
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["智能体中心"])


@router.get("/agent/threads")
@api_endpoint(
    entity="AgentThread",
    action="AgentThread.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_threads(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询本人会话线程列表。"""
    params = PageParams(page=page, pageSize=page_size)
    with Session(request.app.state.database_engine) as session:
        return list_threads(session, principal, permission_service, params, q, sort)


@router.post("/agent/threads", status_code=201)
@api_endpoint(
    entity="AgentThread",
    action="AgentThread.create",
    permission="system:read",
    risk_tier="none",
    idempotency="dispatcher",
)
def post_agent_threads(
    request: Request,
    body: ThreadCreateInput = Body(default_factory=ThreadCreateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建会话线程。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_thread(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/agent/threads/{id}/messages")
@api_endpoint(
    entity="AgentThread",
    action="AgentThread.read_messages",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_thread_messages(
    request: Request,
    id: str = Path(...),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询指定会话的消息历史。"""
    params = PageParams(page=page, pageSize=page_size)
    with Session(request.app.state.database_engine) as session:
        return list_thread_messages(session, principal, permission_service, id, params)


@router.post("/agent/threads/{id}/messages", response_model=None)
@api_endpoint(
    entity="AgentThread",
    action="AgentThread.messages",
    permission="system:read",
    risk_tier="none",
    idempotency="dispatcher",
)
def post_agent_thread_messages(
    request: Request,
    id: str = Path(...),
    body: ChatMessageCreateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any] | StreamingResponse:
    """发送对话消息（支持 SSE text/event-stream 流式与 JSON 结构化返回）。"""
    _write_guard(request, principal, csrf)
    accept_raw = request.headers.get("Accept")
    accept_header = accept_raw if accept_raw is not None else ""
    wants_sse = "text/event-stream" in accept_header.casefold() and body.stream
    deltas: list[str] = []

    def capture_delta(chunk: str) -> None:
        deltas.append(chunk)

    with Session(request.app.state.database_engine, expire_on_commit=False) as session:
        result = send_thread_message(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            raw_session_token=request.cookies.get("crosserp_session"),
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
            on_delta=capture_delta if wants_sse else None,
            release_lock_before_http=True,
        )
        if session.in_transaction():
            session.commit()

    if wants_sse:
        frames = format_sse_events(result, deltas)

        def event_stream() -> Iterator[str]:
            yield from frames

        return StreamingResponse(event_stream(), media_type="text/event-stream")
    return result


@router.get("/agent/runs")
@api_endpoint(
    entity="AgentRun",
    action="AgentRun.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_runs(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    user_id: str | None = Query(default=None, alias="userId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询运行记录列表。"""
    params = PageParams(page=page, pageSize=page_size)
    with Session(request.app.state.database_engine) as session:
        return list_runs(session, principal, permission_service, params, q, sort, user_id)


@router.post("/agent/runs", status_code=200)
@api_endpoint(
    entity="AgentRun",
    action="AgentRun.create",
    permission="system:read",
    risk_tier="none",
    idempotency="dispatcher",
)
def post_agent_runs(
    request: Request,
    body: AgentRunCreateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """登记并执行一次提问运行。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine, expire_on_commit=False) as session:
        result = create_run(
            session,
            principal,
            body,
            permission_service=permission_service,
            raw_session_token=request.cookies.get("crosserp_session"),
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
            release_lock_before_http=True,
        )
        if session.in_transaction():
            session.commit()
        return result


@router.get("/agent/runs/{id}")
@api_endpoint(
    entity="AgentRun",
    action="AgentRun.get",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_run_detail(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单次运行详情。"""
    with Session(request.app.state.database_engine) as session:
        return get_run(session, principal, permission_service, id)


@router.get("/agent/runs/{id}/steps")
@api_endpoint(
    entity="AgentRun",
    action="AgentRun.read_steps",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_run_steps(
    request: Request,
    id: str = Path(...),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询运行步骤与工具调用轨迹。"""
    params = PageParams(page=page, pageSize=page_size)
    with Session(request.app.state.database_engine) as session:
        return list_run_steps(session, principal, permission_service, id, params, q, sort)


@router.post("/agent/runs/{id}/suggestion-step")
@api_endpoint(
    entity="AgentRun",
    action="AgentRun.suggestion_step",
    permission="system:read",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_agent_run_suggestion_step(
    request: Request,
    id: str = Path(...),
    body: SuggestionStepInput = Body(default_factory=SuggestionStepInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """记录建议步骤（中风险，支持 24h 撤销并入每日摘要）。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return record_suggestion_step(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/agent/runs/{id}/cancel")
@api_endpoint(
    entity="AgentRun",
    action="AgentRun.cancel",
    permission="authenticated",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_agent_run_cancel(
    request: Request,
    id: str = Path(...),
    body: ActionReasonInput = Body(default_factory=ActionReasonInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """停止进行中的运行并作废关联委托（Critical 档，仅真人）。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return cancel_run(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/agent/suggestions")
@api_endpoint(
    entity="AgentSuggestion",
    action="AgentSuggestion.list",
    permission="agent_suggestion:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_suggestions(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, alias="pageSize", ge=1, le=200),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询智能体建议列表。"""
    params = PageParams(page=page, pageSize=page_size)
    with Session(request.app.state.database_engine) as session:
        return list_suggestions(session, principal, permission_service, params, q, sort)


@router.post("/agent/suggestions", status_code=201)
@api_endpoint(
    entity="AgentSuggestion",
    action="AgentSuggestion.create",
    permission="agent_suggestion:create",
    risk_tier="medium",
    idempotency="dispatcher",
)
def post_agent_suggestions(
    request: Request,
    body: AgentSuggestionCreateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提交建议并生成关联审批草稿（不直接写入正式业务账务表）。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_suggestion(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/agent/suggestions/{id}/dismiss")
@api_endpoint(
    entity="AgentSuggestion",
    action="AgentSuggestion.dismiss",
    permission="agent_suggestion:read",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_agent_suggestion_dismiss(
    request: Request,
    id: str = Path(...),
    body: ActionReasonInput = Body(default_factory=ActionReasonInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """忽略建议（Critical 档，仅真人）。"""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return dismiss_suggestion(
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
