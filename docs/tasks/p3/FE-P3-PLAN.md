# Stage 6（`FE-P3` 前端财务总账、成本报销、税务与数字孪生切换）实施子计划

- **状态：** 已完成（Task S6-0～S6-5 全部交付且 `18121/18122` 隔离 `mock / real` 双跑验收全绿，待独立终审通过后 `--no-ff` 合入 `main`）
- **基线提交：** `main @ 596e15c`（全库 146 张业务表、单链头 `0062_p3_tax_exp_twin`、后端累计 **356 个 `/api/v1` 接口** = P0+P1 155 + P2 115 + P3 86）
- **依据：** [SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md)（§4.2 / §7）、[MASTER_PLAN.md](../MASTER_PLAN.md)（Task 13）、[对接真实接口](../../../frontend/docs/对接真实接口.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)

## 1. 阶段目标与红线

1. 不修改 `frontend/src/pages/**` 页面组件，不改变 `frontend/src/api/*.ts` 已有导出函数签名与返回类型。
2. 默认 `VITE_API_MODE=mock` 100% 保留原有 `src/mocks/**` 行为与静态演示零回归；`VITE_API_MODE=real` 默认启用 `STAGE6_REAL_MODULES`（累计 19 个模块：在 `STAGE4_REAL_MODULES` 15 模块基础上追加 `'gl'`, `'tax'`, `'exp'`, `'twin'`，将真实接入推进至 **152 页 / 356 个 `/api/v1` 接口**）。
3. **禁止运行 `pnpm` / `pnpm exec` / `npx` / `npm`**；前端校验统一使用 `node node_modules/...`，工作树拆除前必须先解除 `.venv` 与 `frontend\node_modules` 目录联接。

## 2. Task S6-0～S6-5 实施明细（4 窗口滑动并发池）

| 任务 | 合流提交 | 独占修改文件 | 接入范围与契约调整 |
|---|---|---|---|
| **Task S6-0 (`FE-P3-BASE`)** | `966c23f` | `frontend/src/api/http.ts`, `frontend/src/api/_p3-approval.ts`, `docs/tasks/p3/FE-P3-PLAN.md` | 新增 `STAGE6_REAL_MODULES`（19 模块）默认分支与统一审批决议助手 `_p3-approval.ts` |
| **Task S6-1 (`FE-P3-FINANCE`)** | `2d4162c` | `frontend/src/api/finance.ts` | 移除 `assertGlMockOnly()` 501 阻断，双轨接入凭证、AR/AP、四桶账龄、核销、资金流水及异常打标/草稿编辑/凭证导出 |
| **Task S6-4 (`FE-P3-TWIN-DASH`)** | `3a95ba9` | `frontend/src/api/twin.ts`（新建）, `frontend/src/api/dashboard.ts` | 覆盖全部 15 个 `/api/v1/twin/*` 端点并安全集成工作台数字孪生概览（无权限或异常时静默降级） |
| **Task S6-2 (`FE-P3-GL-COST`)** | `748bdcb` | `frontend/src/api/fin-gl.ts`, `frontend/src/api/fin-cost.ts` | 双轨接入库存总账核对、期初建账试算启用、结账/反结账（**契约 `#6`**）、红字冲销、结算清分、到岸成本（**契约 `#5`**）与 GRNI |
| **Task S6-3 (`FE-P3-GAPA`)** | `6a80515`, `ebb7f0f` | `frontend/src/api/gap-a.ts`, `frontend/src/api/scoped-reads.ts` | 双轨接入 `exp`（报销 **契约 `#1`**、借款、差旅、标准、预算）、`gl`（总账/试算/三大报表/期间/COGS/FX/凭证 **契约 `#2`**）、`tax`（VAT/出口退税双向 `docType` 映射）、审计日志与 `fetchScopedExpenses` |
| **Task S6-5 (`FE-P3-VERIFY`)** | `df332c8`, `d0cfbba` 及收口校准提交 | `scripts/verify_fe_real_p3.py`（新建） | 隔离端口 `18121`/`18122` 下完成 `mock / real` 双跑端到端验收（D4 按路径 B 挂账 MySQL 8.4） |

## 3. 阶段收口与双跑验收摘要

- **Stage A（`VITE_API_MODE=mock`）**：`vue-tsc --noEmit`、`eslint`（覆盖 Stage 6 全部 10 个 API 文件）、`vite build`（`mock` 模式，构建后自动还原 `.d.ts`）与 `tsx` 无环境变量 19 模块开关/万分位 `money.ts` 精度校验全绿（`STAGE_A_TSX_CHECK_OK`）。
- **Stage B（`VITE_API_MODE=real` + 同源代理 + `mock` 对照）**：`vite build` 产物（`bundleAssets=317`）含 P3 全部核心路由且不含硬编码代理端口；在隔离 SQLite 库及 `18121/18122` 下通过 `1_periodClose`（2026-07 结账）、`2_finance`（利润生草稿→修改→提交→契约 `#2` 批准过账、导出 403 守卫、AR/AP 四桶账龄、核销、资金、异常打标）、`3_glAndCost`（库存总账核对差 0、期初导入/试算 `trial_balanced`/启用 `live`、红字冲销、清分生凭证、到岸成本与契约 `#5`、GRNI、反结账与契约 `#6`）、`4_gapAAndScope`（报销建单/提交/契约 `#1` 批准/打款、员工范围隔离、`fetchHome`、借款还款冲抵、差旅建议匹配、费用标准、预算调增与保存、总账/试算/三大报表、COGS、FX、VAT、出口退税双文件 `FormData` 上传/齐套校验/申报）、`5_twinAndDashboard`（15 个孪生接口全流程及工作台融合）、`6_roleIsolation`（`operator` 财务越权全拦 403/404）与 `MOCK_E2E_OK`。
- MySQL 8.4 按 D4 路径 B 挂账待专用服务器部署就绪后统一补验。
