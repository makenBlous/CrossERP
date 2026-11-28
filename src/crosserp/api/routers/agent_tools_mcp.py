"""P4-01b 智能体工具注册表与外部 HTTP MCP 服务器 JSON API."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Body.
# ruff: noqa: B008, RUF002

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.agent.tools_registry_service import (
    AgentToolCreateBody,
    AgentToolTestBody,
    AgentToolUpdateBody,
    McpServerCreateBody,
    McpServerImportBody,
    create_agent_tool,
    create_mcp_server,
    get_agent_tool,
    import_mcp_server_tools,
    list_agent_tools,
    list_mcp_servers,
    test_agent_tool,
    update_agent_tool,
)
from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.api.schemas import PageParams
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["智能体中心"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


@router.get("/agent/tools")
@api_endpoint(
    entity="AgentTool",
    action="AgentTool.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_tools(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询智能体工具注册表（含内置 5 个 crosserp_* 工具，绝不回显密钥）。"""
    with Session(_engine(request)) as session:
        return list_agent_tools(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/agent/tools", status_code=201)
@api_endpoint(
    entity="AgentTool",
    action="AgentTool.create",
    permission="agent_tool:create",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_agent_tools(
    request: Request,
    body: AgentToolCreateBody,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新增工具（经 ToolRegistryValidator 校验，拦截危险执行工具）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_agent_tool(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/agent/tools/{id}")
@api_endpoint(
    entity="AgentTool",
    action="AgentTool.get",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_tool_detail(
    request: Request,
    id: str,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询工具详情与配置（仅回 configRef，永不返回密文）。"""
    with Session(_engine(request)) as session:
        return get_agent_tool(
            session,
            principal=principal,
            permission_service=permission_service,
            tool_id=id,
        )


@router.patch("/agent/tools/{id}")
@api_endpoint(
    entity="AgentTool",
    action="AgentTool.update",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def patch_agent_tool(
    request: Request,
    id: str,
    body: AgentToolUpdateBody,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """更新工具启停、角色、频率、sideEffect 与自主等级（改名/改模式重过安全校验）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_agent_tool(
            session,
            principal=principal,
            permission_service=permission_service,
            tool_id=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.post("/agent/tools/{id}/test")
@api_endpoint(
    entity="AgentTool",
    action="AgentTool.test",
    permission="agent_tool:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_agent_tool_test(
    request: Request,
    id: str,
    body: AgentToolTestBody = Body(default_factory=AgentToolTestBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """进程内 dry-run 测试工具可用性并更新 last_test_at/last_test_ok。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return test_agent_tool(
            session,
            principal=principal,
            permission_service=permission_service,
            tool_id=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/agent/mcp-servers")
@api_endpoint(
    entity="McpServer",
    action="McpServer.list",
    permission="agent_tool:read",
    risk_tier="none",
    idempotency="none",
)
def get_agent_mcp_servers(
    request: Request,
    params: PageParams = Depends(),
    q: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """分页查询外部 HTTP MCP 服务器（仅回 hasAuth/maskedAuth，永不回显明文或密文）。"""
    with Session(_engine(request)) as session:
        return list_mcp_servers(
            session,
            principal=principal,
            permission_service=permission_service,
            page=params.page,
            page_size=params.page_size,
            q=q,
            sort=sort,
        )


@router.post("/agent/mcp-servers", status_code=201)
@api_endpoint(
    entity="McpServer",
    action="McpServer.create",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_agent_mcp_servers(
    request: Request,
    body: McpServerCreateBody,
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """登记外部 HTTP MCP 服务器（强制拒绝 stdio、AEAD 加密认证凭据、默认停用）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return create_mcp_server(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.post("/agent/mcp-servers/{id}/import")
@api_endpoint(
    entity="McpServer",
    action="McpServer.import",
    permission="agent_tool:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_agent_mcp_server_import(
    request: Request,
    id: str,
    body: McpServerImportBody = Body(default_factory=McpServerImportBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """发现并导入 MCP 工具（逐个过 ToolRegistryValidator 校验，导入工具默认停用）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return import_mcp_server_tools(
            session,
            principal=principal,
            permission_service=permission_service,
            server_id=id,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


__all__ = ["router"]
