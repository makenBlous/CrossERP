# 智能体中心与委托通行证（P4-01-agent 功能包）

- **旧任务卡：** [backend-phases.md P4-01](../_archive/backend-phases.md)（已归档）；仓库外无
- **状态：** 已完成（已合入并完成隔离 SQLite 包级关账；MySQL 8.4 按 D4 路径 B 挂账）
- **设计依据：** [08 v4](../../design/08-后端模块与API设计.md) 第 8.1 节分期；[实体目录](../../design/08/ontology-entities.yaml)、[OpenAPI 草案](../../design/08/openapi-draft.yaml)
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)

## 方向与业务价值

在独立 Agent worker 进程和独立 Python 环境中运行 DeerFlow SDK；主、子智能体继承登录人权限，通行证自动签发、续期和作废。

## 范围

`agent`；路径前缀 `/agent/assistants`、`/agent/conversations`、`/agent/suggestions`、`/agent/tools`、`/agent/model-config`、`/agent/delegations`（仅管理员审计读取）。禁止 bash、沙箱和 Docker 代码执行。 依据 08 v4 第 5.22 节（agent，55 个）、第 10 节。

## 涉及实体

`Agent`、`AgentConversation`、`AgentSuggestion`、`RegisteredFunction`、`Delegation`、`ModelConfig`、`LlmCall`。

## 权限与 AI 风险

只读工具 `none`；建议、收件箱确认等 `medium`/`low`（中风险不限次数、可撤销、只进每日摘要）；工具、任务、模型配置等治理写操作 `critical`；改账动作按 `high`/`critical` 仅到起草/待审。

## 依赖

P0-02、P0-03、P3-01；`P4-00-SPIKE`（Stage 7）已完成环境、安全守卫、`AES-256-GCM`、`FakeOpenAISSE` 与原生三库通用 Checkpoint 实测定案，详见 [09 P4 DeerFlow SDK Worker 探针实测报告](../../design/09-P4-DeerFlow-SDK-Worker探针实测报告.md)。

## 功能拆分（每个功能一个文件、一个工作树）

按 08 v4 第 5.22 节与第 10 节及 [09 探针实测报告](../../design/09-P4-DeerFlow-SDK-Worker探针实测报告.md) 拆分为底座 `S8A-0` 与 4 个并发单功能文件：

- 串行底座 `S8A-0`（[PLAN](PLAN.md)）：`delegation` 5 列扩展 + 13 张核心表（迁移 `0063_p4_agent_core`）、`agent/crypto.py`（`AES-256-GCM` 密钥环）、`agent/guard.py`（词边界白名单 + 实时作废委托中间件）、`agent/worker_adapter.py`（`AgentRuntimeAdapter` + `DeterministicWorkerAdapter`）与 `FakeOpenAISSE` 测试桩。
- [P4-01a 智能体治理与模型密钥（15 接口）](P4-01a-gov-model.md)
- [P4-01b 工具注册表与外部 MCP 服务器（8 接口）](P4-01b-tools-mcp.md)
- [P4-01c 会话、流式问答、运行步骤与建议（13 接口）](P4-01c-threads-runs-suggestions.md)
- [P4-01d 后台任务、提示词、评测、用量与提醒（18 接口）](P4-01d-ops-eval-usage.md)

*(注：另含 P0 `agent_undo.py` 已实现的 `GET /agent/daily-summary` 与 `POST /agent/suggestions/{id}/undo`，合计覆盖 `/agent/*` 全 56 个操作。)*

## 包级验收标准（全部功能合入后逐条验证）

1. `uv run pytest tests/agent tests/guard tests/integration -q` 通过。
2. 权限变化/登出/切换账号立即使旧通行证失效，下次消息静默续签。
3. 子智能体不可扩权；关闭 AI 时所有工具停止。
4. API Key 加密存储、不回显、不进日志。
5. 包内每个功能文件的验收标准全部通过，且各自的独立验收报告结论为"通过"。
6. 同一动作三路径一致：网页、主/子智能体（带委托通行证）、导入投射的成功结果、拒绝原因和审计字段一致（08 第 8.1 节）。
7. 21 角色 × AI 开/关 的真实接口回归通过（08 第 8.1 节）。
8. 迁移往返：MySQL 8.4 与 SQLite 都 `upgrade head → downgrade base → upgrade head`，单一 head。
9. 不删除已有测试；安全断言无放松（check_merge_guard 对包内全部合并提交 0 未豁免命中）。
10. mock 点击与 OpenAPI 契约一致；前端默认 mock 模式回归不变；密钥扫描无命中。

## 进度

未开工。

## 待定 / 需拍板

月度 LLM 预算上限（08 第 12.2 节第 3 条）真实使用前需核实；技术架构（`AgentRuntimeAdapter` 双实现、独立 `worker-venv`、`ToolRegistryValidator`、`CrossErpGuardMiddleware`、`cryptography` `AES-256-GCM`、原生 SQLAlchemy Checkpoint）已由 [09 探针报告](../../design/09-P4-DeerFlow-SDK-Worker探针实测报告.md) 锁定，等待进入 Stage 8 拆卡。
