# Stage 9（`FE-P4` 前端智能体中心、知识库与平台集成切换）实施子计划

- **状态：** 已完成（Task S9-0～S9-5 全部交付且 `18125/18126/18127` 隔离 `mock / real` 双跑验收全绿；MySQL 8.4 按 D4 路径 B 挂账）
- **基线提交：** `main @ f338328`（全库 **174 张业务表**、单链头 `0064_p4_kb_integrations`、后端累计 **458 个 `/api/v1` 接口** = P0+P1 155 + P2 115 + P3 86 + P4 102）
- **依据：** [SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md)（§4.2 / §7）、[MASTER_PLAN.md](../MASTER_PLAN.md)（Task 16）、[对接真实接口](../../../frontend/docs/对接真实接口.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)、[Stage 8 PLAN](PLAN.md)

## 1. 阶段目标与红线

1. 严禁修改 `frontend/src/pages/**` 页面组件，严禁改变 `frontend/src/api/*.ts` 已有导出函数名、参数签名与返回类型（只可新增导出辅助函数）。
2. 默认 `VITE_API_MODE=mock` 100% 保留原有 `src/mocks/**` 行为与静态演示零回归；`VITE_API_MODE=real` 默认启用 `STAGE9_REAL_MODULES`（累计 22 个模块：在 `STAGE6_REAL_MODULES` 19 模块基础上追加 `'agent'`、`'kb'`、`'integ'`，将真实接入推进至 **198 页 / 458 个 `/api/v1` 接口**）。
3. **契约调整落地（对应 `对接真实接口.md` §3）**：
   - `#9–#10`（`agent-module.ts`、`workflows.ts`）：`submitAgentSuggestion` 统一走 `POST /api/v1/agent/suggestions`（禁止发 `POST /api/v1/approvals`）；
   - `#19`（`admin.ts`）：`fetchIntegrations` 改为 `GET /api/v1/integrations/platform-auths`；
   - `#21`（`agent-module.ts`）：`fetchKnowledgeDocuments` 改为 `GET /api/v1/kb/docs` 并按绑定空间过滤；
   - `#23–#24`（`gap-d.ts`、`foundation.ts`）：合并 AI 模式为 `GET/PUT /api/v1/agent/mode`；
   - `#25–#26`（`foundation.ts`、`gap-d.ts`）：合并自主策略保存为 `PATCH /api/v1/agent/autonomy-policies/{id}`。
4. 模型配置、工具密钥、平台授权与账套目标秘钥严格遵循**只写不回显**（禁提交 `***` 掩码）；`gap-d.ts` 仅切换智能体 `G04`/`G18–G26`，`HR01–HR12` 与 `AM01–AM05` 仍保留 mock 留待 `Stage 10–11`；`gap-b.ts` 仅切换 `INT01–INT05`，`W08`/`SYS19`/`SYS20` 仍保留 mock。
5. **禁止运行 `pnpm` / `pnpm exec` / `npx` / `npm`**；前端校验统一使用 `node node_modules/...`，工作树拆除前必须先解除 `.venv` 与 `frontend\node_modules` 目录联接。

## 2. Task S9-0～S9-5 实施明细（4 窗口滑动并发池）

| 任务 | 合流提交 | 独占修改文件 | 接入范围与契约调整 |
|---|---|---|---|
| **Task S9-0 (`FE-P4-BASE`)** | `0c359f9` | `frontend/src/api/http.ts`, `docs/tasks/p4/FE-P4-PLAN.md` | 新增 `STAGE9_REAL_MODULES`（22 模块）默认分支与阶段实施计划 |
| **Task S9-1 (`FE-P4-AGENT-CORE`)** | `2fc5ac2` | `frontend/src/api/agent.ts`, `frontend/src/api/agent-module.ts`, `frontend/src/api/workflows.ts`, `frontend/src/agent/http-adapter.ts`（新建）, `frontend/src/agent/index.ts` | 双轨接入定义/会话流（`HttpAgentAdapter` 对接 SSE）、运行/任务/提示词/评测/用量、**契约 `#9–#10`**、`#21`、每日摘要读取与 24h 撤销 |
| **Task S9-2 (`FE-P4-AGENT-GOV-GAPD`)** | `75653c0` | `frontend/src/api/foundation.ts`, `frontend/src/api/gap-d.ts` | 双轨接入 AI 模式（**契约 `#23–#24`**）、自主策略（**契约 `#25–#26`**）、模型配置只写不回显/测试、与 `gap-d` 智能体页面 `G04`/`G18–G26`（`HR`/`AM` 保持 mock） |
| **Task S9-3 (`FE-P4-KB`)** | `65efba2` | `frontend/src/api/gap-e.ts` | 双轨接入全部 25 个 `kb` 与 `onboarding` 函数（含 ACL/版本/附件/审核/检索/索引/体检/实体页/图谱/个人档案/新人上手），保留末尾 2 个 `'notify'` 函数 |
| **Task S9-4 (`FE-P4-INTEG`)** | `8700adb` | `frontend/src/api/admin.ts`, `frontend/src/api/gap-b.ts` | **契约 `#19`** 平台授权接入；`gap-b.ts` 为 `INT01–INT05` 返回 `'integ'` 并双轨接入导入向导/同步沙盒/金蝶/用友/ERPNext 与集成日志（`W08`/`SYS19`/`SYS20` 保持 mock） |
| **Task S9-5 (`FE-P4-VERIFY`)** | `59b0738` | `scripts/verify_fe_real_p4.py`（新建） | 隔离端口 `18125/18126` + `FakeOpenAISSE` `18127` 下完成 `mock / real` 双跑端到端验收 |

## 3. 阶段收口与双跑验收摘要

- **Stage A（`VITE_API_MODE=mock`）**：`vue-tsc --noEmit`、`eslint`（覆盖 Stage 9 全部 11 个 API 与适配器文件）、`vite build`（`mock` 模式，构建后自动还原 `.d.ts`）与 `tsx` 校验 22 模块开关及默认 `mock` 全 `false` 通过（`STAGE_A_TSX_CHECK_OK`）。
- **Stage B（`VITE_API_MODE=real` + 同源代理 + `mock` 对照）**：`vite build` 产物（`bundleAssets=317`）含 P4 核心路由且无硬编码代理端口；在隔离 SQLite 与端口 `18125/18126/18127` 下通过 `1_agentGovernanceAndModel`（契约 `#23–#26`、模型配置 `AES-256-GCM` 不回显与 `***` 掩码拦截、测试连通）、`2_agentToolsMcpAndChat`（工具/MCP 安全校验、`HttpAgentAdapter` SSE 流、运行轨迹/用量/`G18–G26`）、`3_agentSuggestionsAndUndo`（契约 `#9–#10`、每日摘要与 24h 撤销）、`4_kbAndOnboarding`（契约 `#21`、`financeOnly` 隔离、上传下载审计与新人上手）、`5_integrationsAndLedgerTargets`（契约 `#19`、`INT01–INT05` 与账套测试）、`6_roleIsolationAndMockParity`（越权拦截 + `HR01`/`AM01`/`W08`/`SYS19`/`SYS20` mock 保留 + `MOCK_E2E_OK`）。MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验。
