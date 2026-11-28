# Stage 8（P4-BACKEND）全域实施路线规划（PLAN）

- **状态：** 已完成（Stage 8A P4-01 与 Stage 8B P4-02/03 及包级安全/矩阵/三路径关账已全部交付；MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验）
- **依据：** [MASTER_PLAN.md](../MASTER_PLAN.md)、[SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)（§5.20–§5.22、§8.1、§9.6、§10）、[09 P4 DeerFlow SDK Worker 探针实测报告](../../design/09-P4-DeerFlow-SDK-Worker探针实测报告.md)、[OpenAPI 草案](../../design/08/openapi-draft.yaml)、[实体目录](../../design/08/ontology-entities.yaml)。
- **工程规则：** [rules.md](../rules.md)、[acceptance.md](../acceptance.md)、[任务总览](../README.md)。

## 1. 阶段总账与双微批次并发路线

Stage 8（`P4-BACKEND`）共计 **102 个新增 `/api/v1` 接口**（外加 P0 `agent_undo.py` 已实现的 `GET /api/v1/agent/daily-summary` 与 `POST /api/v1/agent/suggestions/{id}/undo`，合计 104 个 P4 路径操作，将全站 `/api/v1` 从 **`356` 推进至 `458`**），按 4 窗口滑动并发池拆分为 2 个微批次交付：

| 微批次 | 包含模块与单功能卡 | 接口数 | 迁移号 | 关键共用依赖与编排策略 |
|---|---|---|---|---|
| **Stage 8A（P4-01 智能体中心，54 新接口，`356 → 410`）** | [P4-01a-gov-model](P4-01a-gov-model.md) (15) + [P4-01b-tools-mcp](P4-01b-tools-mcp.md) (8) + [P4-01c-threads-runs-suggestions](P4-01c-threads-runs-suggestions.md) (13) + [P4-01d-ops-eval-usage](P4-01d-ops-eval-usage.md) (18) | 54 | `0063_p4_agent_core`（`146 → 159` 表） | **先串行底座 `S8A-0`**：`delegation` 5 列扩展 + 13 张核心表、授权更新、`agent/crypto.py`（AEAD 密钥环）、`agent/guard.py`（词边界白名单 + 实时作废委托中间件）、`agent/worker_adapter.py`（`AgentRuntimeAdapter` 协议与 `DeterministicWorkerAdapter`）、`AgentSuggestion`/`AgentRun` 撤销联动、`tests/agent/fake_openai_sse.py`；**后同步齐发底座审查 + 4 个正交窗口** |
| **Stage 8B（P4-02 知识库 + P4-03 集成 + P4 包级关账，48 新接口，`410 → 458`）** | [P4-02a-kb-core](P4-02a-kb-core.md) (16) + [P4-02b-kb-compile-onboarding](P4-02b-kb-compile-onboarding.md) (19) + [P4-03a-integrations](P4-03a-integrations.md) (13) + 安全/三路径/458矩阵关账 | 48 | `0064_p4_kb_integrations` | **先串行底座 `S8B-0`**：15 张 KB/Onboarding/Integrations 表、授权隔离、P4-02/03 8 个中风险撤销处理器、`kb/acl.py` 共享权限隔离器；**后 4 窗口滑动并发交付并补位 458 全站角色矩阵** |

## 2. Spike 锁定技术决策落地要点

1. **运行时协议解耦（`worker_adapter.py`）**：提供 `AgentRuntimeAdapter` 统一协议；进程内默认 `DeterministicWorkerAdapter` 可通过 OpenAI SSE 协议对接隔离端口 `FakeOpenAISSE` 桩或外部配置模型，5 个 `crosserp_*` 进程内工具一律经 `CrossErpGuardMiddleware` + `ActionDispatcher` 执行；`DeerFlowSdkAdapter` 延迟导入不污染主 `.venv`。
2. **零代码执行与防误杀（`guard.py`）**：对工具名称与描述做驼峰+非字母数字**词边界分词**拦截 `bash`/`shell`/`exec`/`subprocess`/`sandbox`/`filesystem`/`docker`/`code_exec`（`crosserp_execute` 分词合法放行），仅允许 `in_process` / `http` MCP，严禁 `stdio` MCP；子智能体类型仅限 `general-purpose`，权限按交集收窄（超集抛 `DELEGATION_SCOPE_EXCEEDED`）。
3. **通行证实时失效（`Delegation`）**：补齐 `thread_id`、`permissions_epoch`、`max_autonomy`、`last_seen_at`、`updated_at` 列；每次调用前零缓存回查 `AppSetting("ai_mode")`、`UserSession`、`AppUser.permission_version` 与 `Delegation.status`。
4. **密钥 AEAD 加密与零回显（`crypto.py`）**：采用 `AES-256-GCM` 多版本密钥环 + `AAD` 绑定，API 拒收 `***` 掩码误提交、读取永不回显明文/密文、审计日志脱敏、`grant_pg.sql`/`grant_mysql.sql` 禁止 `crosserp_agent` 读取 4 张密文表（`model_config`、`agent_tool_reg`、`mcp_server`、`platform_auth`、`ledger_target_config`）。
5. **红线零容忍**：零 `float(...)`、三库可移植 DDL、`check_merge_guard.py` 0 未豁免命中、隔离 SQLite 迁移往返 + MySQL 8.4 按 D4 路径 B 探测挂账。
