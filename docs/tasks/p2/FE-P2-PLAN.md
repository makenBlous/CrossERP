# Stage 4（`FE-P2` 前端供应链、通知与工作台切换）实施子计划

- **状态：** 进行中（前置底座 `FE-P2-BASE` 就绪；6 路正交前端适配按 **4 窗口滑动并发池** 推进）
- **基线提交：** `main @ 5aacf669`（全库 120 张业务表、后端累计 **270 个 `/api/v1` 接口**，含 P0+P1 155 + P2 全 115 接口）
- **依据：** [SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md)（§4.2 / §7）、[MASTER_PLAN.md](../MASTER_PLAN.md)（Task 11）、[对接真实接口](../../../frontend/docs/对接真实接口.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)

## 1. 阶段目标与红线

1. 不修改 `frontend/src/pages/**` 页面组件，不改变 `frontend/src/api/*.ts` 导出函数签名与返回类型。
2. 默认 `VITE_API_MODE=mock` 100% 保留原有 `src/mocks/**` 行为与静态演示零回归；`VITE_API_MODE=real` 默认启用 `STAGE4_REAL_MODULES`（累计 15 个模块，真实接入由 61 页推进至 **109 页 / 270 接口**）。
3. **禁止运行 `pnpm` / `pnpm exec` / `npx` / `npm`**；前端校验统一使用 `node node_modules/...`，且工作树拆分前先解除 `node_modules` 与 `.venv` 目录联接。

## 2. 6 路正交任务划分（4 窗口滑动并发池）

| 任务 | 独占修改文件（两两互不重叠） | 接入范围与契约调整 |
|---|---|---|
| **Task 38 (`FE-P2-SALES`)** | `frontend/src/api/orders.ts`, `frontend/src/api/scoped-reads.ts` | P2 订单/退货/异常/渠道/履约 6 接口 + 范围可读订单与上下文（`expenses`/`employees` 留 P3/P5） |
| **Task 39 (`FE-P2-INV-REPL`)** | `frontend/src/api/inventory.ts`, `frontend/src/api/replenishment.ts`, `frontend/src/api/fin-cost.ts` | P2 仓库/在手/余额/流水/单据/调拨/盘点/预警 14 函数 + 补货计划/需求因子 9 函数 + `fetchStockLedger` |
| **Task 40 (`FE-P2-PROC-WF`)** | `frontend/src/api/procurement.ts`, `frontend/src/api/workflows.ts` | 供应商/采购单/收货/退货/对账单 17 函数 + **契约调整 `#3–#4`**（`approvePurchaseOrder`/`rejectPurchaseOrder` 统一走 `/approvals/{id}/decide`）及物流/履约流转 |
| **Task 41 (`FE-P2-LOGI`)** | `frontend/src/api/logistics.ts` | 承运商/运价卡/头程运单/录费/轨迹/运费核对 14 函数 |
| **Task 42 (`FE-P2-GAPB`)** | `frontend/src/api/gap-b.ts` | 拆解 12 个 P2 键（`S09, S10, S11, S12, S13, I12, I13, I14, I15, D05, SYS25, SYS26`）；保留 P4（`INT01–INT05`）与 P5（`W08, SYS19, SYS20`）为 mock |
| **Task 43 (`FE-P2-NOTIFY-DASH`)** | `frontend/src/api/{admin,gap-c,gap-e,dashboard,home}.ts` | **契约调整 `#17–#18`**（`notify/rules`）、**`#15–#16`**（`notify/messages` 与 `subscriptions`）、报表（`/reports*`）、**`#22`**（`/dashboard/summary` 等）与首页编排 |

## 3. 阶段收口与双跑验收（Task 44）

- 新增 `scripts/verify_fe_real_p2.py`：在隔离端口与隔离 SQLite 库上验证 `VITE_API_MODE=mock` 全量 `vue-tsc`、`eslint`、`vite build`、`tsx` 精度检查及 `VITE_API_MODE=real` 下全部 6 大域真实接口流转与脱敏/越权保护。
- 全项检查与独立只读验收通过后 `--no-ff` 合入本地 `main`（不 `git push`），并同步更新 [MASTER_PLAN.md](../MASTER_PLAN.md)、[README.md](../README.md) 与 [PROJECT_MEMORY.md](../../PROJECT_MEMORY.md)。
