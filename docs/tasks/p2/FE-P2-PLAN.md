# Stage 4（`FE-P2` 前端供应链、通知与工作台切换）实施子计划

- **状态：** 已完成（Task 37–44 全部交付且 `mock / real` 双跑验收全绿，待独立只读验收后 `--no-ff` 合入 `main`）
- **基线提交：** `main @ 5aacf669`（全库 120 张业务表、后端累计 **270 个 `/api/v1` 接口**，含 P0+P1 155 + P2 全 115 接口）
- **依据：** [SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md)（§4.2 / §7）、[MASTER_PLAN.md](../MASTER_PLAN.md)（Task 11）、[对接真实接口](../../../frontend/docs/对接真实接口.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)

## 1. 阶段目标与红线

1. 不修改 `frontend/src/pages/**` 页面组件，不改变 `frontend/src/api/*.ts` 导出函数签名与返回类型。
2. 默认 `VITE_API_MODE=mock` 100% 保留原有 `src/mocks/**` 行为与静态演示零回归；`VITE_API_MODE=real` 默认启用 `STAGE4_REAL_MODULES`（累计 15 个模块，真实接入由 61 页推进至 **109 页 / 270 个 `/api/v1` 接口**）。
3. **禁止运行 `pnpm` / `pnpm exec` / `npx` / `npm`**；前端校验统一使用 `node node_modules/...`，且工作树拆分前先解除 `node_modules` 与 `.venv` 目录联接。

## 2. Task 37–43 实施明细（4 窗口滑动并发池）

| 任务 | 提交 | 独占修改文件 | 接入范围、契约调整与连带修复 |
|---|---|---|---|
| **Task 37 (`FE-P2-BASE`)** | `f986430` | `frontend/src/api/http.ts`, `docs/tasks/p2/FE-P2-PLAN.md` | 新增 `STAGE4_REAL_MODULES`（15 模块）并接入 `isRealModule` 默认分支 |
| **Task 38 (`FE-P2-SALES`)** | `710bf38` | `frontend/src/api/orders.ts`, `frontend/src/api/scoped-reads.ts` | P2 订单/退货/异常/渠道/履约 6 接口 + 范围可读订单与上下文（`expenses`/`employees` 留 P3/P5） |
| **Task 39 (`FE-P2-INV-REPL`)** | `c70b7fb` | `frontend/src/api/inventory.ts`, `frontend/src/api/replenishment.ts`, `frontend/src/api/fin-cost.ts` | P2 仓库/在手/余额/流水/单据/调拨/盘点/预警 14 函数 + 补货计划/需求因子 9 函数 + `fetchStockLedger` |
| **Task 40 (`FE-P2-PROC-WF`)** | `4152959`, `a9f91b6` | `frontend/src/api/procurement.ts`, `frontend/src/api/workflows.ts` | 供应商/采购单/收货/退货/对账单 17 函数 + **契约调整 `#3–#4`**（`approvePurchaseOrder`/`rejectPurchaseOrder` 统一走 `/approvals/{id}/decide`）及物流/履约流转；`a9f91b6` 修复 `buildSupplierContactSummary` 空 `aliases` 读取 `undefined.length` 崩溃 |
| **Task 41 (`FE-P2-LOGI`)** | `7da0b50` | `frontend/src/api/logistics.ts` | 承运商/运价卡/头程运单/录费/轨迹/运费核对 14 函数 |
| **Task 42 (`FE-P2-GAPB`)** | `228eca2` | `frontend/src/api/gap-b.ts` | 拆解 12 个 P2 键（`S09, S10, S11, S12, S13, I12, I13, I14, I15, D05, SYS25, SYS26`）；保留 P4（`INT01–INT05`）与 P5（`W08, SYS19, SYS20`）为 mock |
| **Task 43 (`FE-P2-NOTIFY-DASH`)** | `5202f7f`, `53ed35e` | `frontend/src/api/{admin,gap-c,gap-e,dashboard,home}.ts` | **契约调整 `#17–#18`**（`notify/rules`）、**`#15–#16`**（`notify/messages` 与 `subscriptions`）、报表（`/reports*`）、**`#22`**（`/dashboard/summary` 等）与首页编排；`53ed35e` 改用万分位整数 `toDisplay` 消除 `dashboard` 金额浮点舍入 |
| **双跑联调前置修复 (`UUID-Q`)** | `8564816`, `245e8ec` | `src/crosserp/db/dialects.py` 与 11 个非冻结 P2 列表模块等 | 新增三库通用 `uuid_text_match`，修复 SQLite 下带连字符 UUID 作为 `q` 搜索返回空集问题（`mypy src` 321 文件、`test_uuid_text_match.py` 等 24 passed） |

## 3. 阶段收口与双跑验收（Task 44）

- 新增 [scripts/verify_fe_real_p2.py](../../../scripts/verify_fe_real_p2.py)（隔离端口 `18111`/`18112` 与隔离临时 SQLite 库，不触碰 `~/.crosserp/`）：
  - **Stage A（`VITE_API_MODE=mock`）**：`vue-tsc`、`eslint`（0 error）、`vite build`、还原 `.d.ts`，以及 `tsx` 校验无环境变量时 `STAGE4_REAL_MODULES` 全 15 个模块 `isRealModule(k) === false`、`money.ts` 万分位精度与 `toDisplay(1450, 'CNY') === 0.15` 全部通过（`STAGE_A_TSX_CHECK_OK`）。
  - **Stage B（`VITE_API_MODE=real` + 同源代理 + `mock` 对照）**：`vite build` 产物含 7 组 P2 `/api/v1` 路由且不含 `18111`；`tsx` 真 `pinia` + Cookie/CSRF 拦截器实测库存台账、需求因子/补货、采购与契约 `#3–#4`、物流与运费核对、销售履约与双维隔离（403/404）、通知/报表/工作台（契约 `#15–#18`, `#22`）、`gap-b` P2/P4-P5 边界、无 `sku.cost:read` / `supplier:write` 字段脱敏及 `mock` 基线全部通过（`MOCK_E2E_OK`）。
- 全项检查与独立只读验收通过后 `--no-ff` 合入本地 `main`（不 `git push`），并已同步更新 [MASTER_PLAN.md](../MASTER_PLAN.md)、[README.md](../README.md) 与 [PROJECT_MEMORY.md](../../PROJECT_MEMORY.md)。
