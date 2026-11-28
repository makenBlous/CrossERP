# P4-01d — 后台任务、提示词、评测、用量预算、收件箱、提醒与可信度（18 接口）

- **所属功能包：** [P4-01-agent](P4-01-agent.md) | [Stage 8 总览](PLAN.md)
- **状态：** 进行中（Stage 8A 窗口 4）
- **写集：** `src/crosserp/agent/ops_usage_service.py`、`src/crosserp/api/routers/agent_ops_usage.py`、`tests/api/test_p4_agent_ops_usage.py`

## 接口清单（18 个）

1. `GET /api/v1/agent/tasks`（`AgentTask.list`, `agent_tool:read`, `none`）
2. `POST /api/v1/agent/tasks`（`AgentTask.create`, `agent_tool:create`, `critical`）
3. `GET /api/v1/agent/tasks/{id}`（`AgentTask.get`, `agent_tool:read`, `none`）
4. `PATCH /api/v1/agent/tasks/{id}`（`AgentTask.update`, `agent_tool:write`, `critical`）
5. `GET /api/v1/agent/prompts`（`PromptVersion.list`, `agent_tool:read`, `none`）
6. `POST /api/v1/agent/prompts`（`PromptVersion.create`, `agent_tool:write`, `critical`）
7. `GET /api/v1/agent/evals`（`EvalRun.list`, `agent_tool:read`, `none`）
8. `POST /api/v1/agent/evals`（`EvalRun.create`, `agent_tool:write`, `low`）
9. `GET /api/v1/agent/evals/{id}/cases`（`EvalRun.read_cases`, `agent_tool:read`, `none`）
10. `GET /api/v1/agent/usage/calls`（`LlmCall.list`, `agent_tool:read`, `none`）
11. `GET /api/v1/agent/usage/calls/{id}`（`LlmCall.get`, `agent_tool:read`, `none` — 敏感读记审计）
12. `GET /api/v1/agent/usage/summary`（`LlmUsage.list`, `agent_tool:read`, `none`）
13. `PUT /api/v1/agent/budgets`（`AgentBudget.update`, `agent_tool:write`, `critical`）
14. `GET /api/v1/agent/inbox`（`AgentInbox.list`, `agent_tool:read`, `none`）
15. `POST /api/v1/agent/inbox`（`AgentInbox.create`, `agent_tool:read`, `low`）
16. `GET /api/v1/agent/alerts`（`AgentAlert.list`, `agent_tool:read`, `none`）
17. `POST /api/v1/agent/alerts/{id}/ack`（`AgentAlert.ack`, `agent_tool:read`, `low`）
18. `GET /api/v1/agent/trust`（`AgentTrust.list`, `agent_tool:read`, `none`）

## 逐条验收标准

1. `GET /agent/usage/calls/{id}` 触发敏感读审计（写入 `AuditLog`）。
2. `PUT /agent/budgets` 与 `GET /agent/usage/summary` 全程使用 `Decimal` / `Money4`（万分位整数），严禁 `float`。
3. 复用既有 `PromptVersion`、`EvalRun`、`LlmCall`、`LlmBudget`、`LlmAlert` ORM 模型而不新建重复表。
