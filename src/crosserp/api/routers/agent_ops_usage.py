"""Stage 8A 智能体后台任务、提示词、评测、用量预算、票据收件箱、提醒与可信度 18 接口 JSON API."""

# ruff: noqa: B008, RUF001, RUF002

from __future__ import annotations

import json
from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from pydantic import ValidationError
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile as StarletteUploadFile

from crosserp.agent.ops_usage_service import (
    AgentAlertAckInput,
    AgentBudgetUpdateInput,
    AgentInboxJsonInput,
    AgentTaskCreateInput,
    AgentTaskUpdateInput,
    EvalRunCreateInput,
    PromptVersionCreateInput,
    ack_agent_alert,
    create_agent_task,
    create_eval_run,
    create_inbox_from_json,
    create_inbox_from_upload,
    create_prompt_version,
    get_agent_task,
    get_agent_trust,
    get_usage_call_detail,
    get_usage_summary,
    list_agent_alerts,
    list_agent_tasks,
    list_eval_cases,
    list_eval_runs,
    list_inbox_items,
    list_prompt_versions,
    list_usage_calls,
    update_agent_budget,
    update_agent_task,
)
from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["智能体中心"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


@router.get("/agent/tasks")
@api_endpoint(
    entity="AgentTask",
    action="AgentTask.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_tasks(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """定时/后台任务分页列表."""
    with Session(_engine(request)) as session:
        return list_agent_tasks(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/agent/tasks", status_code=201)
@api_endpoint(
    entity="AgentTask",
    action="AgentTask.create",
    permission="agent_tool:create",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_agent_tasks(
    request: Request,
    body: AgentTaskCreateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建定时任务（指定委托人）."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_agent_task(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/agent/tasks/{id}")
@api_endpoint(
    entity="AgentTask",
    action="AgentTask.get",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_tasks_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """任务详情."""
    with Session(_engine(request)) as session:
        return get_agent_task(
            session,
            principal=principal,
            permission_service=permission_service,
            task_id_raw=id,
        )


@router.patch("/agent/tasks/{id}")
@api_endpoint(
    entity="AgentTask",
    action="AgentTask.update",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def patch_agent_tasks_by_id(
    request: Request,
    id: str = Path(...),
    body: AgentTaskUpdateInput = Body(default_factory=AgentTaskUpdateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """启停/修改任务."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_agent_task(
            session,
            principal=principal,
            permission_service=permission_service,
            task_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/agent/prompts")
@api_endpoint(
    entity="PromptVersion",
    action="PromptVersion.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_prompts(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """提示词版本列表."""
    with Session(_engine(request)) as session:
        return list_prompt_versions(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/agent/prompts", status_code=201)
@api_endpoint(
    entity="PromptVersion",
    action="PromptVersion.create",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_agent_prompts(
    request: Request,
    body: PromptVersionCreateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建提示词版本."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_prompt_version(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/agent/evals")
@api_endpoint(
    entity="EvalRun",
    action="EvalRun.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_evals(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """评测运行列表."""
    with Session(_engine(request)) as session:
        return list_eval_runs(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/agent/evals", status_code=201)
@api_endpoint(
    entity="EvalRun",
    action="EvalRun.create",
    permission="agent_tool:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_agent_evals(
    request: Request,
    body: EvalRunCreateInput = Body(default_factory=EvalRunCreateInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """发起确定性离线评测."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_eval_run(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/agent/evals/{id}/cases")
@api_endpoint(
    entity="EvalRun",
    action="EvalRun.read_cases",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_evals_by_id_cases(
    request: Request,
    id: str = Path(...),
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """评测用例结果分页列表."""
    with Session(_engine(request)) as session:
        return list_eval_cases(
            session,
            principal=principal,
            permission_service=permission_service,
            eval_id_raw=id,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/agent/usage/calls")
@api_endpoint(
    entity="LlmCall",
    action="LlmCall.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_usage_calls(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """LLM 调用记录列表（严格脱敏）."""
    with Session(_engine(request)) as session:
        return list_usage_calls(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/agent/usage/calls/{id}")
@api_endpoint(
    entity="LlmCall",
    action="LlmCall.get",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_usage_calls_by_id(
    request: Request,
    id: str = Path(...),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """LLM 调用详情（敏感读取在同一事务写入审计日志）."""
    with Session(_engine(request)) as session, session.begin():
        return get_usage_call_detail(
            session,
            principal=principal,
            permission_service=permission_service,
            call_id_raw=id,
            request_id=request.state.request_id,
        )


@router.get("/agent/usage/summary")
@api_endpoint(
    entity="LlmUsage",
    action="LlmUsage.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_usage_summary(
    request: Request,
    period: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """用量与预算汇总."""
    with Session(_engine(request)) as session:
        return get_usage_summary(
            session,
            principal=principal,
            permission_service=permission_service,
            period=period,
        )


@router.put("/agent/budgets")
@api_endpoint(
    entity="AgentBudget",
    action="AgentBudget.update",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_agent_budgets(
    request: Request,
    body: AgentBudgetUpdateInput = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """设置 LLM 预算与告警阈值."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_agent_budget(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/agent/inbox")
@api_endpoint(
    entity="AgentInbox",
    action="AgentInbox.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_inbox(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """票据收件箱列表."""
    with Session(_engine(request)) as session:
        return list_inbox_items(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/agent/inbox")
@api_endpoint(
    entity="AgentInbox",
    action="AgentInbox.create",
    permission="agent_tool:read",
    risk_tier="low",
    idempotency="dispatcher",
)
async def post_agent_inbox(
    request: Request,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """上传票据或提交 JSON，生成结构化票据草稿（不直接改账）."""
    _write_guard(request, principal, csrf)
    content_type_header = request.headers.get("content-type")
    content_type_folded = content_type_header.casefold() if content_type_header is not None else ""
    tool_call_id = request.headers.get("X-Tool-Call-ID")

    if "multipart/form-data" in content_type_folded:
        form_data = await request.form()
        if "file" not in form_data:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "multipart 请求必须包含 file 字段",
                details={"field": "file"},
                status_code=422,
            )
        raw_uploaded = form_data["file"]
        if isinstance(raw_uploaded, StarletteUploadFile):
            uploaded = raw_uploaded
        else:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "file 必须是上传文件",
                details={"field": "file"},
                status_code=422,
            )
        meta_text: str | None
        if "meta" in form_data:
            raw_meta = form_data["meta"]
            if isinstance(raw_meta, StarletteUploadFile):
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    "meta 字段必须是字符串",
                    details={"field": "meta"},
                    status_code=422,
                )
            meta_text = str(raw_meta)
        else:
            meta_text = None

        filename = uploaded.filename
        if filename is None:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "文件名不能为空",
                details={"field": "file"},
                status_code=422,
            )
        content = await uploaded.read()
        with Session(_engine(request)) as session, session.begin():
            return create_inbox_from_upload(
                session,
                principal=principal,
                permission_service=permission_service,
                filename=filename,
                content_type=uploaded.content_type,
                content=content,
                meta_raw=meta_text,
                file_storage=request.app.state.file_storage,
                idempotency_key=idempotency_key,
                request_id=request.state.request_id,
                tool_call_id=tool_call_id,
            )

    raw_bytes = await request.body()
    if not raw_bytes.strip():
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "请求体不能为空，请提供 JSON 或 multipart/form-data 文件",
            status_code=422,
        )
    try:
        loaded_json = json.loads(raw_bytes)
    except json.JSONDecodeError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "请求体不是合法 JSON",
            status_code=422,
        ) from exc
    if type(loaded_json) is not dict:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "JSON 请求体必须是对象",
            status_code=422,
        )
    try:
        parsed_body = AgentInboxJsonInput.model_validate(loaded_json)
    except ValidationError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "票据草稿入参校验失败",
            details={"errors": str(exc)},
            status_code=422,
        ) from exc

    with Session(_engine(request)) as session, session.begin():
        return create_inbox_from_json(
            session,
            principal=principal,
            permission_service=permission_service,
            body=parsed_body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=tool_call_id,
        )


@router.get("/agent/alerts")
@api_endpoint(
    entity="AgentAlert",
    action="AgentAlert.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_alerts(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """主动提醒/预算告警列表."""
    with Session(_engine(request)) as session:
        return list_agent_alerts(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/agent/alerts/{id}/ack")
@api_endpoint(
    entity="AgentAlert",
    action="AgentAlert.ack",
    permission="agent_tool:read",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_agent_alerts_by_id_ack(
    request: Request,
    id: str = Path(...),
    body: AgentAlertAckInput = Body(default_factory=AgentAlertAckInput),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """确认提醒/告警."""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return ack_agent_alert(
            session,
            principal=principal,
            permission_service=permission_service,
            alert_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/agent/trust")
@api_endpoint(
    entity="AgentTrust",
    action="AgentTrust.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_trust_summary(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """可信度看板（采纳率、撤销率、评测分）."""
    with Session(_engine(request)) as session:
        return get_agent_trust(
            session,
            principal=principal,
            permission_service=permission_service,
        )


__all__ = ["router"]
