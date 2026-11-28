"""P4 智能体治理与模型设置 15 接口 JSON API 路由."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body.
# ruff: noqa: B008, RUF002

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.agent.governance_service import (
    AgentDefinitionCreateBody,
    AgentDefinitionToolsBody,
    AgentDefinitionUpdateBody,
    AgentModeUpdateBody,
    AutonomyPolicyUpdateBody,
    ModelConfigTestBody,
    ModelConfigUpdateBody,
    ScopeNarrowingUpdateBody,
    create_agent_definition,
    get_agent_definition,
    get_agent_mode,
    get_model_config,
    list_agent_definitions,
    list_autonomy_policies,
    list_delegations,
    list_scope_narrowing,
    set_agent_definition_tools,
    test_model_config,
    update_agent_definition,
    update_agent_mode,
    update_autonomy_policy,
    update_model_config,
    update_scope_narrowing,
)
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["智能体中心"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


@router.get("/agent/mode")
@api_endpoint(
    entity="AgentMode",
    action="AgentMode.list",
    permission="authenticated",
    risk_tier="none",
    idempotency="none",
)
def get_agent_mode_route(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询 AI 运行状态（normal/degraded/off）。"""
    with Session(_engine(request)) as session:
        return get_agent_mode(
            session,
            principal=principal,
            permission_service=permission_service,
        )


@router.put("/agent/mode")
@api_endpoint(
    entity="AgentMode",
    action="AgentMode.update",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_agent_mode_route(
    request: Request,
    body: AgentModeUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """切换 AI 总开关（设 off 撤销全部活跃委托；恢复 normal 只允许真人）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_agent_mode(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/agent/model-config")
@api_endpoint(
    entity="ModelConfig",
    action="ModelConfig.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_model_config_route(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """获取模型配置（永不回显 apiKey 明文或密文）。"""
    with Session(_engine(request)) as session:
        return get_model_config(
            session,
            principal=principal,
            permission_service=permission_service,
        )


@router.put("/agent/model-config")
@api_endpoint(
    entity="ModelConfig",
    action="ModelConfig.update",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_agent_model_config_route(
    request: Request,
    body: ModelConfigUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """保存模型设置（AEAD 加密存储 apiKey 并彻底脱敏审计日志）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_model_config(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.post("/agent/model-config/test")
@api_endpoint(
    entity="ModelConfig",
    action="ModelConfig.test",
    permission="agent_tool:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_agent_model_config_test_route(
    request: Request,
    body: ModelConfigTestBody = Body(default_factory=ModelConfigTestBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """测试模型连通性（在线端点发最小探测，离线模式做确定性自检）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return test_model_config(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/agent/delegations")
@api_endpoint(
    entity="Delegation",
    action="Delegation.list",
    permission="audit_log:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_delegations_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询委托通行证记录。"""
    with Session(_engine(request)) as session:
        return list_delegations(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.get("/agent/autonomy-policies")
@api_endpoint(
    entity="AutonomyPolicy",
    action="AutonomyPolicy.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_autonomy_policies_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询自主等级策略。"""
    with Session(_engine(request)) as session:
        return list_autonomy_policies(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.patch("/agent/autonomy-policies/{id}")
@api_endpoint(
    entity="AutonomyPolicy",
    action="AutonomyPolicy.update",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def patch_agent_autonomy_policy_route(
    request: Request,
    id: str,
    body: AutonomyPolicyUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """调整自主等级策略（configuredLevel 不得高于 hardCapLevel）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_autonomy_policy(
            session,
            principal=principal,
            permission_service=permission_service,
            policy_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/agent/scope-narrowing")
@api_endpoint(
    entity="ScopeNarrowing",
    action="ScopeNarrowing.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_scope_narrowing_route(
    request: Request,
    agent_id: str | None = Query(default=None, alias="agentId"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询智能体店铺与仓库范围收窄配置。"""
    with Session(_engine(request)) as session:
        return list_scope_narrowing(
            session,
            principal=principal,
            permission_service=permission_service,
            agent_id=agent_id,
        )


@router.put("/agent/scope-narrowing")
@api_endpoint(
    entity="ScopeNarrowing",
    action="ScopeNarrowing.update",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_agent_scope_narrowing_route(
    request: Request,
    body: ScopeNarrowingUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """按 agentId 替换智能体店铺与仓库范围收窄规则。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_scope_narrowing(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/agent/definitions")
@api_endpoint(
    entity="AgentDefinition",
    action="AgentDefinition.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_definitions_route(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询智能体档案列表。"""
    with Session(_engine(request)) as session:
        return list_agent_definitions(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/agent/definitions", status_code=201)
@api_endpoint(
    entity="AgentDefinition",
    action="AgentDefinition.create",
    permission="agent_tool:create",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_agent_definitions_route(
    request: Request,
    body: AgentDefinitionCreateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新建智能体档案。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_agent_definition(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/agent/definitions/{id}")
@api_endpoint(
    entity="AgentDefinition",
    action="AgentDefinition.get",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_definition_by_id_route(
    request: Request,
    id: str,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询单个智能体档案详情。"""
    with Session(_engine(request)) as session:
        return get_agent_definition(
            session,
            principal=principal,
            permission_service=permission_service,
            definition_id_raw=id,
        )


@router.patch("/agent/definitions/{id}")
@api_endpoint(
    entity="AgentDefinition",
    action="AgentDefinition.update",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def patch_agent_definition_by_id_route(
    request: Request,
    id: str,
    body: AgentDefinitionUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """修改智能体档案。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_agent_definition(
            session,
            principal=principal,
            permission_service=permission_service,
            definition_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.put("/agent/definitions/{id}/tools")
@api_endpoint(
    entity="AgentDefinition",
    action="AgentDefinition.set_tools",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_agent_definition_tools_route(
    request: Request,
    id: str,
    body: AgentDefinitionToolsBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """设置智能体可用工具列表。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return set_agent_definition_tools(
            session,
            principal=principal,
            permission_service=permission_service,
            definition_id_raw=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


__all__ = ["router"]
