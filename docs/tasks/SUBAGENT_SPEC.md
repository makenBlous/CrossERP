# CrossERP 全周期 Subagent 编排与交付总控规范（SUBAGENT_SPEC）

> **状态：** 已批准生效（2026-11-27 maken 批准）  
> **基准快照：** `main @ 720017b`（2026-11-27 核实）  
> **适用范围：** CrossERP 剩余全部交付周期（`FIX-6` 关账 + `P2–P5` 后端开发 + `FE-P0P1` 至 `FE-P5-FINAL` 前端真实接口切换与全量验收）

---

## 1. 背景、定位与权威优先级

### 1.1 当前基线（核实至 `main @ 720017b`）

- **目标契约总规模**：
  - OpenAPI 草案（[`openapi-draft.yaml`](../design/08/openapi-draft.yaml)）共定义 **446 个路径、535 个 HTTP 操作**（[`08-后端模块与API设计.md`](../design/08-后端模块与API设计.md) 第 8.1 节业务分期表口径为 533 个，另含基础端点 2 个）。
  - 本体实体目录（[`ontology-entities.yaml`](../design/08/ontology-entities.yaml)）共登记 **166 个实体类型（含 13 个只读视图）**。
  - 前端 `pageCatalog` 共 **238 个页面 ID**，其中 236 个有效业务页面需要对接真实接口（当前缺少 `A04` 忘记密码与 `A05` 重置密码 2 个页面文件）。
- **已实现并合入 `main`**：
  - P0 底座（认证会话、IAM 权限与店铺数据范围、审批网关、哈希链审计与导出、中风险撤销、实体目录与动作执行器）以及 P1（商品主数据 `P1-01`、数据进入链路 `P1-02`、结算对账利润快赢 `P1-03` 24 接口）和 `DOC-P2`、`FIX-0～FIX-5` 已合入 `main`。
  - 量化现状：已注册 **155 个 `/api/v1` 操作（占 29.0%，`scripts/check_api_contract.py` 0 误差通过）**、**74 张业务表**、**45 个 Alembic 迁移**（单一 head 至 `0042_ing_issue_handler.py`）、**149 个测试文件（717 个测试函数）**。
- **待完成全集**：
  - **P1 质量收口**：`FIX-6`（P1 包级独立验收：64 接口的 `21 角色 × AI 开/关` 矩阵、三路径一致性与 MySQL 8.4/SQLite 双库迁移往返）。
  - **后端 P2–P5 业务与智能体**：剩余 **380 个 `/api/v1` 操作（占 71.0%）**，覆盖 18 个未建或部分落地的领域模块。
  - **前端真实接口切换**：`frontend/` 当前仍为 100% 本地 mock 原型（真实接口切换率 **0%**，`frontend/src/api/http.ts` 尚未创建），需将 236 个有效页面从 `src/mocks/` 逐步接入 `/api/v1`。

### 1.2 本规范定位、批准生效与现有规则同步覆盖

- **当前状态**：已批准生效（2026-11-27），相关覆盖声明已同步写入 [rules.md](rules.md)、[acceptance.md](acceptance.md) 与 [FIX-6-acceptance.md](p1/fix/FIX-6-acceptance.md)。
- 本规范是 CrossERP 后续采用 Antigravity 内置 `subagent` 编排机制进行全周期研发与验收的顶层工程规范。
- 本规范完全继承 [rules.md](rules.md) §1～§6 的安全边界、契约源头、唯一共用函数、禁止防御性编程与测试库隔离红线。
- **批准生效与旧规则覆盖条款（主控工程裁决）**：一旦 maken 批准本规范，主控将在紧接着的合入提交中把本文档状态改为「已批准生效」，并**同步在 [rules.md](rules.md)、[acceptance.md](acceptance.md)、[FIX-6-acceptance.md](p1/fix/FIX-6-acceptance.md) 顶部添加显式覆盖声明**，注明以下 4 项规则一律以 `SUBAGENT_SPEC.md` 为准（杜绝独立验收子代理按旧条文误判）：
  1. 执行器调度方式：内置 `invoke_subagent` / `send_message` 替代原外部 `grok CLI` 与 `%TEMP%\cx-pw\backend\start_task_grok.ps1`；
  2. 运行账本与报告路径：`%TEMP%\cx-pw\sdd\<stage>\` 替代旧 `%TEMP%\cx-pw\backend\` 任务卡约定；
  3. 工作树合入粒度：采用子包级微批次合入替代单块独立重开树；
  4. `D4` 数据库门控：按第 3 章与第 6.2 节确认后的 MySQL 8.4 供给规则执行。
- 规则优先级遵循 [README.md](README.md)：
  1. **maken 明确拍板**（含 [PROJECT_MEMORY.md](../PROJECT_MEMORY.md) 与本文第 3 章）；
  2. **安全边界**：权限、数据范围、审批、审计、幂等隔离、撤销、AI 风险档与密钥保护；
  3. **架构与契约设计**：[08 v4.1 设计](../design/08-后端模块与API设计.md)（含实体目录与 OpenAPI 草案）及 [07 设计](../design/07-成本记账与补货计划补齐.md)；
  4. **工程规范**：本规范（`SUBAGENT_SPEC.md`）与同步修订后的 [rules.md](rules.md)、[acceptance.md](acceptance.md)；
  5. **阶段与单功能任务文件**：`MASTER_PLAN.md`、各阶段子计划与 `docs/tasks/p*/*.md`。

---

## 2. 目标、非目标与反目标

### 2.1 目标（Goals）

1. **全周期分期随动交付**：以「后端分期交付 + 前端按期随动切换 + 期终 MySQL 8.4 关账」跑完从 `FIX-6` 到 `P5` 及全站 237 页回归的完整交付闭环。
2. **上下文隔离与可恢复研发流水线**：通过主控账本、单任务简报、代码门控（`check_merge_guard.py`）与独立只读验收（`research` subagent）保证质量不随会话长度退化。
3. **增量可演示且不破既有回归**：每期结束均产出端到端真实可点击的增量页面，同时保持前端默认 `VITE_API_MODE=mock` 模式 100% 回归稳定。

### 2.2 非目标（Non-Goals）

1. 不做多租户 SaaS（已定内网单法人多店铺，预留可空 `company_id`）。
2. 不做真实税务申报代办（仅做到税额计提、开票数据准备与出口退税单证齐套跟踪）。
3. 演示阶段不阻塞于真实第三方商用凭证（Amazon SP-API / Shopify / 领星真实凭证、真实银行通道、正式会计科目编码在核实前均按演示默认值及确定性沙盒契约桩运行，并显式标注「真实使用前需核实」）。
4. v1.0 前不发布 PyPI、容器镜像或公开 Release；未经 maken 明确单次授权绝不执行 `git push`、打 tag 或重写已推送历史。

### 2.3 反目标（Anti-Goals：即使代码能跑也视为失败的红线）

1. **禁止防御性编程**：禁止使用 `.get(key, 默认值)`、`getattr(obj, "x", 默认)`、`or {}`、`or []`、宽泛 `try/except` 吞错、静默 `return`、可选兼容开关或双轨 fallback 掩盖契约与数据缺失。
2. **禁止放松安全测试**：严禁为让测试通过而删除、放宽或 `skip` / `xfail` 任何权限、数据范围、审批、审计、幂等、撤销、风险档或密钥断言。
3. **禁止绕过平台共用入口**：严禁绕过 `PermissionService`、`make_action_dispatcher`、`ApprovalGateway`、`AuditRecorder` 或 `ledger/write_service.py` 在业务模块自写第二套实现。
4. **禁止 AI 越界**：严禁 AI 参与金额计算、严禁使用浮点数算钱（统一 `Money = {amountMinor: int, currency}` 万分位整数 `SCALE=10000`）、严禁给 AI 开启任何代码/bash/沙箱/Docker 执行能力。
5. **禁止契约倒推与过程垃圾入库**：严禁从前端 mock 假数据结构倒推后端契约；严禁在仓库内提交 `docs/superpowers/`、`_task/`、`last.txt` 等过程文件。
6. **禁止环境越界**：任何测试、迁移、脚本严禁读取/修改/移动/删除 `~/.crosserp/`（除人工/授权里程碑重建 `data.db` 的明确步骤）、`.env`、`CrossERP演示密码.txt`，严禁占用禁用端口（`5173`、`8000`、`4173`、`4184`）。

---

## 3. 已拍板核心决策汇总（maken 2026-11-27 正式拍板）

1. **两级规划粒度**：先编写覆盖全剩余周期的顶层总控规范（本文）与主实施计划（[MASTER_PLAN.md](MASTER_PLAN.md)）；每进入具体业务/联调阶段开工前，主控再基于当时的 `main` HEAD 生成该阶段精确到文件路径、函数签名与失败测试的阶段执行子计划。
2. **前后端协同节奏（按期随动闭环）**：在 `FIX-6` 正式关闭 P1 后紧接启动 `FE-P0P1`（建立 `http.ts` 并切通首批 61 页）；此后 `P2` → `P3` → `P4` → `P5` 每完成一期后端合入，紧跟当期前端切换与 `mock/real` 双跑验收（累计真实页数按 `61 → 109 → 152 → 198 → 237` 推进）。
3. **数据库验证门控（原 `D4` 定案：路径 B，专用服务器部署 MySQL 8.4）**：日常单功能子块在 Subagent 开发与单块验收时仅使用秒级临时隔离 SQLite；每期收尾门控探测 `%TEMP%\cx-pw\backend\mysql84\test-url.txt`（或环境变量 `CROSSERP_MYSQL_TEST_URL`）：若专用服务器 MySQL 8.4 已配置连接串，立即按 §6.2 标准 3 步创建一次性独立库跑迁移往返与 `-m db` 关账；在专用服务器就绪前，允许凭隔离 SQLite 全套 `21 角色×AI` 矩阵、三路径一致性与 `tests/integration/test_migrations.py` 迁移往返放行进入下一阶段，验收报告如实标注 `MySQL 8.4: 未验证（待专用服务器部署就绪后补验）`，并在 [PROJECT_MEMORY.md](../PROJECT_MEMORY.md) 持续挂账追踪。
4. **接口规模与业务边界定案**：
   - 正式追认 `DOC-P2` 为盘点补齐 4 个接口后 P2 总接口数定为 **115 个**（全仓 OpenAPI 共 **535 个**操作）；
   - P3-02「数字孪生推演转草稿」对所有具备推演权限的角色开放，转草稿时每条目标动作按发起人当前权限与审批规则重新校验，不限死仅主管可用；
   - P4-01 正式铺开前单设抛弃型技术探针阶段 `P4-00-SPIKE`，实测 DeerFlow SDK 独立 worker 嵌入、禁用 bash/沙箱、子智能体 `authz_attributes` 透传与 MySQL 8.4 状态持久化兼容性。
5. **Subagent 编排架构**：采用**方案 C（混合双模编排）**。

---

## 4. Subagent 编排架构与方案对比

### 4.1 候选方案评估与选择理由

| 方案 | 运作模式 | 优点 | 缺点与淘汰原因 |
| :--- | :--- | :--- | :--- |
| **方案 A：全流程单阶段树串行** | 所有后端、前端、测试块均在单一阶段工作树内按序逐块完成 | Alembic 单链零冲突、上下文控制最稳 | 完全放弃前端多模块、独立测试文件可并行的吞吐红利 |
| **方案 B：全量波次并行多树合流** | 按依赖波次同时派生多个并行工作树修改后端模块，末期手工合流 | 理论并发度最高 | 后端模块高度集中修改 `db/schema.py`、`grant_*.sql` 与线性迁移链，并行开发必致迁移分叉与大规模冲突返工 |
| **方案 C（选定）：混合双模编排** | **后端垂直业务块串行保单链；零迁移且写集完全正交的任务受控并行（2～3 路）** | 从根源杜绝迁移分叉与共享层踩踏，同时在前端多模块切换和独立测试编写时获得并行加速 | 需要主控在派发前执行严格的写集正交准入检查 |

### 4.2 方案 C 串行/并行准入判据（硬规则）

- **强制串行通道（Serial Track，并发度 = 1）**：
  凡任务触碰以下任一文件或目录，必须在阶段主工作树 `D:\make\write\work\CrossERP-wt\<stage>` 中严格串行执行；上一块通过独立只读验收并提交后，下一块直接接续最新 HEAD 与单一 Alembic 迁移头：
  1. 数据库与迁移：`src/crosserp/db/schema.py`、`src/crosserp/db/migrations/versions/*`、`scripts/sql/grant_*.sql`；
  2. 契约与本体目录：`src/crosserp/ontology/catalog/ontology-entities.yaml`、`docs/design/08/*`、`frontend/src/types/openapi.generated.ts`；
  3. 后端平台与治理共享层：`src/crosserp/platform/*`、`src/crosserp/iam/*`、`src/crosserp/api/__init__.py`、`src/crosserp/api/metadata.py`、`src/crosserp/api/idempotency.py`、`src/crosserp/api/errors.py`、`src/crosserp/approval/*`、`src/crosserp/audit/*`、`src/crosserp/ledger/write_service.py`；
  4. 前端通信与全局状态底座：`frontend/src/api/http.ts`、`frontend/src/api/mock-client.ts`、`frontend/src/stores/*`、`frontend/package.json`。
- **受控并行通道（Parallel Track，并发度 = 2～3）**：
  仅当一组待执行任务**同时满足**以下两个条件时方可使用 `invoke_subagent(..., Workspace="share")` 从当前阶段树 HEAD 派生并行执行：
  1. 零数据库迁移变更、零共享平台层修改；
  2. 各并行任务的写入文件集合两两完全正交（Disjoint Write Set，例如 `FIX-6` 中彼此独立的矩阵测试文件与三路径测试文件；或前端 `http.ts` 与类型底座冻结后互相独立的业务域 `frontend/src/api/<module>.ts` 及其对应模块测试）。
  - **运行时物理机制与联接保护（主控工程裁决）**：`invoke_subagent(..., Workspace="share")` 创建的是共享底层 Git 对象库的**独立工作副本目录**（各并行子代理拥有独立目录与独立 Git 索引，不存在同一目录抢占 `.git/index.lock` 问题）。若并行子代理需运行前端 `vue-tsc` / `eslint` / `vite build`，开工第一步须在**其自身的 `share` 工作副本内**创建 `frontend\node_modules` 目录联接（`cmd /c mklink /J <share_wt>\frontend\node_modules D:\make\write\work\CrossERP\frontend\node_modules`），提交前还原自动生成的 `.d.ts` 文件，任务结束退出前必须执行 `cmd /c rmdir <share_wt>\frontend\node_modules` 解除联接；各并行块独立通过只读验收后，由主控无冲突拣选/合回阶段工作树。

### 4.3 工作树生命周期、微批次合入与 Windows 联接安全

- 阶段工作树统一在仓库外创建：`git worktree add --detach D:\make\write\work\CrossERP-wt\<stage> main`（禁止创建命名任务分支，禁止直接在主工作区 `D:\make\write\work\CrossERP` 编码）。
- **严禁代码阶段并发**：不同后端或前端代码阶段严格按依赖顺序推进，不得同时跑两个会改写业务代码的工作树（仅只读核查或抛弃型探针 `Stage 7: P4-00-SPIKE` 不合入业务代码，可独立运行）。
- **子包级微批次合入（Sub-Stage Batch Merge，消除长树积压）**：体量大的阶段（如 `Stage 3: P2-BACKEND` 含 28 块）不攒到整期 28 块写完才合回 `main`，而是拆为若干**子包微批次**（如 `P2-00` 1 块 → `P2-01` 库存组 → `P2-01` 订单物流组 → `P2-02` 采购组 → `P2-02` 补货通知工作台组，每批 1～7 个紧耦合块）。每完成一个子包微批次并通过检查，即 `--no-ff` 合回 `main`、即时更新 [PROJECT_MEMORY.md](../PROJECT_MEMORY.md) 与进度表；全期最后一个子包合入时叠加执行该期的 MySQL 8.4 与全套包级关账验收。
- 前端阶段需要运行类型检查或打包时，使用 Windows 目录联接复用主仓依赖：`cmd /c mklink /J D:\make\write\work\CrossERP-wt\<stage>\frontend\node_modules D:\make\write\work\CrossERP\frontend\node_modules`，禁止运行 `pnpm install`。
- 拆除任何工作树前，**必须先检测并解除联接**：`cmd /c rmdir <wt>\frontend\node_modules`，确认联接已移除后方可执行 `git worktree remove <path>`（严禁加 `--force`）。

---

## 5. 三角色职责、通信契约与防失忆账本

### 5.1 运行工作区与防失忆账本（SDD Ledger）

主控在仓库外 `%TEMP%\cx-pw\sdd\<stage>\` 维护当前阶段的运行账本与契约文件（绝不放入仓库目录）：
- `progress.md`：首行固定为 `# SDD Ledger — Stage: <stage> | Base: <main_sha>`。记录阶段工作树路径、每个 Task 的 `BASE` / `HEAD` SHA、实现与审查 Subagent 的 `conversationId`、门控脚本退出码、以及主控针对计划边界做出的裁决记录（格式：`Ruling: <裁决内容> — <原因> — <误判成本>`）。会话发生压缩后以 `progress.md` 与 `git log` 为唯一真相恢复点。
- `task-<N>-brief.md`：单任务简报，包含所属阶段位置、精确文件路径与函数签名、上下游接口契约、必用共用函数、先红后绿测试要求及验证命令。
- `task-<N>-report.md`：实现子代理写入的完整实施自检报告。
- `task-<N>-accept.md`：独立只读验收子代理写入的六段式验收报告。

### 5.2 主控编排者（Coordinator）

- **精简派发**：每次派发 `invoke_subagent` 只传递 `task-<N>-brief.md` 路径、上下游接口签名与隔离库路径，严禁粘贴跨任务历史流水账或整份 `MASTER_PLAN.md`。
- **连续调度与 4 类停机条件**：同一阶段内任务间自动连续推进，不在任务之间暂停询问用户；仅在触发以下 4 类情形之一时立即停机并向 maken 汇报：
  1. 遇到不可逆或越界操作（删除非临时数据、触碰 `~/.crosserp/`、`git push` 等）；
  2. 发现仓库既有设计与 `08 v4.1` / `OpenAPI` / `ontology-entities.yaml` 存在不可调和的契约冲突；
  3. 需要改动安全边界或新增未在设计目录登记的权限点；
  4. 遇到环境硬阻塞（如期终无法启动或连接 MySQL 8.4）或单块连续返工满 4 轮仍未收敛。

### 5.3 实现子代理（Implementer：`TypeName="self"`）

- **禁止套娃**：实现子代理严禁再调用 `invoke_subagent` 派生子代理或自建审查员。
- **显式模型分级**：
  - 单文件机械改造、契约字段补齐或纯测试数据拼装显式传 `Model="flash"`；
  - 涉及多文件状态机、事务、数据范围、金额精度或复杂前端契约适配的任务使用 `Model="inherit"`（关键疑难核心块可显式用 `Model="pro"`）。
- **单块 TDD 闭环**：
  1. 读取 `task-<N>-brief.md` 及相关文件；
  2. 编写先红后绿测试，在隔离库运行确认按预期失败（记录失败原因）；
  3. 编写最小确定性代码（遵守禁止防御性编程与平台层唯一入口）使测试转绿；
  4. 运行块级必查门控（`ruff format --check .`、`ruff check .`、`mypy src`、模块相关 `pytest`、`check_api_contract.py`、`check_grants_cover_all_tables.py`、`check_doc_links.py`）；
  5. 若涉及前端构建，构建后必须还原 `frontend/auto-imports.d.ts`、`frontend/components.d.ts`、`frontend/typed-router.d.ts` 的无意义自动变更；
  6. 使用 `git commit -F <UTF-8说明文件>` 提交中文 Conventional Commit（仅暂存本任务相关文件）；
  7. 将详细证据写入 `task-<N>-report.md`，对话回复只返回状态（`DONE` / `DONE_WITH_CONCERNS` / `NEEDS_CONTEXT` / `BLOCKED`）、提交 SHA、一行测试统计及遗留风险。

### 5.4 独立只读验收子代理（Reviewer：`TypeName="research"`）

- 运行在只读沙箱中，且不得复用实现子代理的会话。
- **输入**：`task-<N>-brief.md`、`task-<N>-report.md`、完整 `git diff <BASE>..<HEAD>`、`uv run python scripts/check_merge_guard.py --base <BASE> --head <HEAD>` 输出及同类参照模块。
- **输出**：严格按 [acceptance.md](acceptance.md) §3.3 六段式结构写入 `task-<N>-accept.md`（结论只能为 `通过` 或 `不通过`，无「有条件通过」）：
  - 逐条核对验收标准与测试覆盖；
  - 逐条判定 `check_merge_guard.py` 命中项（仅「误报」或「改得更严/原样迁移」可豁免，安全断言放松一律不通过）；
  - 横向比对共用函数（`store_scope` / `warehouse_scope`、`api_endpoint`、`make_action_dispatcher`、`ApprovalGateway`、`AuditRecorder`、`PermissionService.serialize`）。
- **返工环控制**：结论为 `不通过` 时，同一会话存活期内优先使用 `send_message` 唤醒**原实现子代理**带着 `task-<N>-accept.md` 的返工清单在当前提交链追加新提交修复（禁止 `amend`/`rebase`/`reset --hard`）；若发生跨会话恢复或原实现子代理不可达，主控直接派发新的 `self` 实现子代理读取 `task-<N>-brief.md` 与 `task-<N>-accept.md` 基于当前 `HEAD` 追加修复提交。最多 3 轮常规修复，第 4 轮升级高阶模型后仍不通过即停机上报 maken。

---

## 6. 数据库、环境与测试隔离标准作业程序（SOP）

### 6.1 日常开发与单块测试隔离（SQLite）

- 每次运行 `pytest`、`alembic` 或 `crosserp` 命令，必须在同一条命令内显式绑定隔离环境变量，确保绝不读写 `~/.crosserp/`：
  - `HOME` 与 `USERPROFILE`（或文件根目录配置）指向 `%TEMP%\cx-pw\sdd\<stage>\home-<task>`；
  - `CROSSERP_DATABASE_URL` 与 `CROSSERP_MIGRATE_DATABASE_URL` 统一指向 `sqlite:///%TEMP%/cx-pw/sdd/<stage>/db/task-<N>.db`。

### 6.2 期终 MySQL 8.4 关账 SOP（路径 B：专用服务器条件接入与挂账补验）

- **环境约定**：MySQL 8.4 LTS 统一部署在专用测试服务器，不强求本机安装 Docker 或 `mysqld.exe`（2026-11-27 实测本机无 Docker 与 MySQL 实例）。
- **期终门控分流规则**：
  1. 若已配置环境变量 `CROSSERP_MYSQL_TEST_URL` 或 `%TEMP%\cx-pw\backend\mysql84\test-url.txt`（指向专用服务器 MySQL 8.4 实例），则按下面 3 步创建一次性独立测试库跑通迁移往返与 `-m db` 关账；
  2. 若上述连接串尚未配置或专用服务器尚未就绪，允许先凭隔离 SQLite 全套 `21 角色×AI` 矩阵、三路径一致性与 `tests/integration/test_migrations.py` 迁移往返放行进入下一阶段；验收报告中必须如实记录 `MySQL 8.4: 未验证（待专用服务器部署就绪后补验）`，并在 [PROJECT_MEMORY.md](../PROJECT_MEMORY.md) 持续挂账追踪，待专用服务器就绪后统一补验关账。
- **可用时的标准化测试流程（3 步）**：
  1. 读取 `CROSSERP_MYSQL_TEST_URL` 或 `%TEMP%\cx-pw\backend\mysql84\test-url.txt`，校验参数包含 `?charset=utf8mb4` 且服务端确认为 MySQL `8.4.x`、`character_set_server=utf8mb4`、`STRICT_TRANS_TABLES`；
  2. 创建一次性独立库 `CREATE DATABASE crosserp_gate_<stage>_<short_sha> CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;`；
  3. 依次执行 `uv run alembic upgrade head && uv run alembic downgrade base && uv run alembic upgrade head`、`uv run pytest -q -m db` 及当期全量包级测试，收集证据后执行 `DROP DATABASE` 销毁临时库。

### 6.3 端口与本地演示库 `data.db` 管控

- **端口白名单**：联调、双跑和自动化服务进程仅允许使用 `18100–18999` 区间按阶段/任务分配的空闲本地端口，测试结束后立即销毁进程；严禁触碰 `5173`、`8000`、`4173`、`4184`。
- **演示库 `data.db` 重建时机**：仅在 **Stage 1（`P1-CLOSE`）** 及后续阶段合入 `main` 且授权里程碑完结时，将 `~/.crosserp/data.db` 按时间戳重命名备份（不删除），再按 `main` 最新迁移与演示种子重建。其余任何开发与测试任务禁止触碰该目录。

---

## 7. 前端按期随动切换架构规范

依据 [`frontend/docs/对接真实接口.md`](../../frontend/docs/对接真实接口.md) 与 [08 第 8.2 节](../design/08-后端模块与API设计.md)，前端切换按以下统一架构随每期后端滚动落地：

### 7.1 双轨开关与统一 HTTP 适配层

- 新建 `frontend/src/api/http.ts` 与模块开关判断函数 `isRealModule(moduleKey)`：
  - 环境变量：`VITE_API_MODE=mock|real`（默认保持 `mock`，确保静态演示与已有 mock 回归测试零破坏）；`VITE_API_REAL_MODULES` 以逗号分隔列出已启用真实接口的模块键（如 `auth,platform,iam,audit,catalog,ingest,fin`）。
  - `http.ts` 集中封装：`credentials: 'include'`、`X-CSRF-Token` 读取与传递、所有非幂等 `POST` 自动注入 UUID `Idempotency-Key`、后端统一错误体 `{code, message, details, requestId}` 到 `FlowError` 的映射、401 会话失效跳转登录。
- 保持 `src/pages/**` 页面组件与 `src/api/*.ts` 导出函数签名/返回类型稳定，只在其内部依据 `isRealModule` 分流调用 `http.*` 或原 `src/mocks/services/*`。

### 7.2 分层契约防漂移校验（零新 npm 依赖方案）

- 鉴于 `frontend/package.json` 未安装 `openapi-typescript` 且严禁执行 `pnpm install` 破坏目录联接，**不在前端新增任何 npm 依赖**；改为在 `Stage 2 (FE-P0P1)` 编写 Python 零新依赖生成器 `scripts/export_openapi_ts.py`（基于后端已有 `PyYAML` 直接读取 [`openapi-draft.yaml`](../design/08/openapi-draft.yaml) 的具名请求/响应 Schema、`Money` 与 `ErrorCode`），生成 `frontend/src/types/openapi.generated.ts`。
- **分层校验策略（兼顾 P0/P1 历史路由器现状）**：
  1. 实查 P0/P1 已有路由器（`src/crosserp/api/routers/`）多数返回 `-> dict[str, Any]` 而未声明 `response_model=`，且 `openapi-draft.yaml` 中部分列表接口仍用泛化 `Page`/`Record`。本规范**不返工重写 P0/P1 已有 155 个路由函数签名**：对草案中已定义具名 Schema 的接口（请求体、具名详情响应、`Money`、`ErrorCode`），在 `vue-tsc --noEmit` 中强制执行编译期类型兼容断言；对泛化响应接口，由 §7.4 `mock / real` 双跑自动化测试对真实 JSON 字段与 `src/types` 执行运行时结构一致性断言。
  2. P2–P5 新增后端路由在可行处优先声明强类型 Pydantic 请求/响应模型，与草案保持同步。

### 7.3 27 处契约调整、11 个占位函数与缺失页分期归属

| 前端阶段 | 缺失页与底座建设 | 契约调整编号（对应 `对接真实接口.md` §3） | 占位函数与类型清理 |
| :--- | :--- | :--- | :--- |
| **`FE-P0P1`** | 搭建 `http.ts` + 模块开关 + `openapi-typescript` 类型生成；补齐 `A04`（忘记密码）、`A05`（重置密码）；`auth/me` 与 `workflow/rules/resolve` 会话对接 | `#11–#14`（审计/安全日志统一接口）、`#27`（组合装改为 `POST /catalog/bundles/deactivate`） | 移除/废弃 6 个角色覆盖函数（改走 `PUT /admin/roles/{id}/permissions`） |
| **`FE-P2`** | P2 供应链、物流、通知、工作台页面接入 | `#3–#4`（采购单审批统一走 `/approvals/{id}/decide`）、`#15–#18`（站内消息与通知规则）、`#22`（工作台汇总） | 拆解 `gap-b.fetchGapBPage` / `gap-b.submitGapBAction` 至具体 `inv`/`proc`/`logi` 接口 |
| **`FE-P3`** | P3 总账、成本、税务、费用预算与孪生推演页面接入 | `#1–#2`（报销与凭证审批统一入口）、`#5–#6`（到岸成本凭证与反结账审批统一入口） | 对齐孪生推演副本展示与转草稿确认交互 |
| **`FE-P4`** | P4 智能体中心、模型配置、知识库与平台集成页面接入 | `#9–#10`（Agent 建议统一走 `POST /agent/suggestions`）、`#19`（平台授权）、`#21`（知识库按绑定空间过滤）、`#23–#26`（合并 AI 模式 `PUT /agent/mode` 与自主策略 `PATCH /agent/autonomy-policies/{id}`） | 建立模型密钥只写不回显交互及 Agent 每日摘要撤销组件 |
| **`FE-P5-FINAL`** | P5 人事薪资、行政、CRM、广告、IM 设置接入与全站总回归 | `#7–#8`（请假与算薪审批统一入口）、`#20`（部门列表 `GET /hr/departments`） | 拆解 `gap-d.fetchGapDRecords` / `saveGapDOperation`；完成 `src/types/gap-d.ts` 中 `*Cents` 到万分位 `Money.amountMinor` 适配迁移 |

### 7.4 `mock / real` 双跑验收标准

每期前端阶段完成切换后，必须在隔离端口同时启动前端构建预览与指向临时隔离 SQLite 后端的 FastAPI 服务，执行自动化联调验证集（脚本/Playwright 或无头接口流），比对当期模块在 `mock` 与 `real` 两种模式下核心流程的业务结果、金额精度（万分位无浮点）、404/403 权限拦截、409 版本冲突、高风险待审状态及审计记录一致性；双跑全部通过且默认 `mock` 模式全量检查（`vue-tsc`、`eslint`、`vite build`）无回归方可通过。

---

## 8. 全剩余周期 11 阶段里程碑路线图

```text
Stage 1 (P1-CLOSE) ─→ Stage 2 (FE-P0P1, 61页)
        │
        └─→ Stage 3 (P2-BACKEND, 115接口) ─→ Stage 4 (FE-P2, 累计109页)
                    │
                    └─→ Stage 5 (P3-BACKEND, 86接口) ─→ Stage 6 (FE-P3, 累计152页)
                                │
                                ├─→ Stage 7 (P4-00-SPIKE: DeerFlow探针)
                                │           │
                                └───────────┴─→ Stage 8 (P4-BACKEND, 102+1接口) ─→ Stage 9 (FE-P4, 累计198页)
                                                        │
                                                        └─→ Stage 10 (P5-BACKEND, 77接口) ─→ Stage 11 (FE-P5-FINAL, 累计237页)
```

| 阶段 | 前置依赖 | 核心范围与交付物 | 接口 / 页数增量 | 编排通道策略 | 期终关账门控 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Stage 1: `P1-CLOSE`** | `main @ 720017b` | 执行 [FIX-6-acceptance.md](p1/fix/FIX-6-acceptance.md)：P1 64 接口 `21 角色×AI` 矩阵测试、三路径一致性测试、隔离库迁移往返与演示 `data.db` 备份重建 | 关账已有 P0+P1（155 接口） | **并行**：矩阵测试文件 vs 三路径测试文件写集正交可并行 | 按第 6.2 节确定路径跑迁移往返与 `-m db` + 独立只读验收 |
| **Stage 2: `FE-P0P1`** | `Stage 1` | 前端 `http.ts` + 模块开关 + `scripts/export_openapi_ts.py` + `A04/A05` + P0/P1 接口接入 | 前端 **0 → 61 页**（接通 155 接口） | **先串行底座，后并行模块**：`http.ts`/store 串行冻结；各独立 `src/api/*.ts` 并行切换 | `vue-tsc`、`eslint`、`vite build`、`mock/real` 双跑全绿 |
| **Stage 3: `P2-BACKEND`** | `Stage 2`（避免与前端同改代码并发） | `P2-00` 仓库范围 → `P2-01` 订单/库存/物流（13 块）→ `P2-02` 供应商/采购/补货/通知/工作台（14 块） | 后端 **+115 接口**（累计 270） | **强制串行 + 子包微批次合入**：按依赖拓扑逐块推进，保单一迁移头，每 1～7 块子包过检即合入 `main` | 迁移往返 + `-m db` + P2 `21角色×AI` & 三路径验收 |
| **Stage 4: `FE-P2`** | `Stage 3` | P2 供应链、物流、站内通知与工作台切换；`gap-b` 拆分 | 前端 **61 → 109 页** | **并行**：按 `sales`/`inv`/`proc`/`logi`/`notify`/`dash` 分模块并行 | `vue-tsc`、`eslint`、`vite build`、`mock/real` 双跑全绿 |
| **Stage 5: `P3-BACKEND`** | `Stage 4` | 开工前先拆单功能卡；交付 `P3-01`（AR/AP/核销/资金/日汇率、07 成本总账与反结账/负库存例外、税务、报销预算，71 接口）+ `P3-02`（数字孪生与推演，15 接口） | 后端 **+86 接口**（累计 356） | **强制串行 + 子包微批次合入**：账务核心强制复用 `ledger/write_service.py` | 迁移往返 + `-m db` + 借贷逐分平衡 & 推演无正式库写入证明 |
| **Stage 6: `FE-P3`** | `Stage 5` | P3 财务总账、成本报销、税务与数字孪生前端切换 | 前端 **109 → 152 页** | **并行**：分财务/税务/报销/孪生模块并行切换 | `vue-tsc`、`eslint`、`vite build`、`mock/real` 双跑全绿 |
| **Stage 7: `P4-00-SPIKE`** | `Stage 1`（只读探针，可与 Stage 5 错峰） | 抛弃型技术探针：检测 GitHub 连通性（或本地 wheel 缓存）、实测 DeerFlow SDK 版本、独立 venv 共享 `crosserp` 包（可编辑/workspace）、禁 bash/沙箱、`authz_attributes` 透传、守卫拦截、本地 Fake OpenAI SSE 桩及 MySQL 8.4 checkpoint 兼容性 | 0（产出实测选型报告） | **单块独立工作树**（不合入业务代码，只回写 P4 设计决策） | 实测日志与版本锁定结论写入 `docs/design/` 与记忆 |
| **Stage 8: `P4-BACKEND`** | `Stage 6` & `Stage 7` | 拆卡后交付 `P4-01`（独立 worker、通行证、模型密钥、5 工具、每日摘要，54 新接口；测试使用确定性 Fake OpenAI SSE 桩）+ `P4-02`（知识库与新人上手，35 接口）+ `P4-03`（Amazon/Shopify/领星 & 金蝶/用友，13 接口，沙盒契约测试桩） | 后端 **+102 接口**（累计 458，含 P0 撤销共 P4 口径 103） | **强制串行 + 子包微批次合入** | 迁移往返 + `-m db` + 通行证即刻作废/禁止扩权/无代码执行红线全过 |
| **Stage 9: `FE-P4`** | `Stage 8` | P4 智能体中心、模型设置、知识库与集成中心切换 | 前端 **152 → 198 页** | **并行**：按 `agent`/`kb`/`integ` 模块并行切换 | `vue-tsc`、`eslint`、`vite build`、`mock/real` 双跑全绿 |
| **Stage 10: `P5-BACKEND`** | `Stage 9` | 拆卡后交付 `P5-01`（HR 薪资，24 接口）+ `P5-02`（行政 15 + CRM 24 + 广告 6，45 接口）+ `P5-03`（可插拔 `ApprovalChannel` 标准接口 + 签名回调验签器 + 确定性沙盒测试桩，8 接口） | 后端 **+77 接口**（累计 **535**，覆盖全表） | **强制串行 + 子包微批次合入** | 迁移往返 + `-m db` + 薪资字段脱敏 & IM 防重放/验签全过 |
| **Stage 11: `FE-P5-FINAL`** | `Stage 10` | P5 前端切换（HR `*Cents → amountMinor`、`gap-d` 拆分）；清理 `iam.py` 静态忽略标记与旧 Jinja 路由收口；全站终极回归 | 前端 **198 → 237 页**（236 业务页 + 2 说明页口径对齐） | **先并行模块切换，后串行全站收口** | **535 接口 + 237 页 + 双库迁移 + 密钥扫描 + `ruff/mypy/vue-tsc`** 全绿 |

---

## 9. 留给阶段子计划与实现者的裁量空间（及主控工程裁决清单）

### 9.1 滚动细化原则

- **主实施计划（`MASTER_PLAN.md`）**负责锁定阶段划分、先后依赖、串并行队列与**当前紧邻阶段（`Stage 1: P1-CLOSE`）的即时可执行拆解**。
- **阶段执行子计划（`docs/tasks/<stage>/PLAN.md`）**：在进入 `Stage 2` 至 `Stage 11` 的每一阶段开工前，由主控基于当时最新的 `main` HEAD 生成该阶段子计划（例如 P3–P5 需先按当时的 `main` 与 `08` 接口表拆出单功能卡，再生成子计划），精确锁死每块涉及的文件路径、接口签名、失败测试名称与验收命令。

### 9.2 留给实现者的合理自主裁量项

在不违背 `08 v4.1` 契约、OpenAPI Schema、`rules.md` 唯一共用函数与禁止防御性编程的前提下，实现 Subagent 可自主决定：
- 领域服务内部的私有辅助函数拆分、SQLAlchemy 查询构建与索引设计（遵守字符串索引列 ≤ 255、时间存 UTC、金额 `Money4`）；
- 单块测试文件内部夹具（fixtures）的组织结构与参数化方式；
- 前端 `src/api/*.ts` 内部适配转换私有 helper 命名（不得更改导出函数签名或页面组件）；
- 联调测试在 `18100–18999` 端口区间内的具体可用端口动态选取。

### 9.3 主控工程裁决清单（供审阅确认）

为保证流程可无阻塞自动化推进，主控在规范中对未明言的工程细则作出以下裁决（如有异议请指出）：
1. **文档存放路径**：沿用 `docs/tasks/` 唯一任务源，不使用曾被清理的 `docs/superpowers/` 目录，总控规范定名为 `docs/tasks/SUBAGENT_SPEC.md`，主实施计划定名为 `docs/tasks/MASTER_PLAN.md`。
2. **批准生效后同步更新旧规则**：一旦 `SUBAGENT_SPEC.md` 获批，主控在同一提交中同步于 `rules.md`、`acceptance.md`、`FIX-6-acceptance.md` 顶部写入覆盖声明，确保独立验收代理口径完全统一。
3. **工作区外临时账本路径**：将原 `grok` 使用的 `%TEMP%\cx-pw\backend\` 旁新设 `%TEMP%\cx-pw\sdd\<stage>\` 作为 Subagent 账本、简报、报告与隔离 SQLite 目录，不与历史残留文件混放。
4. **`Workspace="share"` 联接保护与子包微批次合入**：并行 `share` 派生树内按需独立创建并拆除 `frontend\node_modules` 目录联接；大阶段（如 P2）按子包微批次 `--no-ff` 合入 `main` 并即时更新记忆，且严禁多个代码阶段并行修改业务代码。
5. **前端契约生成零新 npm 依赖**：不运行 `pnpm install` 安装 `openapi-typescript`，改由 `scripts/export_openapi_ts.py`（Python 零新依赖）生成契约类型，结合编译期具名 Schema 校验与 `mock/real` 双跑运行时结构断言；不返工重写 P0/P1 已有 155 个路由签名。
6. **返工上限与跨会话回退**：单块独立只读验收优先通过 `send_message` 唤醒原代理修复，不可达时新开 `self` 代理接续 `HEAD`；第 4 轮升级至 `pro` 模型仍未过即强制停机上报 maken。
7. **P4 外部网络/LLM 与 P5-03 IM 渠道标准**：`P4-00-SPIKE` / `P4-01` 优先实测独立 venv 共享包并采用**本地确定性 Fake OpenAI SSE 服务桩**完成自动化验收（先探明 GitHub 连通性或本地 wheel 缓存）；`P5-03` 交付标准可插拔 `ApprovalChannel` 接口 + 验签/防重放器 + 本地沙盒回调测试桩，不依赖真实飞书/企微租户凭证。
8. **阶段切换时的旧 Jinja 路由策略**：在 `P0–P5` 开发期间保持 `src/crosserp/web/` 历史 Jinja 路由可运行、不提前删除，统一放到 `Stage 11 (FE-P5-FINAL)` 收口时再核定下线或归档。
9. **P4-03 外部平台演示凭证处理**：在没有真实 Amazon SP-API / Shopify / 领星账号与金蝶/用友生产账套前，`P4-03` 适配器采用严格符合接口契约的本地确定性沙盒测试桩完成闭环验收，所有真实外部凭据字段通过设置页面 schema 配置、加密存储并在文档标注「未核实真实平台权限」。
