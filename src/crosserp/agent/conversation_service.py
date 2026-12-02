"""P4-01c 智能体会话线程、SSE 流式问答、运行步骤与建议闭环服务层。"""

# 统一错误消息和实体名称沿用项目中文口径。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.agent.guard import (
    CrossErpGuardMiddleware,
    DelegationManager,
    get_ai_mode,
    resolve_session_id_for_principal,
    verify_initiator_match,
)
from crosserp.agent.worker_adapter import (
    WorkerRunRequest,
    WorkerRunResult,
    resolve_worker_adapter,
)
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, PageParams
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.auth.roles import Role
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    AgentDefinitionRecord,
    AgentMessage,
    AgentRun,
    AgentRunStep,
    AgentSuggestion,
    AgentThread,
    AppUser,
)
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import ActorType, Principal


class InitiatorSnapshot(CamelModel):
    user_id: str = Field(min_length=1)
    role: str = Field(min_length=1)


class ThreadCreateInput(CamelModel):
    title: str | None = Field(default=None, max_length=255)
    agent_definition_id: UUID | None = Field(default=None)
    page_context: dict[str, Any] = Field(default_factory=dict)


class ChatMessageCreateInput(CamelModel):
    content: str = Field(min_length=1)
    initiator: InitiatorSnapshot
    stream: bool = True
    model: str | None = Field(default=None, max_length=200)
    page_context: dict[str, Any] | None = Field(default=None)


class AgentRunCreateInput(CamelModel):
    thread_id: str | None = Field(default=None)
    question: str = Field(min_length=1)
    initiator: InitiatorSnapshot
    page_context: dict[str, Any] = Field(default_factory=dict)
    model: str | None = Field(default=None, max_length=200)


class SuggestionStepInput(CamelModel):
    kind: str = Field(default="agent.suggestion", min_length=1, max_length=64)
    module: str = Field(default="agent", min_length=1, max_length=32)
    autonomy_level: Literal["L1", "L2", "L3"] = Field(default="L2")
    confidence: Literal["high", "medium", "low"] = Field(default="medium")
    payload: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)


class AgentSuggestionCreateInput(CamelModel):
    agent_run_id: UUID | None = Field(default=None)
    kind: str = Field(min_length=1, max_length=64)
    module: str = Field(default="agent", min_length=1, max_length=32)
    autonomy_level: Literal["L1", "L2", "L3"] = Field(default="L2")
    confidence: Literal["high", "medium", "low"] = Field(default="medium")
    payload: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    on_behalf_of: UUID | None = Field(default=None)


class ActionReasonInput(CamelModel):
    comment: str | None = Field(default=None, max_length=2000)
    reason: str | None = Field(default=None, max_length=2000)
    expected_version: int | None = Field(default=None, ge=0)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _require_effective_user(session: Session, principal: Principal) -> AppUser:
    effective_id = principal.effective_user_id
    if effective_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    user = session.get(AppUser, effective_id)
    if user is None or not user.is_active:
        raise APIError(ErrorCode.AUTH_REQUIRED, "用户未登录或已停用", status_code=401)
    return user


def _parse_uuid_or_not_found(raw_id: str) -> UUID:
    try:
        return UUID(str(raw_id).strip())
    except ValueError as exc:
        raise not_found() from exc


def _can_view_all_runs(permission_service: PermissionService, principal: Principal) -> bool:
    perms = permission_service.current_permissions(principal)
    return "audit_log:read" in perms


def _can_view_all_suggestions(permission_service: PermissionService, principal: Principal) -> bool:
    perms = permission_service.current_permissions(principal)
    return (
        "audit_log:read" in perms
        or "approval:approve" in perms
        or Role.ADMIN.value in principal.roles
        or Role.FINANCE.value in principal.roles
    )


def _load_owned_thread(session: Session, thread_id: str, owner_id: UUID) -> AgentThread:
    parsed = _parse_uuid_or_not_found(thread_id)
    row = session.get(AgentThread, parsed)
    if row is None or row.user_id != owner_id:
        raise not_found()
    return row


def _load_visible_run(
    session: Session,
    run_id: str,
    principal: Principal,
    permission_service: PermissionService,
    *,
    owner_only: bool,
) -> AgentRun:
    effective_id = principal.effective_user_id
    if effective_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    parsed = _parse_uuid_or_not_found(run_id)
    row = session.get(AgentRun, parsed)
    if row is None:
        raise not_found()
    if row.user_id == effective_id:
        return row
    if not owner_only and _can_view_all_runs(permission_service, principal):
        return row
    raise not_found()


def _thread_dict(row: AgentThread) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "threadId": str(row.id),
        "userId": str(row.user_id),
        "ownerId": str(row.user_id),
        "agentDefinitionId": str(row.agent_definition_id)
        if row.agent_definition_id is not None
        else None,
        "title": row.title,
        "pageContext": row.page_context_json,
        "status": row.status,
        "lastMessageAt": row.last_message_at.isoformat(),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _message_dict(row: AgentMessage) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "threadId": str(row.thread_id),
        "role": row.role,
        "content": row.content,
        "runId": str(row.run_id) if row.run_id is not None else None,
        "toolCalls": row.tool_calls_json,
        "citations": row.citations_json,
        "createdAt": row.created_at.isoformat(),
    }


def _run_dict(row: AgentRun) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "runId": str(row.id),
        "threadId": str(row.thread_id) if row.thread_id is not None else None,
        "userId": str(row.user_id),
        "delegationId": str(row.delegation_id) if row.delegation_id is not None else None,
        "status": row.status,
        "question": row.question,
        "answer": row.answer,
        "initiator": row.initiator_json,
        "pageContext": row.page_context_json,
        "errorCode": row.error_code,
        "errorMessage": row.error_message,
        "version": int(row.version),
        "startedAt": row.started_at.isoformat(),
        "finishedAt": row.finished_at.isoformat() if row.finished_at is not None else None,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _step_dict(row: AgentRunStep) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "runId": str(row.run_id),
        "seq": int(row.seq),
        "stepKind": row.step_kind,
        "toolName": row.tool_name,
        "status": row.status,
        "input": row.input_json,
        "output": row.output_json,
        "latencyMs": int(row.latency_ms),
        "createdAt": row.created_at.isoformat(),
    }


def _suggestion_dict(row: AgentSuggestion) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "agentRunId": str(row.agent_run_id) if row.agent_run_id is not None else None,
        "kind": row.kind,
        "module": row.module,
        "autonomyLevel": row.autonomy_level,
        "confidence": row.confidence,
        "status": row.status,
        "payload": row.payload_json,
        "evidence": row.evidence_json,
        "onBehalfOf": str(row.on_behalf_of),
        "approvalId": str(row.approval_id) if row.approval_id is not None else None,
        "undoId": str(row.undo_id) if row.undo_id is not None else None,
        "undoDeadline": row.undo_deadline.isoformat() if row.undo_deadline is not None else None,
        "version": int(row.version),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _paginate_query(
    session: Session,
    stmt: Any,
    params: PageParams,
) -> tuple[list[Any], int]:
    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    offset = (params.page - 1) * params.page_size
    rows = list(session.scalars(stmt.offset(offset).limit(params.page_size)))
    return rows, total


def _apply_sort(stmt: Any, sort: str | None, mapping: dict[str, Any], default_col: Any) -> Any:
    if sort is None or not sort.strip():
        return stmt.order_by(default_col.desc())
    cleaned = sort.strip()
    desc = cleaned.startswith("-")
    field_name = cleaned[1:] if desc else cleaned
    if field_name not in mapping:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的排序字段: {field_name}",
            details={"allowedFields": sorted(mapping)},
            status_code=422,
        )
    col = mapping[field_name]
    return stmt.order_by(col.desc() if desc else col.asc())


def list_threads(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    params: PageParams,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询本人可见的智能体会话线程。"""
    permission_service.require(principal, "agent_tool:read")
    user = _require_effective_user(session, principal)
    stmt = select(AgentThread).where(AgentThread.user_id == user.id)
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(
            or_(
                AgentThread.title.ilike(f"%{needle}%"),
                uuid_text_match(AgentThread.id, needle),
            )
        )
    stmt = _apply_sort(
        stmt,
        sort,
        {
            "lastMessageAt": AgentThread.last_message_at,
            "createdAt": AgentThread.created_at,
            "updatedAt": AgentThread.updated_at,
            "title": AgentThread.title,
        },
        AgentThread.last_message_at,
    )
    rows, total = _paginate_query(session, stmt, params)
    return {
        "items": [_thread_dict(row) for row in rows],
        "page": params.page,
        "pageSize": params.page_size,
        "total": total,
    }


def create_thread(
    session: Session,
    principal: Principal,
    body: ThreadCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建会话线程（仅绑定当前登录人）。"""
    permission_service.require(principal, "system:read")
    user = _require_effective_user(session, principal)
    thread_id = uuid4()
    raw_title = body.title.strip() if body.title is not None else ""
    title = raw_title if raw_title else "新对话"
    payload_data = {
        "title": title,
        "agentDefinitionId": str(body.agent_definition_id)
        if body.agent_definition_id is not None
        else None,
        "pageContext": body.page_context,
    }

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        row = AgentThread(
            id=thread_id,
            user_id=user.id,
            agent_definition_id=body.agent_definition_id,
            title=title,
            page_context_json=body.page_context,
            status="active",
            last_message_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        detail = _thread_dict(row)
        return {
            **detail,
            **action_audit(before=None, after=detail),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="system:read",
            risk_tier=RiskTier.NONE,
            action="AgentThread.create",
            entity="AgentThread",
            entity_id=thread_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def list_thread_messages(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    thread_id: str,
    params: PageParams,
) -> dict[str, Any]:
    """查询指定会话的消息历史（非本人会话返 404）。"""
    permission_service.require(principal, "agent_tool:read")
    user = _require_effective_user(session, principal)
    thread = _load_owned_thread(session, thread_id, user.id)
    stmt = (
        select(AgentMessage)
        .where(AgentMessage.thread_id == thread.id)
        .order_by(AgentMessage.created_at.asc(), AgentMessage.id.asc())
    )
    rows, total = _paginate_query(session, stmt, params)
    return {
        "threadId": str(thread.id),
        "items": [_message_dict(row) for row in rows],
        "page": params.page,
        "pageSize": params.page_size,
        "total": total,
    }


def _prepare_worker_turn(
    session: Session,
    *,
    user: AppUser,
    principal: Principal,
    permission_service: PermissionService,
    thread: AgentThread | None,
    question: str,
    initiator: InitiatorSnapshot,
    page_context: dict[str, Any],
    raw_session_token: str | None,
) -> tuple[AgentRun, UUID]:
    """落库运行记录、用户消息并签发委托通行证。"""
    now = _utc_now()
    run_id = uuid4()
    run_row = AgentRun(
        id=run_id,
        thread_id=thread.id if thread is not None else None,
        user_id=user.id,
        delegation_id=None,
        status="running",
        question=question,
        answer=None,
        initiator_json={"userId": initiator.user_id, "role": initiator.role},
        page_context_json=page_context,
        error_code=None,
        error_message=None,
        version=1,
        started_at=now,
        finished_at=None,
        created_at=now,
        updated_at=now,
    )
    session.add(run_row)
    session.flush()

    session_id = resolve_session_id_for_principal(session, principal, raw_session_token)
    scopes = sorted(permission_service.current_permissions(principal))
    delegation = DelegationManager.issue_or_renew(
        session,
        user=user,
        session_id=session_id,
        thread_id=str(thread.id) if thread is not None else None,
        run_id=str(run_id),
        scopes=scopes,
        max_autonomy="L3",
        ttl_minutes=60,
    )
    run_row.delegation_id = delegation.id
    session.flush()

    if thread is not None:
        session.add(
            AgentMessage(
                id=uuid4(),
                thread_id=thread.id,
                role="user",
                content=question,
                run_id=run_id,
                tool_calls_json=[],
                citations_json=[],
                created_at=now,
            )
        )
        session.flush()
    return run_row, delegation.id


def _run_worker_prepared(
    session: Session,
    *,
    user: AppUser,
    principal: Principal,
    permission_service: PermissionService,
    run_row: AgentRun,
    delegation_id: UUID,
    thread: AgentThread | None,
    question: str,
    page_context: dict[str, Any],
    raw_session_token: str | None,
    requested_model: str | None,
    release_lock_before_http: bool,
    on_delta: Callable[[str], None] | None,
) -> WorkerRunResult:
    """在已准备的 AgentRun 上执行守卫、模型调用与工具链路，完成后更新 run_row 终态。"""
    exec_principal = replace(
        principal,
        actor_type=ActorType.AGENT if principal.is_agent else principal.actor_type,
        on_behalf_of=user.id,
        delegation_id=str(delegation_id),
        run_id=str(run_row.id),
    )
    # 先校验外部调用边界并触发一次运行时执行。
    CrossErpGuardMiddleware.check_before_call(
        session,
        permission_service=permission_service,
        principal=exec_principal,
        delegation_id=delegation_id,
        raw_session_token=raw_session_token,
        required_permission=None,
    )
    resolved_model = cast(str | None, None)
    if requested_model is not None and requested_model.strip():
        resolved_model = requested_model.strip()
    elif (
        "model" in page_context
        and page_context["model"] is not None
        and str(page_context["model"]).strip()
    ):
        resolved_model = str(page_context["model"]).strip()
    elif thread is not None and thread.agent_definition_id is not None:
        def_row = session.get(AgentDefinitionRecord, thread.agent_definition_id)
        if (
            def_row is not None
            and def_row.model_override is not None
            and def_row.model_override.strip()
        ):
            resolved_model = def_row.model_override.strip()

    try:
        adapter = resolve_worker_adapter(session)
        worker_result = adapter.execute(
            session,
            principal=exec_principal,
            permission_service=permission_service,
            req=WorkerRunRequest(
                run_id=run_row.id,
                thread_id=thread.id if thread is not None else None,
                delegation_id=delegation_id,
                question=question,
                page_context=page_context,
                raw_session_token=raw_session_token,
                model_override=resolved_model,
                release_lock_before_http=release_lock_before_http,
            ),
            on_delta=on_delta,
        )
    except APIError as exc:
        if release_lock_before_http:
            fail_at = _utc_now()
            run_row.status = "failed"
            run_row.error_code = exc.code.value
            run_row.error_message = str(exc)[:500]
            run_row.finished_at = fail_at
            run_row.updated_at = fail_at
            session.commit()
        raise

    done_at = _utc_now()
    run_row.status = "finished"
    run_row.answer = worker_result.answer
    run_row.finished_at = done_at
    run_row.updated_at = done_at
    run_row.version = int(run_row.version) + 1
    if (
        thread is not None
        and worker_result.generated_title.strip()
        and thread.title.strip() in {"", "新对话", "页面助手对话", "智能体对话", "未命名会话"}
    ):
        thread.title = worker_result.generated_title.strip()[:255]
    session.flush()
    if release_lock_before_http and session.in_transaction():
        session.commit()
    return worker_result


def _execute_worker_turn(
    session: Session,
    *,
    user: AppUser,
    principal: Principal,
    permission_service: PermissionService,
    thread: AgentThread | None,
    question: str,
    initiator: InitiatorSnapshot,
    page_context: dict[str, Any],
    raw_session_token: str | None,
    requested_model: str | None,
    on_delta: Callable[[str], None] | None,
) -> tuple[AgentRun, UUID, WorkerRunResult]:
    """落库运行记录、签发委托并调用确定性/SSE Worker 执行问答（单事务模式）。"""
    run_row, delegation_id = _prepare_worker_turn(
        session,
        user=user,
        principal=principal,
        permission_service=permission_service,
        thread=thread,
        question=question,
        initiator=initiator,
        page_context=page_context,
        raw_session_token=raw_session_token,
    )
    worker_result = _run_worker_prepared(
        session,
        user=user,
        principal=principal,
        permission_service=permission_service,
        run_row=run_row,
        delegation_id=delegation_id,
        thread=thread,
        question=question,
        page_context=page_context,
        raw_session_token=raw_session_token,
        requested_model=requested_model,
        release_lock_before_http=False,
        on_delta=on_delta,
    )
    return run_row, delegation_id, worker_result


def _serialize_steps(result: WorkerRunResult) -> list[dict[str, Any]]:
    return [
        {
            "seq": s.seq,
            "stepKind": s.step_kind,
            "toolName": s.tool_name,
            "status": s.status,
            "output": s.output,
            "latencyMs": s.latency_ms,
        }
        for s in result.steps
    ]


def send_thread_message(
    session: Session,
    principal: Principal,
    thread_id: str,
    body: ChatMessageCreateInput,
    *,
    permission_service: PermissionService,
    raw_session_token: str | None,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
    on_delta: Callable[[str], None] | None,
    release_lock_before_http: bool = False,
) -> dict[str, Any]:
    """向本人会话发送消息并触发一次问答运行。"""
    permission_service.require(principal, "system:read")
    user = _require_effective_user(session, principal)
    verify_initiator_match(principal, body.initiator.user_id)
    thread = _load_owned_thread(session, thread_id, user.id)
    if get_ai_mode(session) == "off":
        raise APIError(
            ErrorCode.AI_MODE_OFF,
            "AI 已关闭，无法发起智能体问答",
            status_code=409,
        )

    payload_data = {
        "threadId": str(thread.id),
        "content": body.content,
        "initiator": {"userId": body.initiator.user_id, "role": body.initiator.role},
        "stream": body.stream,
        "model": body.model,
    }

    effective_page_ctx = (
        body.page_context if body.page_context is not None else thread.page_context_json
    )

    if release_lock_before_http:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="AgentThread.messages",
        )
        if replay is not None:
            if session.in_transaction():
                session.commit()
            return cast(dict[str, Any], replay)

        if body.page_context is not None:
            thread.page_context_json = {
                k: v for k, v in body.page_context.items() if k != "uploadedFileIds"
            }
        before_snap = {
            "threadId": str(thread.id),
            "lastMessageAt": thread.last_message_at.isoformat(),
        }
        run_row, delegation_id = _prepare_worker_turn(
            session,
            user=user,
            principal=principal,
            permission_service=permission_service,
            thread=thread,
            question=body.content,
            initiator=body.initiator,
            page_context=effective_page_ctx,
            raw_session_token=raw_session_token,
        )
        session.commit()

        worker_result = _run_worker_prepared(
            session,
            user=user,
            principal=principal,
            permission_service=permission_service,
            run_row=run_row,
            delegation_id=delegation_id,
            thread=thread,
            question=body.content,
            page_context=effective_page_ctx,
            raw_session_token=raw_session_token,
            requested_model=body.model,
            release_lock_before_http=True,
            on_delta=on_delta,
        )

        def finalize_action() -> dict[str, Any]:
            msg_id = uuid4()
            now = _utc_now()
            serialized_steps = _serialize_steps(worker_result)
            assistant_msg = AgentMessage(
                id=msg_id,
                thread_id=thread.id,
                role="assistant",
                content=worker_result.answer,
                run_id=run_row.id,
                tool_calls_json=serialized_steps,
                citations_json=worker_result.citations,
                created_at=now,
            )
            session.add(assistant_msg)
            thread.last_message_at = now
            thread.updated_at = now
            session.flush()
            result_body: dict[str, Any] = {
                "id": str(msg_id),
                "messageId": str(msg_id),
                "threadId": str(thread.id),
                "runId": str(run_row.id),
                "delegationId": str(delegation_id),
                "status": run_row.status,
                "answer": worker_result.answer,
                "model": worker_result.model,
                "citations": worker_result.citations,
                "steps": serialized_steps,
            }
            return {
                **result_body,
                **action_audit(before=before_snap, after=result_body),
            }

        return cast(
            dict[str, Any],
            _dispatcher(session, permission_service).dispatch(
                principal=principal,
                permission="system:read",
                risk_tier=RiskTier.NONE,
                action="AgentThread.messages",
                entity="AgentThread",
                entity_id=thread.id,
                payload=payload_data,
                idempotency_key=idempotency_key,
                request_id=request_id,
                tool_call_id=tool_call_id,
                business_action=finalize_action,
            ),
        )

    def business_action() -> dict[str, Any]:
        if body.page_context is not None:
            thread.page_context_json = {
                k: v for k, v in body.page_context.items() if k != "uploadedFileIds"
            }
        before_snap = {
            "threadId": str(thread.id),
            "lastMessageAt": thread.last_message_at.isoformat(),
        }
        run_row, delegation_id, worker_result = _execute_worker_turn(
            session,
            user=user,
            principal=principal,
            permission_service=permission_service,
            thread=thread,
            question=body.content,
            initiator=body.initiator,
            page_context=effective_page_ctx,
            raw_session_token=raw_session_token,
            requested_model=body.model,
            on_delta=on_delta,
        )
        msg_id = uuid4()
        now = _utc_now()
        serialized_steps = _serialize_steps(worker_result)
        assistant_msg = AgentMessage(
            id=msg_id,
            thread_id=thread.id,
            role="assistant",
            content=worker_result.answer,
            run_id=run_row.id,
            tool_calls_json=serialized_steps,
            citations_json=worker_result.citations,
            created_at=now,
        )
        session.add(assistant_msg)
        thread.last_message_at = now
        thread.updated_at = now
        session.flush()
        result_body: dict[str, Any] = {
            "id": str(msg_id),
            "messageId": str(msg_id),
            "threadId": str(thread.id),
            "runId": str(run_row.id),
            "delegationId": str(delegation_id),
            "status": run_row.status,
            "answer": worker_result.answer,
            "model": worker_result.model,
            "citations": worker_result.citations,
            "steps": serialized_steps,
        }
        return {
            **result_body,
            **action_audit(before=before_snap, after=result_body),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="system:read",
            risk_tier=RiskTier.NONE,
            action="AgentThread.messages",
            entity="AgentThread",
            entity_id=thread.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def format_sse_events(result: dict[str, Any], deltas: list[str]) -> list[str]:
    """将 delta 分片与最终 done 结果格式化为标准 SSE 文本帧。"""
    frames: list[str] = []
    chunks = deltas if deltas else [str(result["answer"])]
    for piece in chunks:
        if piece:
            frames.append(
                f"event: delta\ndata: {json.dumps({'content': piece}, ensure_ascii=False)}\n\n"
            )
    done_payload = {
        "runId": result["runId"],
        "delegationId": result["delegationId"],
        "messageId": result["messageId"],
        "threadId": result["threadId"],
        "answer": result["answer"],
        "model": result["model"],
        "citations": result["citations"],
        "steps": result["steps"],
    }
    frames.append(f"event: done\ndata: {json.dumps(done_payload, ensure_ascii=False)}\n\n")
    return frames


def list_runs(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    params: PageParams,
    q: str | None,
    sort: str | None,
    user_id_filter: str | None,
) -> dict[str, Any]:
    """查询运行记录；普通用户仅看本人，具 audit_log:read 可看全部或按 userId 筛选。"""
    permission_service.require(principal, "agent_tool:read")
    user = _require_effective_user(session, principal)
    stmt = select(AgentRun)
    if _can_view_all_runs(permission_service, principal):
        if user_id_filter is not None and user_id_filter.strip():
            stmt = stmt.where(AgentRun.user_id == _parse_uuid_or_not_found(user_id_filter))
    else:
        stmt = stmt.where(AgentRun.user_id == user.id)
        if user_id_filter is not None and user_id_filter.strip():
            requested_uid = _parse_uuid_or_not_found(user_id_filter)
            if requested_uid != user.id:
                return {"items": [], "page": params.page, "pageSize": params.page_size, "total": 0}
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(
            or_(
                AgentRun.question.ilike(f"%{needle}%"),
                uuid_text_match(AgentRun.id, needle),
            )
        )
    stmt = _apply_sort(
        stmt,
        sort,
        {
            "startedAt": AgentRun.started_at,
            "createdAt": AgentRun.created_at,
            "updatedAt": AgentRun.updated_at,
            "status": AgentRun.status,
        },
        AgentRun.created_at,
    )
    rows, total = _paginate_query(session, stmt, params)
    return {
        "items": [_run_dict(row) for row in rows],
        "page": params.page,
        "pageSize": params.page_size,
        "total": total,
    }


def create_run(
    session: Session,
    principal: Principal,
    body: AgentRunCreateInput,
    *,
    permission_service: PermissionService,
    raw_session_token: str | None,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
    release_lock_before_http: bool = False,
) -> dict[str, Any]:
    """登记并执行一次提问运行（绑定发起人、签发委托并生成 Checkpoint）。"""
    permission_service.require(principal, "system:read")
    user = _require_effective_user(session, principal)
    verify_initiator_match(principal, body.initiator.user_id)
    if get_ai_mode(session) == "off":
        raise APIError(
            ErrorCode.AI_MODE_OFF,
            "AI 已关闭，无法发起智能体运行",
            status_code=409,
        )

    existing_thread = (
        _load_owned_thread(session, body.thread_id, user.id)
        if body.thread_id is not None and body.thread_id.strip()
        else None
    )

    run_entity_id = uuid4()
    payload_data = {
        "threadId": str(existing_thread.id) if existing_thread is not None else None,
        "question": body.question,
        "initiator": {"userId": body.initiator.user_id, "role": body.initiator.role},
        "pageContext": body.page_context,
        "model": body.model,
    }

    if release_lock_before_http:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="AgentRun.create",
        )
        if replay is not None:
            if session.in_transaction():
                session.commit()
            return cast(dict[str, Any], replay)

        now = _utc_now()
        target_thread = existing_thread
        if target_thread is None:
            raw_preview = body.question.strip()[:40]
            title_preview = raw_preview if raw_preview else "智能体问答"
            target_thread = AgentThread(
                id=uuid4(),
                user_id=user.id,
                agent_definition_id=None,
                title=title_preview,
                page_context_json=body.page_context,
                status="active",
                last_message_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(target_thread)
            session.flush()

        run_row, delegation_id = _prepare_worker_turn(
            session,
            user=user,
            principal=principal,
            permission_service=permission_service,
            thread=target_thread,
            question=body.question,
            initiator=body.initiator,
            page_context=body.page_context,
            raw_session_token=raw_session_token,
        )
        session.commit()

        worker_result = _run_worker_prepared(
            session,
            user=user,
            principal=principal,
            permission_service=permission_service,
            run_row=run_row,
            delegation_id=delegation_id,
            thread=target_thread,
            question=body.question,
            page_context=body.page_context,
            raw_session_token=raw_session_token,
            requested_model=body.model,
            release_lock_before_http=True,
            on_delta=None,
        )

        def finalize_run_action() -> dict[str, Any]:
            serialized_steps = _serialize_steps(worker_result)
            assistant_msg = AgentMessage(
                id=uuid4(),
                thread_id=target_thread.id,
                role="assistant",
                content=worker_result.answer,
                run_id=run_row.id,
                tool_calls_json=serialized_steps,
                citations_json=worker_result.citations,
                created_at=_utc_now(),
            )
            session.add(assistant_msg)
            target_thread.last_message_at = _utc_now()
            target_thread.updated_at = _utc_now()
            session.flush()
            result_body: dict[str, Any] = {
                "id": str(run_row.id),
                "runId": str(run_row.id),
                "threadId": str(target_thread.id),
                "delegationId": str(delegation_id),
                "status": run_row.status,
                "answer": worker_result.answer,
                "model": worker_result.model,
                "citations": worker_result.citations,
                "steps": serialized_steps,
            }
            return {
                **result_body,
                **action_audit(before=None, after=result_body),
            }

        return cast(
            dict[str, Any],
            _dispatcher(session, permission_service).dispatch(
                principal=principal,
                permission="system:read",
                risk_tier=RiskTier.NONE,
                action="AgentRun.create",
                entity="AgentRun",
                entity_id=run_row.id,
                payload=payload_data,
                idempotency_key=idempotency_key,
                request_id=request_id,
                tool_call_id=tool_call_id,
                business_action=finalize_run_action,
            ),
        )

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        target_thread = existing_thread
        if target_thread is None:
            raw_preview = body.question.strip()[:40]
            title_preview = raw_preview if raw_preview else "智能体问答"
            target_thread = AgentThread(
                id=uuid4(),
                user_id=user.id,
                agent_definition_id=None,
                title=title_preview,
                page_context_json=body.page_context,
                status="active",
                last_message_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(target_thread)
            session.flush()

        run_row, delegation_id, worker_result = _execute_worker_turn(
            session,
            user=user,
            principal=principal,
            permission_service=permission_service,
            thread=target_thread,
            question=body.question,
            initiator=body.initiator,
            page_context=body.page_context,
            raw_session_token=raw_session_token,
            requested_model=body.model,
            on_delta=None,
        )
        serialized_steps = _serialize_steps(worker_result)
        assistant_msg = AgentMessage(
            id=uuid4(),
            thread_id=target_thread.id,
            role="assistant",
            content=worker_result.answer,
            run_id=run_row.id,
            tool_calls_json=serialized_steps,
            citations_json=worker_result.citations,
            created_at=_utc_now(),
        )
        session.add(assistant_msg)
        target_thread.last_message_at = _utc_now()
        target_thread.updated_at = _utc_now()
        session.flush()
        result_body: dict[str, Any] = {
            "id": str(run_row.id),
            "runId": str(run_row.id),
            "threadId": str(target_thread.id),
            "delegationId": str(delegation_id),
            "status": run_row.status,
            "answer": worker_result.answer,
            "model": worker_result.model,
            "citations": worker_result.citations,
            "steps": serialized_steps,
        }
        return {
            **result_body,
            **action_audit(before=None, after=result_body),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="system:read",
            risk_tier=RiskTier.NONE,
            action="AgentRun.create",
            entity="AgentRun",
            entity_id=run_entity_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_run(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    run_id: str,
) -> dict[str, Any]:
    """查询单次运行详情（含步骤列表）。"""
    permission_service.require(principal, "agent_tool:read")
    row = _load_visible_run(session, run_id, principal, permission_service, owner_only=False)
    steps = list(
        session.scalars(
            select(AgentRunStep)
            .where(AgentRunStep.run_id == row.id)
            .order_by(AgentRunStep.seq.asc())
        )
    )
    detail = _run_dict(row)
    detail["steps"] = [_step_dict(step) for step in steps]
    return detail


def list_run_steps(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    run_id: str,
    params: PageParams,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询运行步骤与工具调用轨迹。"""
    permission_service.require(principal, "agent_tool:read")
    run_row = _load_visible_run(session, run_id, principal, permission_service, owner_only=False)
    stmt = select(AgentRunStep).where(AgentRunStep.run_id == run_row.id)
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(
            or_(
                AgentRunStep.tool_name.ilike(f"%{needle}%"),
                AgentRunStep.step_kind.ilike(f"%{needle}%"),
            )
        )
    if sort is None or not sort.strip():
        stmt = stmt.order_by(AgentRunStep.seq.asc())
    else:
        stmt = _apply_sort(
            stmt,
            sort,
            {"seq": AgentRunStep.seq, "createdAt": AgentRunStep.created_at},
            AgentRunStep.seq,
        )
    rows, total = _paginate_query(session, stmt, params)
    return {
        "items": [_step_dict(row) for row in rows],
        "page": params.page,
        "pageSize": params.page_size,
        "total": total,
    }


def record_suggestion_step(
    session: Session,
    principal: Principal,
    run_id: str,
    body: SuggestionStepInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """在指定运行下记录中风险建议步骤，支持 24h 撤销并写入每日摘要。"""
    permission_service.require(principal, "system:read")
    run_row = _load_visible_run(session, run_id, principal, permission_service, owner_only=True)
    effective_id = run_row.user_id

    payload_data = {
        "runId": str(run_row.id),
        "kind": body.kind,
        "module": body.module,
        "autonomyLevel": body.autonomy_level,
        "confidence": body.confidence,
        "payload": body.payload,
        "evidence": body.evidence,
    }
    created_sug_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        max_seq = session.scalar(
            select(func.max(AgentRunStep.seq)).where(AgentRunStep.run_id == run_row.id)
        )
        next_seq = (int(max_seq) if max_seq is not None else 0) + 1
        sug = AgentSuggestion(
            id=created_sug_id,
            agent_run_id=run_row.id,
            kind=body.kind,
            module=body.module,
            autonomy_level=body.autonomy_level,
            confidence=body.confidence,
            status="proposed",
            payload_json={**body.payload, "origin": "agent"},
            evidence_json=body.evidence,
            on_behalf_of=effective_id,
            approval_id=None,
            undo_id=None,
            undo_deadline=now + timedelta(hours=24),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(sug)
        step = AgentRunStep(
            id=uuid4(),
            run_id=run_row.id,
            seq=next_seq,
            step_kind="suggestion",
            tool_name="AgentRun.suggestion_step",
            status="succeeded",
            input_json=payload_data,
            output_json={"suggestionId": str(sug.id), "kind": sug.kind},
            latency_ms=1,
            created_at=now,
        )
        session.add(step)
        session.flush()
        # before 不包含 status 键, 确保 ActionDispatcher.undo 走 reverseAction 撤销新建建议.
        before_snap = {
            "exists": False,
            "runId": str(run_row.id),
            "runStatus": run_row.status,
        }
        after_snap = {
            "exists": True,
            "runId": str(run_row.id),
            "suggestionId": str(sug.id),
            "stepSeq": next_seq,
            "status": sug.status,
        }
        return {
            "id": str(sug.id),
            "runId": str(run_row.id),
            "suggestionId": str(sug.id),
            "stepId": str(step.id),
            "stepSeq": next_seq,
            "status": sug.status,
            **action_audit(before=before_snap, after=after_snap),
            "undo": {
                "action": "AgentRun.revert_suggestion_step",
                "payload": {
                    "suggestionId": str(sug.id),
                    "permission": "agent_suggestion:create",
                },
            },
            "reverseAction": "AgentRun.revert_suggestion_step",
            "reversePayload": {"suggestionId": str(sug.id)},
            "reversePermission": "agent_suggestion:create",
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="system:read",
            risk_tier=RiskTier.MEDIUM,
            action="AgentRun.suggestion_step",
            entity="AgentRun",
            entity_id=run_row.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    if "undoId" in dispatched and dispatched["undoId"] is not None:
        sug_row = session.get(AgentSuggestion, created_sug_id)
        if sug_row is not None and sug_row.undo_id is None:
            sug_row.undo_id = UUID(str(dispatched["undoId"]))
            session.flush()
    return dispatched


def cancel_run(
    session: Session,
    principal: Principal,
    run_id: str,
    body: ActionReasonInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """停止本人运行并撤销关联委托（Critical 档，智能体禁用）。"""
    permission_service.require(principal, "authenticated")
    run_row = _load_visible_run(session, run_id, principal, permission_service, owner_only=True)
    effective_id = run_row.user_id
    payload_data = {
        "runId": str(run_row.id),
        "comment": body.comment,
        "reason": body.reason,
        "expectedVersion": body.expected_version,
    }

    def business_action() -> dict[str, Any]:
        if body.expected_version is not None and int(run_row.version) != body.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "运行记录版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(run_row.version),
                },
                status_code=409,
            )
        now = _utc_now()
        before_snap = {"id": str(run_row.id), "status": run_row.status}
        if run_row.status != "cancelled":
            run_row.status = "cancelled"
            if run_row.finished_at is None:
                run_row.finished_at = now
            run_row.updated_at = now
            run_row.version = int(run_row.version) + 1
            session.flush()
        revoked = DelegationManager.revoke_matching(
            session,
            reason="cancelled",
            user_id=effective_id,
            session_id=None,
            run_id=str(run_row.id),
        )
        after_snap = {
            "id": str(run_row.id),
            "status": run_row.status,
            "revokedDelegations": revoked,
        }
        return {
            "id": str(run_row.id),
            "runId": str(run_row.id),
            "status": run_row.status,
            "revokedDelegations": revoked,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="authenticated",
            risk_tier=RiskTier.CRITICAL,
            action="AgentRun.cancel",
            entity="AgentRun",
            entity_id=run_row.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def list_suggestions(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    params: PageParams,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询智能体建议列表（普通用户仅见本人名下）。"""
    permission_service.require(principal, "agent_suggestion:read")
    user = _require_effective_user(session, principal)
    stmt = select(AgentSuggestion)
    if not _can_view_all_suggestions(permission_service, principal):
        stmt = stmt.where(AgentSuggestion.on_behalf_of == user.id)
    if q is not None and q.strip():
        needle = q.strip()
        stmt = stmt.where(
            or_(
                AgentSuggestion.kind.ilike(f"%{needle}%"),
                AgentSuggestion.module.ilike(f"%{needle}%"),
                AgentSuggestion.status.ilike(f"%{needle}%"),
                uuid_text_match(AgentSuggestion.id, needle),
            )
        )
    stmt = _apply_sort(
        stmt,
        sort,
        {
            "createdAt": AgentSuggestion.created_at,
            "updatedAt": AgentSuggestion.updated_at,
            "status": AgentSuggestion.status,
            "kind": AgentSuggestion.kind,
        },
        AgentSuggestion.created_at,
    )
    rows, total = _paginate_query(session, stmt, params)
    return {
        "items": [_suggestion_dict(row) for row in rows],
        "page": params.page,
        "pageSize": params.page_size,
        "total": total,
    }


def create_suggestion(
    session: Session,
    principal: Principal,
    body: AgentSuggestionCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交智能体建议并生成关联 Approval 待审单（不写正式账务主表）。"""
    permission_service.require(principal, "agent_suggestion:create")
    user = _require_effective_user(session, principal)
    if body.on_behalf_of is not None and body.on_behalf_of != user.id:
        raise APIError(ErrorCode.FORBIDDEN, "不能替其他用户提交建议", status_code=403)
    if body.agent_run_id is not None:
        _load_visible_run(
            session, str(body.agent_run_id), principal, permission_service, owner_only=True
        )

    sug_id = uuid4()
    stored_payload = {
        **body.payload,
        "origin": "agent",
        "kind": body.kind,
        "module": body.module,
    }
    stored_evidence = [
        {**item, "origin": "agent"} if "origin" not in item else dict(item)
        for item in body.evidence
    ]
    payload_data = {
        "agentRunId": str(body.agent_run_id) if body.agent_run_id is not None else None,
        "kind": body.kind,
        "module": body.module,
        "autonomyLevel": body.autonomy_level,
        "confidence": body.confidence,
        "payload": stored_payload,
        "evidence": stored_evidence,
    }

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        deadline = now + timedelta(hours=24)
        sug = AgentSuggestion(
            id=sug_id,
            agent_run_id=body.agent_run_id,
            kind=body.kind,
            module=body.module,
            autonomy_level=body.autonomy_level,
            confidence=body.confidence,
            status="submitted",
            payload_json=stored_payload,
            evidence_json=stored_evidence,
            on_behalf_of=user.id,
            approval_id=None,
            undo_id=None,
            undo_deadline=deadline,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(sug)
        session.flush()

        approval = ApprovalGatewayImpl(session).submit(
            principal=principal,
            entity="AgentSuggestion",
            action="AgentSuggestion.create",
            payload=stored_payload,
            risk_tier="high",
            approval_type="agent_suggestion",
            target_id=str(sug_id),
            effect={
                "action": "AgentSuggestion.execute",
                "suggestionId": str(sug_id),
                "origin": "agent",
                "executed": False,
            },
            request_id=request_id,
        )
        sug.approval_id = approval.approval_id
        session.flush()

        after_snap = {
            "id": str(sug_id),
            "kind": sug.kind,
            "module": sug.module,
            "status": "submitted",
            "origin": "agent",
            "approvalId": str(approval.approval_id),
        }
        return {
            "id": str(sug_id),
            "suggestionId": str(sug_id),
            "approvalId": str(approval.approval_id),
            "approvalState": approval.state,
            "status": "submitted",
            "origin": "agent",
            "undoDeadline": deadline.isoformat(),
            **action_audit(before={"exists": False, "id": str(sug_id)}, after=after_snap),
            "undo": {
                "action": "AgentSuggestion.cancel_draft",
                "payload": {"permission": "agent_suggestion:create"},
            },
            "reverseAction": "AgentSuggestion.cancel_draft",
            "reversePayload": {},
            "reversePermission": "agent_suggestion:create",
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="agent_suggestion:create",
            risk_tier=RiskTier.MEDIUM,
            action="AgentSuggestion.create",
            entity="AgentSuggestion",
            entity_id=sug_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    if "undoId" in dispatched and dispatched["undoId"] is not None:
        sug_row = session.get(AgentSuggestion, sug_id)
        if sug_row is not None and sug_row.undo_id is None:
            sug_row.undo_id = UUID(str(dispatched["undoId"]))
            session.flush()
    return dispatched


def dismiss_suggestion(
    session: Session,
    principal: Principal,
    suggestion_id: str,
    body: ActionReasonInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """忽略建议并更新状态为 dismissed（Critical 档，智能体禁用）。"""
    permission_service.require(principal, "agent_suggestion:read")
    user = _require_effective_user(session, principal)
    parsed = _parse_uuid_or_not_found(suggestion_id)
    row = session.get(AgentSuggestion, parsed)
    if row is None:
        raise not_found()
    if row.on_behalf_of != user.id and not _can_view_all_suggestions(permission_service, principal):
        raise not_found()

    payload_data = {
        "suggestionId": str(row.id),
        "comment": body.comment,
        "reason": body.reason,
        "expectedVersion": body.expected_version,
    }

    def business_action() -> dict[str, Any]:
        if body.expected_version is not None and int(row.version) != body.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "建议记录版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(row.version),
                },
                status_code=409,
            )
        if row.status in {"executed", "undone"}:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "已执行或已撤销的建议不能再忽略",
                status_code=409,
            )
        before_snap = {"id": str(row.id), "status": row.status}
        if row.status != "dismissed":
            row.status = "dismissed"
            row.updated_at = _utc_now()
            row.version = int(row.version) + 1
            session.flush()
        after_snap = {"id": str(row.id), "status": row.status}
        return {
            "id": str(row.id),
            "suggestionId": str(row.id),
            "status": row.status,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="agent_suggestion:read",
            risk_tier=RiskTier.CRITICAL,
            action="AgentSuggestion.dismiss",
            entity="AgentSuggestion",
            entity_id=row.id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


__all__ = [
    "ActionReasonInput",
    "AgentRunCreateInput",
    "AgentSuggestionCreateInput",
    "ChatMessageCreateInput",
    "InitiatorSnapshot",
    "SuggestionStepInput",
    "ThreadCreateInput",
    "cancel_run",
    "create_run",
    "create_suggestion",
    "create_thread",
    "dismiss_suggestion",
    "format_sse_events",
    "get_run",
    "list_run_steps",
    "list_runs",
    "list_suggestions",
    "list_thread_messages",
    "list_threads",
    "record_suggestion_step",
    "send_thread_message",
]
