# P4-01a — 智能体治理、模型密钥、委托审计、范围收窄与定义（15 接口）

- **所属功能包：** [P4-01-agent](P4-01-agent.md) | [Stage 8 总览](PLAN.md)
- **状态：** 进行中（Stage 8A 窗口 1）
- **写集：** `src/crosserp/agent/governance_service.py`、`src/crosserp/api/routers/agent_governance.py`、`tests/api/test_p4_agent_governance.py`

## 接口清单（15 个）

1. `GET /api/v1/agent/mode`（`AgentMode.list`, `authenticated`, `none`）
2. `PUT /api/v1/agent/mode`（`AgentMode.update`, `agent_tool:write`, `critical`）
3. `GET /api/v1/agent/model-config`（`ModelConfig.list`, `agent_tool:read`, `none`）
4. `PUT /api/v1/agent/model-config`（`ModelConfig.update`, `agent_tool:write`, `critical`）
5. `POST /api/v1/agent/model-config/test`（`ModelConfig.test`, `agent_tool:write`, `low`）
6. `GET /api/v1/agent/delegations`（`Delegation.list`, `audit_log:read`, `none`）
7. `GET /api/v1/agent/autonomy-policies`（`AutonomyPolicy.list`, `agent_tool:read`, `none`）
8. `PATCH /api/v1/agent/autonomy-policies/{id}`（`AutonomyPolicy.update`, `agent_tool:write`, `critical`）
9. `GET /api/v1/agent/scope-narrowing`（`ScopeNarrowing.list`, `agent_tool:read`, `none`）
10. `PUT /api/v1/agent/scope-narrowing`（`ScopeNarrowing.update`, `agent_tool:write`, `critical`）
11. `GET /api/v1/agent/definitions`（`AgentDefinition.list`, `agent_tool:read`, `none`）
12. `POST /api/v1/agent/definitions`（`AgentDefinition.create`, `agent_tool:create`, `critical`）
13. `GET /api/v1/agent/definitions/{id}`（`AgentDefinition.get`, `agent_tool:read`, `none`）
14. `PATCH /api/v1/agent/definitions/{id}`（`AgentDefinition.update`, `agent_tool:write`, `critical`）
15. `PUT /api/v1/agent/definitions/{id}/tools`（`AgentDefinition.set_tools`, `agent_tool:write`, `critical`）

## 逐条验收标准

1. `PUT /agent/mode` 设为 `off` 时立即作废全部活跃 `Delegation`，恢复为 `normal` 仅允许真人操作（Agent 返回 `403 AI_AUTONOMY_CAPPED`）。
2. `PUT /agent/model-config` 通过 `AES-256-GCM` 加密保存 `apiKey`，拒绝 `****` 掩码字符串、强制乐观锁 `expectedRevision`；`GET /agent/model-config` 仅返回 `hasApiKey` 与 `maskedApiKey`，绝不回显明文与密文；`POST /agent/model-config/test` 对接 `FakeOpenAISSE` 探测通过。
3. `PATCH /agent/autonomy-policies/{id}` 严格受服务端 `hard_cap_level` 封顶（`critical` 动作仅 `L0`）。
4. `PUT /agent/scope-narrowing` 更新 `AgentStoreScope`/`AgentWarehouseScope`，`POST /agent/definitions` 仅允许 `general-purpose` 角色定义。
