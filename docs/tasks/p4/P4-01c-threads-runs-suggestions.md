# P4-01c — 会话、流式问答、运行步骤与建议闭环（13 接口）

- **所属功能包：** [P4-01-agent](P4-01-agent.md) | [Stage 8 总览](PLAN.md)
- **状态：** 进行中（Stage 8A 窗口 3）
- **写集：** `src/crosserp/agent/conversation_service.py`、`src/crosserp/api/routers/agent_conversations.py`、`tests/api/test_p4_agent_conversations.py`

## 接口清单（13 个）

1. `GET /api/v1/agent/threads`（`AgentThread.list`, `agent_tool:read`, `none`）
2. `POST /api/v1/agent/threads`（`AgentThread.create`, `system:read`, `none`）
3. `GET /api/v1/agent/threads/{id}/messages`（`AgentThread.read_messages`, `agent_tool:read`, `none`）
4. `POST /api/v1/agent/threads/{id}/messages`（`AgentThread.messages`, `system:read`, `none`）
5. `GET /api/v1/agent/runs`（`AgentRun.list`, `agent_tool:read`, `none`）
6. `POST /api/v1/agent/runs`（`AgentRun.create`, `system:read`, `none`）
7. `GET /api/v1/agent/runs/{id}`（`AgentRun.get`, `agent_tool:read`, `none`）
8. `GET /api/v1/agent/runs/{id}/steps`（`AgentRun.read_steps`, `agent_tool:read`, `none`）
9. `POST /api/v1/agent/runs/{id}/suggestion-step`（`AgentRun.suggestion_step`, `system:read`, `medium`）
10. `POST /api/v1/agent/runs/{id}/cancel`（`AgentRun.cancel`, `authenticated`, `critical`）
11. `GET /api/v1/agent/suggestions`（`AgentSuggestion.list`, `agent_suggestion:read`, `none`）
12. `POST /api/v1/agent/suggestions`（`AgentSuggestion.create`, `agent_suggestion:create`, `medium`）
13. `POST /api/v1/agent/suggestions/{id}/dismiss`（`AgentSuggestion.dismiss`, `agent_suggestion:read`, `critical`）

## 逐条验收标准

1. 会话线程严格按 `principal.effective_user_id` 隔离，跨人读写返 `404`。
2. `POST /agent/threads/{id}/messages` 与 `POST /agent/runs` 校验 `initiator.userId`（不一致返 `409 AI_INITIATOR_MISMATCH`），关闭 AI 时返 `409 AI_MODE_OFF`；正常时自动签发/静默续期 `Delegation` 并执行 `AgentRuntimeAdapter`（支持 `FakeOpenAISSE` SSE 流式与 `tool_calls` 两轮闭环），落库 `AgentRunStep` 与 `AgentCheckpoint`。
3. `POST /agent/runs/{id}/suggestion-step` 与 `POST /agent/suggestions` 经 `ActionDispatcher` 执行（`medium` 24h 可撤销、自动写每日摘要，可配合 `POST /agent/suggestions/{id}/undo` 撤销）；`AgentSuggestion.create` 生成 `origin=agent` 建议，涉审批动作只建草稿/审批单不直接写账。
