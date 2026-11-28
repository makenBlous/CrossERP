# Stage 11（`FE-P5-FINAL` 全站收官、技术债清零与终极回归）实施子计划

- **状态：** 已完成（全周期收官：`S11-0`–`S11-5`、`AdCampaign` 乐观锁同步修复 `S11-FIX-ADS` 与全仓四路终极回归均已通过；累计 237 页 / 535 接口 `mock / real` 双跑全绿，MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验）
- **基线提交：** `main @ 711519f`（全库 **201 张业务表**、单链头 `0065_p5_hr_office_crm_ads_im`、后端累计 **535 / 535 个 `/api/v1` 接口**；前端此前已完成至 `Stage 9` 22 模块 **198 页 / 458 接口**）
- **依据：** [SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md)（§4.2 / §7）、[MASTER_PLAN.md](../MASTER_PLAN.md)（Task 18）、[对接真实接口](../../../frontend/docs/对接真实接口.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)、[Stage 10 PLAN](PLAN.md)

## 1. 阶段目标与红线

1. 严禁修改 `frontend/src/pages/**` 路由页面组件，严禁改变 `frontend/src/api/*.ts` 已有导出函数名与兼容签名（可新增导出辅助函数）。
2. 默认 `VITE_API_MODE=mock` 100% 保持静态演示零回归；`VITE_API_MODE=real` 默认启用 `STAGE11_REAL_MODULES`（全部 **27 个 `RealModuleKey`**：在 `STAGE9_REAL_MODULES` 22 模块基础上追加 `'hr'`、`'office'`、`'crm'`、`'ads'`、`'channels'`），将真实接入推进至全站 **237 个有效页面 / 535 个 `/api/v1` 接口**。
3. **契约调整最后 3 项收口（补齐 08 第 6 节全部 27 处）**：
   - `#7`（`gap-d.ts::approveLeave`）：统一先定位待审 `Approval`，调用 `POST /api/v1/approvals/{id}/decide`；
   - `#8`（`gap-d.ts::approvePayroll`）：统一经提交 + `POST /api/v1/approvals/{id}/decide` 审批生效；
   - `#20`（`foundation.ts::listDepartments`）：修正为 `GET /api/v1/hr/departments`。
4. **HR 金额万分位迁移**：将 `frontend/src/types/gap-d.ts`、`frontend/src/mocks/services/gap-d.ts` 与 `frontend/src/views/gap-d/BatchDPage.vue` 中全部 12 个 `*Cents` 字段迁移至万分位整数 `*AmountMinor: Minor`（`SCALE = 10000`），移除 `minorFromCents` 引用。
5. **后端技术债清零**：移除 `src/crosserp/api/routers/iam.py` 顶部 `# mypy: ignore-errors` 与 `# ruff: noqa` 并修复全部类型与 lint 错误；核定收口 `src/crosserp/web/app.py` 历史 Jinja 路由（`CROSSERP_LEGACY_JINJA_ENABLED` 受控开关 + 可选 `CROSSERP_FRONTEND_DIST_DIR` SPA 托管 + `lifespan` 替换 `@app.on_event("shutdown")` 消除全仓 `DeprecationWarning`）。
6. **工程环境纪律**：前端统一纯 `node node_modules/...` 命令，禁用 `pnpm`/`npx`/`npm`；外部工作树禁用 `uv run`；拆树前必先解除 `.venv` 与 `frontend\node_modules` 联接；构建后还原 `.d.ts`。

## 2. Task S11-0～S11-6 实施明细（串行底座 + 4 窗口滑动并发池）

| 任务 | 独占写集 | 核心交付与收口重点 |
|---|---|---|
| **`S11-0`（串行底座）** | `frontend/src/api/http.ts`、`frontend/src/types/gap-d.ts`、`frontend/src/mocks/services/gap-d.ts`、`frontend/src/views/gap-d/BatchDPage.vue`、`docs/tasks/p5/FE-P5-PLAN.md` | 启用 `STAGE11_REAL_MODULES`（27 模块）并迁移全部 12 个 `*Cents` 至 `*AmountMinor: Minor` |
| **`S11-1`（窗口 1：HR/Office/Scope）** | `frontend/src/api/gap-d.ts`、`frontend/src/api/foundation.ts`、`frontend/src/api/scoped-reads.ts` | 契约 `#20`/`#7`/`#8`、`HR01–HR12`、`AM01–AM05`、员工敏感字段脱敏与算薪发薪、`fetchScopedEmployees` 真接口 |
| **`S11-2`（窗口 2：CRM & Ads）** | `frontend/src/api/crm.ts`、`frontend/src/api/ads.ts` | 校准 CRM Schema 转换（含 `accountId→customerId`）及写辅助、`ads.ts` 6 接口（纯字符串比例防浮点） |
| **`S11-3`（窗口 3：IM & D05）** | `frontend/src/api/gap-b.ts` | `W08`/`SYS19`/`SYS20` 接入 `/api/v1/im/*`、密钥零回显、`D05` `'win-opportunity'` 赢单生成订单草稿 |
| **`S11-4`（窗口 4：后端清债）** | `src/crosserp/api/routers/iam.py`、`src/crosserp/web/app.py`、`tests/web/test_health.py`、`docs/{backend/README,architecture,deploy}.md` | `iam.py` 强类型无忽略、Jinja 收口开关 + `lifespan` 消警、过时文档同步 |
| **`S11-5`（双跑脚本与复核）** | `scripts/verify_fe_real_p5.py` | Stage A 校验 27 模块开关与无 `*Cents`；Stage B 在 `18135/18136` 下跑通 P5 全 6 组真实流与 mock 对照 |
| **`S11-6`（全仓关账与终极回归）** | `AGENTS.md`、`frontend/docs/对接真实接口.md`、`docs/tasks/MASTER_PLAN.md`、`docs/tasks/README.md`、`docs/PROJECT_MEMORY.md` 等 | 535 接口 + 237 页 + 201 表 + `ruff/mypy/vue-tsc` + 全仓 `pytest` 四路终极回归，MySQL 8.4 按 D4 路径 B 探测挂账 |
