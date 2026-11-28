# P4-01b — 工具注册表与外部 MCP 服务器（8 接口）

- **所属功能包：** [P4-01-agent](P4-01-agent.md) | [Stage 8 总览](PLAN.md)
- **状态：** 进行中（Stage 8A 窗口 2）
- **写集：** `src/crosserp/agent/tools_registry_service.py`、`src/crosserp/api/routers/agent_tools_mcp.py`、`tests/api/test_p4_agent_tools_mcp.py`

## 接口清单（8 个）

1. `GET /api/v1/agent/tools`（`AgentTool.list`, `agent_tool:read`, `none`）
2. `POST /api/v1/agent/tools`（`AgentTool.create`, `agent_tool:create`, `critical`）
3. `GET /api/v1/agent/tools/{id}`（`AgentTool.get`, `agent_tool:read`, `none`）
4. `PATCH /api/v1/agent/tools/{id}`（`AgentTool.update`, `agent_tool:write`, `critical`）
5. `POST /api/v1/agent/tools/{id}/test`（`AgentTool.test`, `agent_tool:write`, `low`）
6. `GET /api/v1/agent/mcp-servers`（`McpServer.list`, `agent_tool:read`, `none`）
7. `POST /api/v1/agent/mcp-servers`（`McpServer.create`, `agent_tool:write`, `critical`）
8. `POST /api/v1/agent/mcp-servers/{id}/import`（`McpServer.import`, `agent_tool:write`, `critical`）

## 逐条验收标准

1. `GET /agent/tools` 返回内置 5 个进程内 `crosserp_*` 工具及自定义注册工具；`crosserp_execute` 可正常通过 `ToolRegistryValidator` 词边界校验。
2. 注册或导入含 `bash`/`shell`/`sandbox`/`docker`/`subprocess`/`filesystem`/`code_exec` 或 `execution_mode != "in_process"`（非 HTTP MCP）的工具一律返回 `422`。
3. `POST /agent/mcp-servers` 严格拒绝 `stdio` 传输并加密存储认证凭据且永不回显；导入的工具默认 `enabled=false` 需管理员显式启用。
