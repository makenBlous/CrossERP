# CrossERP 全周期 Subagent 交付主实施计划（MASTER_PLAN）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 以内置 Subagent 混合双模流水线，按「后端分期交付 + 前端按期随动切换 + 独立只读验收」完成 CrossERP 从 `Stage 1 (P1-CLOSE)` 到 `Stage 11 (FE-P5-FINAL)` 共 535 个 `/api/v1` 操作与 237 个前端页面的完整闭环交付。

**Architecture:** 采用两级规划与方案 C（混合双模编排）：后端触碰 ORM/迁移/共享平台层的任务在仓库外 detached 阶段工作树内串行执行并以子包微批次（1～7 块）`--no-ff` 合入 `main`，保持单一 Alembic 迁移链；零迁移且写集完全正交的测试与前端业务模块切换采用 2～3 路 `Workspace="share"` 并行开发；每块均经过 `check_merge_guard.py` 与独立只读 `research` Subagent 双重门控。

**Tech Stack:** Python 3.12+, uv, FastAPI, SQLAlchemy 2, Alembic, Pydantic 2, SQLite (隔离开发测试) / MySQL 8.4 LTS (专用服务器终验), Vue 3.5, TypeScript 5.9, Pinia, Vuetify 3, Vite 7.

**Spec:** [SUBAGENT_SPEC.md](SUBAGENT_SPEC.md)（权威契约源：[08-后端模块与API设计.md](../design/08-后端模块与API设计.md)、[openapi-draft.yaml](../design/08/openapi-draft.yaml)、[ontology-entities.yaml](../design/08/ontology-entities.yaml)）

---

## Global Constraints

- 金额计算仅使用确定性代码与 `Money = {amountMinor: int, currency}`（万分位整数 `SCALE = 10000`），严禁浮点与 AI 算账；字符串金额仅经 `parse_amount()`；时间以 UTC 存储。
- 严禁防御性编程：不得使用 `dict.get(key, 默认值)`、`getattr(obj, "x", 默认)`、`or {}`、`or []`、`hasattr` 兼容分支、宽泛 `except` 吞错、无返回值静默 `return`、可选兼容开关或双轨 fallback；请求体严格 Pydantic（`extra="forbid"`）。
- 强制复用唯一共用入口：`PermissionService`（`require`、`serialize`、`store_scope`、`warehouse_scope`）、`crosserp.platform.factory.make_action_dispatcher`、`ApprovalGateway.submit`、`AuditRecorder.record`、`ledger/write_service.py`、`api_endpoint`。
- 严禁 AI 执行代码（禁止 bash、沙箱、Docker）；所有写动作按风险 5 档（`none`/`low`/`medium` 24h 可撤销/`high` 起草待审或退回确认/`critical` 仅真人）执行。
- 严禁删除、放宽或 `skip`/`xfail` 任何权限、数据范围、审批、审计、幂等、撤销、风险档或密钥测试断言；`check_merge_guard.py` 0 未豁免命中。
- 任何测试、迁移、脚本严禁读写 `~/.crosserp/`、`.env`、`CrossERP演示密码.txt`；每次运行 `pytest`/`alembic` 必在同一命令显式绑定 `%TEMP%\cx-pw\sdd\<stage>\` 隔离 `CROSSERP_DATABASE_URL`、`CROSSERP_MIGRATE_DATABASE_URL`、`CROSSERP_FILES_DIR`、`HOME`。
- 专用服务器 MySQL 8.4 按路径 B 执行：无 `%TEMP%\cx-pw\backend\mysql84\test-url.txt`（或 `CROSSERP_MYSQL_TEST_URL`）时先凭隔离 SQLite 矩阵 + 三路径 + `tests/integration/test_migrations.py` 放行，报告如实标注「未验证」并在 [PROJECT_MEMORY.md](../PROJECT_MEMORY.md) 挂账后补。
- 严禁占用端口 `5173`、`8000`、`4173`、`4184`，联调服务仅使用 `18100–18999`；前端禁止运行 `pnpm install`，拆树前必先 `cmd /c rmdir <wt>\frontend\node_modules` 解除联接，构建后必还原 `frontend/auto-imports.d.ts`、`frontend/components.d.ts`、`frontend/typed-router.d.ts`。
- 严禁在仓库内遗留 `docs/superpowers/`、`_task/`、`last.txt`；提交一律 `git commit -F <UTF-8文件>`；未经 maken 单次授权绝不执行 `git push`。

## Review Focus

- **RF-1（P1 接口枚举漏掉溯源端点）**：08 表记 P1 为 64 接口，但实际注册 P1 前缀（`/api/v1/catalog` 28 + `/api/v1/ingest` 12 + `/api/v1/entities` 3 + `/api/v1/finance` 24）共 **67 个操作**；`test_p1_role_ai_matrix.py` 必须动态从 `create_app().openapi()` 提取全部 P1 操作并断言数量 `>= 64` 且包含 `/api/v1/entities/*`（钉入 **Task 1**）。
- **RF-2（受限角色空店铺范围退化为全放行）**：`store_operator` 在未绑定任何店铺授权时，访问按店隔离列表必须返回 `200` 空列表、单条详情 `404`、写入 `403 DATA_SCOPE_DENIED`，绝不能退化为 `AllStores`（钉入 **Task 1**）。
- **RF-3（AI 委托人中途撤权后命中幂等缓存越权回放）**：`ActorType.AGENT` 首次成功或待审后，若被代表人角色被移除，携带同一 `Idempotency-Key` 再次请求必须在权限校验步即返回 `404`，不得回放首次缓存结果（钉入 **Task 2**）。
- **RF-4（前端 `http.ts` 幂等键生命周期错乱）**：单次 `POST` 调用可接受调用方传入显式 `idempotencyKey` 用于网络超时重试，但两次独立调用默认必须各自生成全新 `crypto.randomUUID()`，避免第二次合法创建误触发 `409 IDEMPOTENCY_CONFLICT`（钉入 **Task 4**）。
- **RF-5（真实会话登出/切账号时在途请求与权限残留）**：切换账号或 `401` 登出时必须通过 `AbortController` 终止在途 `http` 请求并重置 `session` / `permissions` store，防止跨账号数据闪现（钉入 **Task 5**）。

## File Structure Map

- **Stage 1 (`P1-CLOSE`)**: 新建 `tests/api/test_p1_role_ai_matrix.py`、`tests/api/test_p1_three_paths.py`；验证既有 `tests/integration/test_migrations.py`、`tests/api/test_fix2_import_security.py`、`tests/api/test_fix4_approval_effect.py`；更新 `docs/tasks/README.md`、`docs/tasks/p1/fix/FIX-6-acceptance.md`、`docs/PROJECT_MEMORY.md`。
- **Stage 2 (`FE-P0P1`)**: 新建 `scripts/export_openapi_ts.py`、`tests/unit/test_export_openapi_ts.py`、`frontend/src/types/openapi.generated.ts`、`frontend/src/api/http.ts`、`frontend/src/pages/forgot-password.vue`、`frontend/src/pages/reset-password.vue`；修改 `frontend/src/api/mock-client.ts`、`frontend/src/api/foundation.ts`、`frontend/src/stores/session.ts`、`frontend/src/stores/permissions.ts`、`frontend/src/api/{account,admin,audit-module,approvals,gap-c,catalog,finance}.ts`。
- **Stages 3–11**: 开工前在对应 `docs/tasks/<stage>/PLAN.md` 锁定精确文件映射；分别落入 `src/crosserp/iam/scope.py`、`src/crosserp/{sales,inv,proc,logi,notify,dash,gl,tax,exp,twin,agent,kb,integ,hr,office,crm,ads,channels}/`、`src/crosserp/api/routers/`、`src/crosserp/db/{schema.py,migrations/versions/}`、`scripts/sql/grant_*.sql` 及 `frontend/src/api/` 对应模块。

---

## Phase 1: Stage 1 `P1-CLOSE`（立即可派发 Subagent 执行）

> 工作树基线：`git worktree add --detach D:\make\write\work\CrossERP-wt\stage1-p1-close main`；运行账本：`%TEMP%\cx-pw\sdd\stage1-p1-close\progress.md`。

### Task 1: P1 全接口 × 21 角色 × AI 矩阵回归测试

**Files:**
- Create: `tests/api/test_p1_role_ai_matrix.py`
- Reference: `tests/api/conftest.py`, `tests/guard/test_iam_matrix.py`, `src/crosserp/iam/catalog.py`

**Interfaces:**
- Consumes: `create_app(db_url)`、`load_catalog()`、`IAMService`、`Principal`、`ActorType`、`api_database` / `api_engine` fixtures。
- Produces: `collect_p1_operations(app) -> list[P1OperationSpec]` 与 `test_p1_21_roles_ai_matrix` / `test_p1_empty_store_scope_denies_write` / `test_p1_sku_cost_field_visibility`。

- [ ] **Step 1: 编写矩阵覆盖骨架与核心安全断言测试（先红）**

在 `tests/api/test_p1_role_ai_matrix.py` 编写：
1. `test_p1_operations_inventory_complete()`：从 `create_app().openapi()` 过滤 `/api/v1/{catalog,ingest,entities,finance}` 前缀全部操作，断言 `len(ops) >= 64`（精确覆盖 67 个操作，含 `/api/v1/entities/*`，覆盖 **RF-1**）。
2. `test_p1_21_roles_ai_matrix()`：加载全部 21 个角色模板 × `AI 开/关`，逐一比对每个 P1 动作的权限点与 `riskTier`（无权 404；`critical` 且 AI 开启返回 403；不适用动作在 `NON_APPLICABLE_OPERATIONS` 字典显式说明理由）。
3. `test_p1_empty_store_scope_denies_write()`（覆盖 **RF-2**）：对 `store_operator` 且无任何店铺授权时，请求 `/api/v1/catalog/listings` 返回 `200` 空列表，请求跨店/任意单条详情返回 `404`，发起写动作返回 `403 DATA_SCOPE_DENIED`。
4. `test_p1_sku_cost_field_visibility()`：验证无 `sku.cost:read` 权限的角色读结算/利润/SKU 成本时字段被 `PermissionService.serialize` 裁剪。

- [ ] **Step 2: 运行新测试验证在夹具未接通前按预期失败**

Run（同一命令显式绑定隔离 SQLite 与临时 HOME）:
`$env:HOME="$env:TEMP\cx-pw\sdd\stage1-p1-close\home-t1"; $env:CROSSERP_DATABASE_URL="sqlite:///$env:TEMP/cx-pw/sdd/stage1-p1-close/db/t1.db"; $env:CROSSERP_MIGRATE_DATABASE_URL=$env:CROSSERP_DATABASE_URL; uv run pytest -q tests/api/test_p1_role_ai_matrix.py`
Expected: FAIL（因测试夹具、授权工厂或 `NON_APPLICABLE_OPERATIONS` 映射尚未填充）。

- [ ] **Step 3: 补齐测试夹具、角色授权建库与参数化断言使矩阵全绿（`Model="inherit"`，`Workspace="share"`）**

遵循严格禁止防御性编程规范，直接访问 Pydantic/OpenAPI 必须键与 `IAMService.effective_permission`，不修改任何 `src/` 业务安全逻辑。

- [ ] **Step 4: 运行块级静态检查与测试验证全绿**

Run:
`$env:HOME="$env:TEMP\cx-pw\sdd\stage1-p1-close\home-t1"; $env:CROSSERP_DATABASE_URL="sqlite:///$env:TEMP/cx-pw/sdd/stage1-p1-close/db/t1.db"; $env:CROSSERP_MIGRATE_DATABASE_URL=$env:CROSSERP_DATABASE_URL; uv run ruff format --check tests/api/test_p1_role_ai_matrix.py; uv run ruff check tests/api/test_p1_role_ai_matrix.py; uv run pytest -q tests/api/test_p1_role_ai_matrix.py`
Expected: PASS（exit code 0, 0 skipped）。

- [ ] **Step 5: 提交 Task 1 并派发独立只读验收**

```powershell
git add tests/api/test_p1_role_ai_matrix.py
git commit -F "$env:TEMP\cx-pw\sdd\stage1-p1-close\msg-t1.txt"
```
主控跑 `check_merge_guard.py --base <BASE> --head <HEAD>` 并派发 `research` Subagent 出具 `task-1-accept.md`。

---

### Task 2: P1 三路径一致性测试与 FIX-2～5 回归锁定

**Files:**
- Create: `tests/api/test_p1_three_paths.py`
- Verify: `tests/api/test_fix2_import_security.py`, `tests/api/test_fix4_approval_effect.py`

**Interfaces:**
- Consumes: `make_action_dispatcher`, `ApprovalGateway`, `catalog_ingest_project` 投射服务、`ActorType.HUMAN` / `ActorType.AGENT`。
- Produces: `TWO_PATH_ONLY_REASONS` 映射（仅适用两条路径的接口写明原因）与 `test_p1_three_paths_consistency`、`test_agent_idempotency_revoked_returns_404`。

- [ ] **Step 1: 编写三路径一致性与撤权幂等隔离测试（先红）**

在 `tests/api/test_p1_three_paths.py` 编写：
1. `test_p1_three_paths_consistency()`：针对可同时经「人工 HTTP / `ActorType.AGENT` / `ingest` 导入投射」触发的 P1 核心动作（含 `Sku.create`、`Listing.create`、`SkuCost.create`、`SkuMapping.confirm`、`ReconIssue.draft_voucher`），用同一用户身份与同一店铺范围驱动三条路径，断言：权限判定、风险档分流（`medium` 写入+`agent_undo`；`high` `required`/`auto_effective`/`awaiting_initiator`）、`EntityVersion`、审计记录 `actor_type`/`on_behalf_of`、金额 `Money` 万分位整数及落库结果完全一致（全新 Session 验证）。
2. `test_agent_idempotency_revoked_returns_404()`（覆盖 **RF-3**）：`ActorType.AGENT` 携带 `Idempotency-Key` 成功执行 `medium` 动作后，撤销被代表人的权限或角色，再用同一 `Idempotency-Key` 重放，断言返回 `404` 而非首次缓存结果。

- [ ] **Step 2: 运行测试验证夹具未完成前失败**

Run:
`$env:HOME="$env:TEMP\cx-pw\sdd\stage1-p1-close\home-t2"; $env:CROSSERP_DATABASE_URL="sqlite:///$env:TEMP/cx-pw/sdd/stage1-p1-close/db/t2.db"; $env:CROSSERP_MIGRATE_DATABASE_URL=$env:CROSSERP_DATABASE_URL; uv run pytest -q tests/api/test_p1_three_paths.py`
Expected: FAIL。

- [ ] **Step 3: 完善三路径驱动与全新 Session 落库校验使全部用例转绿（`Model="inherit"`，`Workspace="share"`）**

如发现实现缺陷仅在确认属于本块范围内的微小遗漏时按 Spec 报告，禁止放宽任何安全断言。

- [ ] **Step 4: 合并运行新测试与 FIX-2～5 回归测试**

Run:
`$env:HOME="$env:TEMP\cx-pw\sdd\stage1-p1-close\home-t2"; $env:CROSSERP_DATABASE_URL="sqlite:///$env:TEMP/cx-pw/sdd/stage1-p1-close/db/t2.db"; $env:CROSSERP_MIGRATE_DATABASE_URL=$env:CROSSERP_DATABASE_URL; uv run ruff format --check tests/api/test_p1_three_paths.py; uv run ruff check tests/api/test_p1_three_paths.py; uv run pytest -q tests/api/test_p1_three_paths.py tests/api/test_fix2_import_security.py tests/api/test_fix4_approval_effect.py`
Expected: PASS（exit code 0, 0 skipped）。

- [ ] **Step 5: 提交 Task 2 并派发独立只读验收**

```powershell
git add tests/api/test_p1_three_paths.py
git commit -F "$env:TEMP\cx-pw\sdd\stage1-p1-close\msg-t2.txt"
```

---

### Task 3: Stage 1 迁移往返、专用 MySQL 探测与关账合回 `main`

**Files:**
- Modify: `docs/tasks/README.md`, `docs/tasks/p1/fix/FIX-6-acceptance.md`, `docs/PROJECT_MEMORY.md`

- [ ] **Step 1: 合流 Task 1 & Task 2 至阶段工作树并运行全套守卫与 SQLite 迁移往返**

Run:
`$env:HOME="$env:TEMP\cx-pw\sdd\stage1-p1-close\home-gate"; $env:CROSSERP_DATABASE_URL="sqlite:///$env:TEMP/cx-pw/sdd/stage1-p1-close/db/gate.db"; $env:CROSSERP_MIGRATE_DATABASE_URL=$env:CROSSERP_DATABASE_URL; uv run ruff check .; uv run mypy src; uv run python scripts/check_api_contract.py; uv run python scripts/check_grants_cover_all_tables.py; uv run python scripts/check_doc_links.py; uv run pytest -q tests/integration/test_migrations.py tests/api/test_p1_role_ai_matrix.py tests/api/test_p1_three_paths.py`
Expected: 全部 exit code 0（`test_migrations.py` 验证 74 张表 `upgrade head → downgrade base → upgrade head`）。

- [ ] **Step 2: 探测专用服务器 MySQL 8.4 连接串（路径 B）**

检查 `$env:CROSSERP_MYSQL_TEST_URL` 或 `%TEMP%\cx-pw\backend\mysql84\test-url.txt`：
- 若存在且可用：建一次性临时库跑 `alembic` 往返与 `uv run pytest -q -m db`，跑完 `DROP DATABASE`；
- 若未配置（当前预期）：按路径 B 如实记 `MySQL 8.4: 未验证（待专用服务器部署后补验）`，允许凭 SQLite 矩阵与三路径放行。

- [ ] **Step 3: 跑 `check_merge_guard.py` 并派发阶段只读验收子代理**

Run: `uv run python scripts/check_merge_guard.py --base <stage1_base_sha> --head HEAD`
派发 `research` Subagent 核查全阶段 diff，写入 `stage1-accept.md`（结论必须为 `通过`）。

- [ ] **Step 4: 更新进度文档与记忆，`--no-ff` 合入 `main` 并拆除阶段工作树**

更新 `FIX-6-acceptance.md`、`docs/tasks/README.md` 与 `docs/PROJECT_MEMORY.md`（标明 P1 已关账及 MySQL 8.4 挂账状态），在主工作区 `--no-ff` 合回 `main`，跑完合后回归后拆除 `stage1-p1-close` 工作树（不 `git push`）。若用户授权刷新本机演示库，按规重命名备份旧 `data.db` 后重建。

---

## Phase 2: Stage 2 `FE-P0P1`（前端首通 61 页，接通 155 个 `/api/v1` 接口）

> 工作树：`git worktree add --detach D:\make\write\work\CrossERP-wt\stage2-fe-p0p1 main`，建立目录联接 `cmd /c mklink /J D:\make\write\work\CrossERP-wt\stage2-fe-p0p1\frontend\node_modules D:\make\write\work\CrossERP\frontend\node_modules`。

### Task 4: OpenAPI 零依赖 TS 类型生成器与统一 HTTP 客户端底座

**Files:**
- Create: `scripts/export_openapi_ts.py`, `tests/unit/test_export_openapi_ts.py`, `frontend/src/types/openapi.generated.ts`, `frontend/src/api/http.ts`
- Modify: `frontend/src/api/mock-client.ts`

**Interfaces:**
- Produces (`scripts/export_openapi_ts.py`): `generate_ts_from_spec(spec_path: Path) -> str`（零新 npm 依赖，解析 `Money`、`ErrorCode` 与具名 `components.schemas`）。
- Produces (`frontend/src/api/http.ts`): `export type RealModuleKey = 'auth' | 'platform' | 'iam' | 'audit' | 'approvals' | 'catalog' | 'ingest' | 'finance'`, `export function isRealModule(moduleKey: RealModuleKey): boolean`, `export async function httpRequest<T>(method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE', path: string, options?: { body?: unknown; query?: Record<string, string | number | boolean | undefined>; idempotencyKey?: string; signal?: AbortSignal }): Promise<T>`, `export function abortAllPendingRequests(): void`.

- [x] **Step 1: 编写 `test_export_openapi_ts.py` 失败测试（先红）**

断言 `generate_ts_from_spec(Path("docs/design/08/openapi-draft.yaml"))` 产出包含 `export interface Money`（`amountMinor: number; currency: string`）、`export type ErrorCode` 及至少一个具名业务 schema，且无 `any`。

- [x] **Step 2: 运行测试验证失败**

Run: `uv run pytest -q tests/unit/test_export_openapi_ts.py`
Expected: FAIL (`ModuleNotFoundError` / `FileNotFoundError`).

- [x] **Step 3: 实现 `scripts/export_openapi_ts.py` 并生成 `frontend/src/types/openapi.generated.ts`；编写 `frontend/src/api/http.ts`（`Model="inherit"`）**

`http.ts` 要求：
1. 默认 `VITE_API_MODE !== 'real'` 时 `isRealModule()` 恒为 `false`；
2. 统一附带 `credentials: 'include'` 与 Cookie `X-CSRF-Token`；
3. 每次 `POST` 默认生成全新 `crypto.randomUUID()` 作为 `Idempotency-Key`（支持显式传入 `options.idempotencyKey` 用于同请求重试，覆盖 **RF-4**）；
4. 使用全局 `AbortController` 集合追踪在途请求，供 `abortAllPendingRequests()` 一键中断；
5. 解析后端 `{code, message, details, requestId}` 抛出 `FlowError`，遇 `401` 中断在途请求并跳转 `loginPageHref()`。

- [x] **Step 4: 验证生成器单测与前端 `vue-tsc` 通过**

Run: `uv run pytest -q tests/unit/test_export_openapi_ts.py; Push-Location frontend; node node_modules/vue-tsc/bin/vue-tsc.js --noEmit; Pop-Location`
Expected: PASS（exit code 0）。

- [x] **Step 5: 提交并独立只读验收**

---

### Task 5: 补齐 A04/A05 密码页与真实会话/审批预检 Store 对接

**Files:**
- Create: `frontend/src/pages/forgot-password.vue`, `frontend/src/pages/reset-password.vue`
- Modify: `frontend/src/api/foundation.ts`, `frontend/src/stores/session.ts`, `frontend/src/stores/permissions.ts`

**Interfaces:**
- Consumes: `httpRequest`, `isRealModule`, `abortAllPendingRequests`（来自 Task 4）。
- Produces: `fetchCurrentMe()`, `resolveWorkflowRule(entity: string, action: string)`、A04/A05 页面及真实登录/登出/切换账号状态机。

- [x] **Step 1: 在真实模式下为 `session.ts` / `permissions.ts` 对接 `GET /api/v1/auth/me` 与登出中断逻辑**

登出或账号切换时立即调用 `abortAllPendingRequests()` 并清空 `permissions` 有效权限集（覆盖 **RF-5**）；`mock` 模式完全保持原有行为不变。

- [x] **Step 2: 新建 `forgot-password.vue` (A04) 与 `reset-password.vue` (A05) 并接入 `POST /api/v1/auth/forgot-password` / `reset-password`**

复用现有 Vuetify/Vuexy 登录页卡片结构，不新增第三方依赖。

- [x] **Step 3: 跑 `vue-tsc`、`eslint` 与 `vite build` 并还原自动生成的 `.d.ts` 文件**

Run: `Push-Location frontend; node node_modules/vue-tsc/bin/vue-tsc.js --noEmit; node node_modules/eslint/bin/eslint.js src/pages/forgot-password.vue src/pages/reset-password.vue src/api/foundation.ts src/stores/session.ts src/stores/permissions.ts -c .eslintrc.cjs --ext .ts,.js,.cjs,.vue,.tsx,.jsx; node node_modules/vite/bin/vite.js build; Pop-Location; git checkout -- frontend/auto-imports.d.ts frontend/components.d.ts frontend/typed-router.d.ts`
Expected: PASS（exit code 0）。

- [x] **Step 4: 提交并独立只读验收**

---

### Task 6: 并行切换 P0 治理、P1 商品导入与 P1 财务快赢 Service 层

> **受控并行（3 路 `Workspace="share"`）**：Task 4 & 5 合入阶段树后并行派发 6A / 6B / 6C；每路均在各自独立目录内 `mklink /J` 联接 `node_modules` 并使用纯 `node` 命令（严禁在联接工作树运行 `pnpm exec`），提交前还原 `.d.ts`，结束前先 `rmdir` 解除联接再返回。

**Files（三路正交写入集）:**
- **6A (`Model="inherit"`)**: `frontend/src/api/{account.ts,admin.ts,audit-module.ts,approvals.ts,gap-c.ts}`（含契约调整 `#11–#14` 审计统一查询、废弃 6 个角色覆盖函数改走 `PUT /api/v1/admin/roles/{id}/permissions`、`approvals/{id}/decide` 与 `initiator-confirm`）。
- **6B (`Model="inherit"`)**: `frontend/src/api/catalog.ts` 及导入溯源调用点（28 个目录接口 + 12 个导入 + 3 个溯源；含契约调整 `#27` 组合装改为 `POST /api/v1/catalog/bundles/deactivate`）。
- **6C (`Model="inherit"`)**: `frontend/src/api/finance.ts`（结算、对账、异常、利润、科目、汇率、费用映射、导出 24 个接口）。

- [x] **Step 1: 为三路导出 Function Signatures 与 OpenAPI `openapi.generated.ts` 兼容类型断言**
- [x] **Step 2: 在各文件内部按 `isRealModule(...)` 双轨适配 HTTP 请求与参数/响应结构映射（保留全部导出签名与页面零修改）**
- [x] **Step 3: 各路独立跑 `vue-tsc`、`eslint`、`vite build`，还原 `.d.ts`，解除联接并提交**
- [x] **Step 4: 主控对 6A/6B/6C 依次执行 `check_merge_guard.py` + 独立只读验收并合回 `stage2-fe-p0p1`**

---

### Task 7: Stage 2 隔离端口 `mock / real` 双跑验收与合入关账

**Files:**
- Create: `scripts/verify_fe_real_p0p1.py`（或等价双跑端到端脚本，校验 P0/P1 核心流在隔离后端真实接口与 mock 模式下行为一致）
- Modify: `docs/tasks/README.md`, `docs/PROJECT_MEMORY.md`

- [x] **Step 1: 在隔离端口（如后端 `18101`、前端预览 `18102`）启动指向隔离 SQLite 测试库的 FastAPI 与真实模式前端构建产物**
- [x] **Step 2: 跑通 `mock` 与 `real` 双跑验证（登录 → `auth/me` → 权限拦截 404/403 → SKU/组合装/导入 → 财务对账/审批决定/审计查询 → 401/登出取消在途请求）并确认万分位金额一致**
- [x] **Step 3: 关闭测试服务，跑全量前端检查（`vue-tsc`、`eslint`、`vite build`、还原 `.d.ts`）与 `check_merge_guard.py` 并通过独立只读验收**
- [ ] **Step 4: `--no-ff` 合回 `main`，更新 `PROJECT_MEMORY.md`（累计前端接入 61 页），解除联接并拆除工作树**

---

## Phase 3: Stages 3–11 滚动交付路线（每阶段开工前基于最新 `main` 生成精确 `PLAN.md`）

> 规则：进入以下任意阶段前，主控必须先读取当时 `main` 最新状态与对应设计/任务卡，生成该阶段的 `docs/tasks/<stage>/PLAN.md`（写死精确签名、路径与先红后绿测试），再派发 Subagent 按子包微批次执行；每个子包微批次通过 `check_merge_guard.py` 与只读验收后即 `--no-ff` 合入 `main` 并即时更新 `docs/PROJECT_MEMORY.md`。

- [x] **Task 8: Stage 3A — `P2-00` 仓库数据范围 `WarehouseScope`**（已合入 `main @ ecb8e116`）
  - 依据：[P2-00-whscope.md](p2/P2-00-whscope.md)、[08 §15.2](../design/08-后端模块与API设计.md)；
  - 交付：`crosserp.iam.scope` 新增 `WarehouseScope`、`PermissionService.warehouse_scope`、`apply_warehouse_scope`、`warehouse_contains`；实现店铺×仓库双维交集与未实现维度（`purchaseOrder` 等）`SCOPE_DIMENSION_UNIMPLEMENTED` 拒绝；迁移角色模板/用户仓库范围并扩充 `tests/guard/test_iam_matrix.py` 至 21 角色仓库维度；单块过检后合入 `main`。

- [x] **Task 9: Stage 3B — `P2-01` 订单、库存与物流（13 块，52 接口）**（串行，拆 2 个微批次合入）
  - [x] **微批次 3B-1（库存底座 5 块 23 接口，`0044`–`0048`）**：`P2-01-warehouse` → `P2-01-stockledger`（唯一 `post_stock_movement` 移动加权计算与负库存 `NEGATIVE_STOCK_DENIED`）→ `P2-01-invdoc`（入/出库与虚拟在途仓两段式调拨、全额红字冲销）→ `P2-01-count`（盘点 6 接口闭环）→ `P2-01-alert`（效期/安全库存预警）；已合入 `main @ 82d21b12`。
  - [x] **微批次 3B-2（订单与头程物流 8 块 29 接口，`0049`–`0052`）**：`3B-2a`（`order`/`orderexc`/`ship`/`return`，12 接口，迁移 `0049`–`0050`，已合入 `main @ d8fd20f9`）→ `3B-2b`（`carrier`/`shipment`/`tracking`/`freight`，17 接口，迁移 `0051`–`0052`，已合入 `main @ 34e15214`，`P2-01` 全包 13 块 52 接口闭环）。

- [x] **Task 10: Stage 3C — `P2-02` 补货、采购、通知与工作台（14 块，63 接口）**（全库 **120 张业务表**、后端累计 **270 个 `/api/v1` 接口**，隔离 SQLite 包级关账通过；MySQL 8.4 按路径 B 挂账，下一步进入 `Task 11: Stage 4 (FE-P2)`）
  - [x] **微批次 3C-1（采购供应商 8 块 32 接口，`0053`–`0057`）**：`supplier`（税号/银行卡字段脱敏）→ `contract` → `po`（外币采购强传正数 `rate`）→ `rfq`（`Rfq.send` 仅记 `not_sent` 与站内通知）→ `receipt`（部分收货/超收 `OVER_RECEIPT`，`0057` 建齐收退评对账 6 表）→ `preturn`（07 A-5.1 扣库存）→ `score`（90 日纯有理数加权）→ `statement`（北京月对账单，不生成应付）；已合入 `main @ 7de2c6ca`。
  - [x] **微批次 3C-2（补货通知工作台 6 块 31 接口，`0058`–`0060` + P2 包级关账）**：`demand`（`edc2897b`，`0058` 补货 3 表）→ `plan`（`20b4eb0c`，规范化 JSON `inputHash` 异步试算 Job 与安全库存联动预警）→ `notify`（`e7bdc0bf`，打通 `P1-02-issue` 转交真实站内通知）→ `notifyset`（`1199db76`，`0059` 4 表，密钥脱敏与 `NotifyChannel.test` 记 `not_sent`）→ `dash`（`f175781f`，过滤后计数）→ `reports`（`b408070c`，`0060` 2 表）；叠加 P2 全 115 接口 `21角色×AI` 矩阵、三路径一致性、跨模块集成闭环与 SQLite 迁移往返（全库 **120 张业务表**、**270 个 `/api/v1` 接口**，MySQL 8.4 按路径 B 挂账待专用服务器补验）。

- [x] **Task 11: Stage 4 — `FE-P2` 前端供应链、通知与工作台切换（累计接入 109 页 / 270 个 `/api/v1` 接口，详见 [FE-P2-PLAN.md](p2/FE-P2-PLAN.md)）**
  - 完成 `STAGE4_REAL_MODULES`（15 模块）及 `sales` / `inv` / `proc` / `logi` / `notify` / `dash` + `reports` 前端 service 层切换；落地契约调整 `#3–#4`、`#15–#18`、`#22` 及 `gap-b.ts` 12 键拆解；补齐三库通用 `uuid_text_match` 与 `buildSupplierContactSummary` 空别名保护；经 `scripts/verify_fe_real_p2.py` 隔离端口（`18111`/`18112`）`mock / real` 双跑端到端全绿收口（MySQL 8.4 按 D4 路径 B 挂账），下一步进入 `Task 12: Stage 5 (P3-BACKEND)`。

- [x] **Task 12: Stage 5 — `P3-BACKEND` 资金、总账、税务与数字孪生（86 接口）**（全库 **146 张业务表**、单链头 `0062_p3_tax_exp_twin`、后端累计 **356 个 `/api/v1` 接口** = P0+P1 155 + P2 115 + P3 86，隔离 SQLite 包级关账通过；MySQL 8.4 按 D4 路径 B 挂账，下一步进入 `Task 13: Stage 6 (FE-P3)`）
  - 先按当时 `main` 拆出 `p3/` 单功能卡；微批次串行交付 `P3-01`（AR/AP/核销/资金流水/日汇率、07 到岸分摊/暂估 GRNI/COGS 结转/期末结账与反结账/负库存例外审批、VAT 与出口退税、费用报销与预算，71 接口，强制所有写账走 `ledger/write_service.py` 且借贷逐分平衡）与 `P3-02`（孪生快照/偏差/独立副本沙盘推演，15 接口，凡具推演权角色可发起转草稿并重新过权限与审批）；完成 P3 包级验收合入 `main`。
  - [x] **微批次 Stage 5A（总账与资金成本 5 块 41 接口，`0061_p3_gl_fin_core`）**：完成 P3 全 10 卡入库、单链迁移 `0061`（全库 134 表）、`ledger/write_service.py` 唯一写账出口底座，并经 4 窗口滑动并发池交付 `vouchers`(10) / `funds`(10) / `cost`(8) / `statements-fx`(5) / `period-opening`(8) 共 41 接口（后端累计 311 接口，隔离 SQLite 全套门禁与独立验收通过；MySQL 8.4 按 D4 路径 B 挂账）。
  - [x] **微批次 Stage 5B（税务、报销预算与数字孪生 5 块 45 接口，`0062_p3_tax_exp_twin` + P3 包级关账）**：完成单链迁移 `0062`（全库 146 表）、`exp/scope.py` 数据范围助手、`undo_restore.py` 5 个中风险 24h 撤销注册，并经 4 窗口滑动并发池交付 `tax`(6) / `claims-policies`(9) / `loans-trips-budgets`(15) / `twin-state-drifts`(8) / `twin-scenarios`(7) 共 45 接口及 P3 全 86 接口 `21 角色×AI` 矩阵（356 接口）与三路径/唯一写账出口/推演零正式库写入闭环（MySQL 8.4 按 D4 路径 B 挂账）。

- [x] **Task 13: Stage 6 — `FE-P3` 前端财务总账与数字孪生切换（累计 152 页 / 356 接口，详见 [FE-P3-PLAN.md](p3/FE-P3-PLAN.md)）**
  - 完成 `STAGE6_REAL_MODULES`（19 模块）与统一审批决议底座 `_p3-approval.ts`，切换 `finance` / `fin-gl` / `fin-cost` / `gap-a` / `scoped-reads` / `twin`（15 接口）+ `dashboard`；落地契约调整 `#1–#2`、`#5–#6`（统一审批入口）；经 [verify_fe_real_p3.py](../../scripts/verify_fe_real_p3.py) 隔离端口 `18121/18122` 下 `mock / real` 双跑全绿验收（默认保持 `mock` 零回归；MySQL 8.4 按 D4 路径 B 挂账），下一步进入 `Task 14: Stage 7 (P4-00-SPIKE)`。

- [x] **Task 14: Stage 7 — `P4-00-SPIKE` DeerFlow SDK 独立 Worker 抛弃型技术探针**（实测选型报告详见 [09 P4 探针实测报告](../design/09-P4-DeerFlow-SDK-Worker探针实测报告.md)）
  - 在独立隔离环境完成三路实测（探针代码与临时 venv 已清理，零试验代码进入仓库）：实测 GitHub/PyPI 可达性与 `350` 包独立 `worker-venv`（禁跨次版本共享 `site-packages`），确立 `AgentRuntimeAdapter`（`DeerFlowSdkAdapter` vs `DeterministicWorkerAdapter`）解耦协议；验证词边界分词避坑 `crosserp_execute` 的零 bash/沙箱白名单、`authz_attributes` 与 `ActionDispatcher` 联动不可扩权、`ToolGuardMiddleware` 实时作废及 `cryptography==50.0.2` `AES-256-GCM` 密文轮换/零回显；实测 `18131` 本地确定性 `FakeOpenAISSE` 桩（两轮 `tool_calls` `32.4 ms`）并拍板选用原生 SQLAlchemy 三库通用 `agent_runs` / `agent_steps` / `agent_checkpoints`（替代 `langgraph-checkpoint-mysql`），下一步回交规划轮启动 `Task 15: Stage 8 (P4-BACKEND)` 拆卡。

- [x] **Task 15: Stage 8 — `P4-BACKEND` 智能体中心、知识库与平台集成（102 新接口，含 P0 2 接口共 104 P4 路径操作）**
  - 已拆出 [p4/PLAN.md](p4/PLAN.md) 与 `P4-01a/b/c/d`、`P4-02a/b`、`P4-03a` 单功能卡；分 `Stage 8A`（`P4-01` 54 新接口，迁移 `0063`，已合入 `main @ 9fc5ecff`）与 `Stage 8B`（`P4-02` 35 接口 + `P4-03` 13 接口 = 48 新接口，迁移 `0064`）交付全部 **102 新接口**（全库 **174 张业务表**、后端累计 **458 个 `/api/v1` 接口**），完成 P4 权限不扩权/通行证实时作废/密文表隔离与 AEAD 零回显/禁执行代码红线、`21 角色×AI` 全矩阵与三路径一致性隔离 SQLite 关账（MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验），下一步进入 `Task 16: Stage 9 (FE-P4)`。

- [x] **Task 16: Stage 9 — `FE-P4` 前端智能体中心、知识库与集成切换（累计 198 页 / 458 接口，详见 [FE-P4-PLAN.md](p4/FE-P4-PLAN.md)）**
  - 完成 `STAGE9_REAL_MODULES`（22 模块）与动态代理 `HttpAgentAdapter`（SSE 流式问答），切换 `agent` / `kb` / `integ` service 与 `gap-d` 智能体页面 `G04`/`G18–G26`、`gap-b` `INT01–INT05`（`HR`/`AM` 与 `W08`/`SYS19`/`SYS20` 保持 mock）；落地契约 `#9–#10`、`#19`、`#21`、`#23–#26`（模型与账套密钥只写不回显、`***` 掩码拦截）；经 [verify_fe_real_p4.py](../../scripts/verify_fe_real_p4.py) 隔离端口 `18125/18126/18127` 下 `mock / real` 双跑全绿验收（默认保持 `mock` 零回归；MySQL 8.4 按 D4 路径 B 挂账），下一步进入 `Task 17: Stage 10 (P5-BACKEND)`。

- [x] **Task 17: Stage 10 — `P5-BACKEND` 人事薪资、行政 CRM 广告与可插拔 IM 审批（77 接口，累计 535 / 535 收官）**
  - 先按 `S10-0` 底座拆出 [p5/PLAN.md](p5/PLAN.md) 与 `P5-01a`/`P5-02a`/`P5-02b`/`P5-03a` 单功能卡，完成 27 张新表与单链迁移 `0065_p5_hr_office_crm_ads_im`（全库 **201 张业务表**）、`im_approval_setting` 密文表权限隔离、`src/crosserp/hr/scope.py` 与 `undo_restore.py` 14 个 `medium` 24h 撤销注册；再经 4 窗口滑动并发池交付 `hr`(24) + `crm`(24) + `office`(15) + `ads`(6) + `im`(8) 共 **77 新接口**（全站后端累计 **535 / 535** 个 `/api/v1` 接口完成），并补齐 P5 四模块执行器与数据库 `ai_mode` 联动；完成全站 535 接口 `21 角色×AI` 矩阵、三路径一致性与薪资/IM 五重安全门控守卫的隔离 SQLite 包级关账（MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验），下一步进入 `Task 18: Stage 11 (FE-P5-FINAL)`。

- [x] **Task 18: Stage 11 — `FE-P5-FINAL` 全站收官、历史债务清理与终极回归（535 接口 + 237 页，详见 [FE-P5-PLAN.md](p5/FE-P5-PLAN.md)）**
  - 完成 `STAGE11_REAL_MODULES`（全站 **27** 模块）、契约调整 `#7–#8`、`#20`（全部 27 处契约收齐）、`src/types/gap-d.ts` 全部 12 个 `*Cents → *AmountMinor: Minor` 迁移、`gap-d.ts`/`gap-b.ts`/`crm.ts`/`ads.ts`/`foundation.ts`/`scoped-reads.ts` 全切真并根治 `src/crosserp/ads/service.py` `AdCampaign` 乐观锁同步缺陷；
  - 清理历史技术债：移除 `src/crosserp/api/routers/iam.py` 顶部 `# mypy: ignore-errors` / `# ruff: noqa` 并补齐全部静态类型；`src/crosserp/web/app.py` 升级为 `lifespan`（消除 `on_event` 废弃警告）并落地 `CROSSERP_LEGACY_JINJA_ENABLED` 受控收口开关与 `CROSSERP_FRONTEND_DIST_DIR` SPA 托管；
  - 执行全仓终极回归（535 OpenAPI 契约、201 全表授权、237 页 [verify_fe_real_p5.py](../../scripts/verify_fe_real_p5.py) `mock/real` 双跑全绿、`ruff`/`mypy` 0 错误、`check_merge_guard.py` 0 未豁免命中与隔离 SQLite 四路全仓 `pytest` 终极回归；MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验），更新 `PROJECT_MEMORY.md` 第 75 条收官。
