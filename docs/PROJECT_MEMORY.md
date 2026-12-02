# CrossERP 项目记忆

> 切换 agent 或开工前先读本文和 [后端开发任务总览](tasks/README.md)。完整规则以 [开发共用规则](tasks/rules.md) 和 [08 后端模块与 API 设计 v4](design/08-后端模块与API设计.md) 为准；本文只保留同步所需的已核实事实，不替代设计原文。
>
> **最后更新：** 2026-12-02（Asia/Shanghai） / 文员零门槛白话化交互、首页店铺当期业绩与审批中文展示修复及 Agent 全业务域智能 CRUD 交付：扩展 [erp_queries.py](../src/crosserp/agent/erp_queries.py)、[worker_adapter.py](../src/crosserp/agent/worker_adapter.py)、[deerflow_tools.py](../src/crosserp/agent/deerflow_tools.py) 与 [deerflow_engine.py](../src/crosserp/agent/deerflow_engine.py)（新增 `crm` 查询、动作别名归一化、无单据新品真删/有业务往来老品自动停用下架双模 `Sku.delete`、`Sku/Brand/Category/Warehouse/InventoryAlert/Supplier/PurchaseOrder/OrderException/CrmCustomer` 全域模糊控制，以及非计算机背景文员白话提示铁律）；补齐 [realistic_seed.py](../src/crosserp/demo/realistic_seed.py) 全部 5 家店铺当期 `ProfitSnapshot` 与 `ReconRun` 及审批中文说明；新增 [friendly-labels.ts](../frontend/src/utils/friendly-labels.ts) 消除全站英文内部代号/UUID/内容哈希/SHA-256 展示，修复首页 `dashboard.ts` / `approvals.ts` 空值，并在 [ChatMessageForm.vue](../frontend/src/views/apps/chat/ChatMessageForm.vue) 新增 `load-sample-csv-btn` 一键装入示例新品表格按钮。
>
> **前序交付：** DeerFlow 原生框架能力（`SqliteSaver`、动态压缩、`TodoMiddleware`、`TaskContinuity`、`SubagentExecutor`、`upload_files` 用户隔离目录、`crosserp_upload_read`、`ask_clarification`、`TitleMiddleware`）、全库 **201 张业务表**（`0065_p5_hr_office_crm_ads_im`）、后端 **535 / 535** `/api/v1` 接口、前端 `STAGE11_REAL_MODULES` 27 模块 **237 个有效页面 / 535 接口**双轨适配均已合入 `main`（MySQL 8.4 按 D4 路径 B 挂账待专用服务器就绪后补验）。

## 1. 项目定位

CrossERP 是面向中国境内主体、做出口跨境电商的智能体 ERP：把平台结算和业务文件导入系统，用确定性代码完成清洗、对账、利润、异常处理和凭证流程，并以权限、审批和审计保护写入。智能体（DeerFlow 以 SDK 嵌入、独立 worker）按登录人权限办事，不能执行代码，也不能计算金额。

当前是对外展示用的演示产品，不是真实上线环境。会计、税务相关配置使用演示默认值，并注明「真实使用前需核实」。会计按中国准则、人民币（CNY）本位币；出口退税等税务口径见 07，确认前不展开真实申报。

实施按 P0–P5 分批，不把后期模块提前当成已交付功能。

## 2. 技术栈与目录结构

- 后端：Python 3.12+、uv、FastAPI、SQLAlchemy 2、Alembic、Pydantic 2、Typer；包名 `src/crosserp`，CLI `crosserp`，环境变量 `CROSSERP_` 前缀。
- 数据库：正式环境 MySQL 8.4；本机演示和默认测试用 SQLite（默认路径 `~/.crosserp/data.db`，测试不得使用）；PostgreSQL 仅在明确满足替换条件时采用。金额 `Money = {amountMinor: int, currency}`，万分位整数（SCALE = 10000），禁止浮点。
- 前端：`frontend/` 为 Vue 3 + TypeScript + Vuetify 3 + Vite（复用 Vuexy 参考实现）；默认以 `VITE_API_MODE=mock` 运行保持静态演示零回归；`VITE_API_MODE=real` 已完成 `FE-P0P1`（61 页 / 155 接口）、`FE-P2`（109 页 / 270 接口）、`FE-P3`（152 页 / 356 接口）、`FE-P4`（198 页 / 458 接口）至 **`FE-P5-FINAL`（`STAGE11_REAL_MODULES` 全 27 模块，累计真实接入 237 个有效页面 / 535 个 `/api/v1` 接口）** 收官。`src/crosserp/web/` 历史 Jinja 路由已支持通过 `CROSSERP_LEGACY_JINJA_ENABLED=false` 关闭并可选由 `CROSSERP_FRONTEND_DIST_DIR` 托管 Vue SPA。
- 目标接口：Vue 前端所需 `/api/v1` JSON 以 08 v4、实体目录和 OpenAPI 草案为准，不要从页面 mock 反推。

仓库根目录（`D:\make\write\work\CrossERP`）主要包含：`src/crosserp/`（后端，含 `api`、`platform`、`iam`、`catalog`、`connectors`、`recon`、`profit`、`ledger`、`approval`、`audit`、`agent` 等）、`tests/`、`frontend/`、`docs/`（`design/`、`tasks/`、`backend/`、`dev/`、`domains/`、`adr/`）、`scripts/`、`config/`、`deploy/`、`AGENTS.md`。功能工作树在仓库外的 `D:\make\write\work\CrossERP-wt\<树名>`，不是仓库内目录。

## 3. 关键文档入口

| 文档 | 用途 |
|---|---|
| 本文 `docs/PROJECT_MEMORY.md` | 切换 agent 时的同步入口；合并或决策后必须更新 |
| [AGENTS.md](../AGENTS.md) | 代理入口、状态三分（已实现 / 仅静态原型 / 仅设计）和硬规则 |
| [文档地图](README.md) | 全仓文档索引 |
| [07 成本记账与补货计划补齐](design/07-成本记账与补货计划补齐.md) | 财务与补货补齐；演示默认值（2026-11-10） |
| [08 后端模块与 API 设计 v4](design/08-后端模块与API设计.md) | 后端与 agent 的唯一接口依据；已决定见第 12 章（2026-11-11） |
| [实体目录](design/08/ontology-entities.yaml)、[OpenAPI 草案](design/08/openapi-draft.yaml) | 实体、动作、权限点、风险档 |
| [任务总览](tasks/README.md)、[共用规则](tasks/rules.md)、[验收流程](tasks/acceptance.md) | P0–P5 任务、必须复用的函数、合并前检查 |
| [开发规则](dev/开发规则.md)、[测试与回归](dev/测试与回归.md) | 长期工程纪律 |

实现与设计冲突时，以代码、测试和 08 v4 当前版本为准；08 v4 的审批人解析是目标设计，现有代码仍有「不通过审批不写账」的历史口径（ADR 0001），二者不要混写。

## 4. 已定产品与架构决策

每条日期是 maken 拍板或写入设计的日期，不是代码合入日期。完整表述以 07、08 第 12 章为准。

### 4.1 2026-11-10（07：演示默认值）

- 07 按对外演示确定原待拍板项；会计相关项真实使用前需会计核实，改动只改配置或 `accounts.yaml`。
- 本位币 CNY；v1.0 单法人多店铺，预留可空 `company_id`；数量用整数件。
- 成本默认移动加权平均；税只做到计提和开票数据，不做申报代办；出口退税以跟踪表为后期能力，退税率等确认前不展开计算。

### 4.2 2026-11-11（08 v3 第一次回复，v4 第二次回复）

- 沿用现有 Python 后端；正式库以 MySQL 为主；内网、一个法人，不做多租户。
- 以本体实体为核心，接口是实体动作的投影；写动作走统一 ActionDispatcher。
- DeerFlow 只用 SDK、不单独部署；agent 跑在独立 worker 和独立 Python 环境；通行证全自动、用户无感，登出、切换账号、权限变化、停用或关闭 AI 时立即作废。
- agent 继承登录人权限，只能收窄；子智能体与主智能体执行权相同，每步按被代表人当前权限回查。
- 风险只按是否改数据分级：只读（含钱和账的查询）AI 可直接做；低/中风险 AI 可直接做，中风险不设次数限额，必须 24 小时内可撤销，只进每日一条站内摘要；高风险（改账类）AI 最多到起草/待审；critical（权限、审批决定等）AI 禁用，仅真人。
- 审批人从流程配置解析：配了就必须审（法人/老大也一样），不能自批；没配或解析不到可用账号时，人发起的直接生效并留痕；AI 发起的高风险或钱账动作退回发起人本人确认。不设金额上限；单人模式取消。
- 模型兼容 OpenAI 接口，前端填写 `baseUrl`、`apiKey`、`model`；密钥加密存储、不回显、不进日志。
- **禁止 AI 执行代码**：不开 bash、不开沙箱、不装 Docker。关闭 AI 后人工流程必须可用。金额由确定性代码计算，AI 只解释、建议和引用。
- 平台接入顺序：文件导入 → Amazon SP-API → Shopify → 领星。外部账套先金蝶、再用友、其次其他。审批先在平台内，IM 后期；渠道用可插拔适配器。
- 人事、行政、CRM、广告放在 P5。定时任务由 CrossERP 自己调度。

### 4.3 2026-11-12（本轮开发中 maken 的决定）

- 一个功能，或一组必须耦合开发的功能，由一个 agent 在独立工作树完成（t161u）。
- 类似数据库重建这类需要决策的事项，监督方可按推荐直接做，最后汇总；有问题再调整（t164u/t165u）。不可逆操作（删数据、推送）仍须先征得同意。
- 后续开发改用 grok CLI；已在进行的 Codex 任务做完即止（t167u）。
- 每半小时检查进度并向 maken 汇报（t168u）。
- 登录、忘记密码、重置密码不得因携带 `Idempotency-Key` 返回 401；设计未另行规定时，这三个接口声明不参与回放并补测试（12:21）。
- sec-scope2 合入后再重建 `data.db`：旧库改名备份、不删除，不必再单独确认（12:21，授权监督方决定）。
- 任务写入 `docs/tasks/`，按 `p0/`–`p5/` 分目录；旧任务卡归档不删除（t173u–t176u）。合并前加自动检查，再由独立只读 agent 对照验收标准横向验收；不通过不能合（t173u/t174u）。
- P2–P5 暂不拆成单功能文件，等 P1 合完、真正开工时再按当时的 main 拆（t181u）。2026-11-14：P2 已拆草案，待 DOC-P2 补设计后再开工；P3–P5 仍按原规则。
- P0 收尾不要卡住已开发完的 P1：导入和财务在独立整合工作树并行准备，P0 放行后快进合入（t182u）。
- 建立本文并直接写入 main，供切换 agent 后同步，且由 agent 自动更新（t183u/t184u）。

### 4.4 2026-11-27（全周期 Subagent 编排规范与实施路线拍板）

- **批准全周期调度规范与主计划**：批准 [SUBAGENT_SPEC.md](tasks/SUBAGENT_SPEC.md) 与 [MASTER_PLAN.md](tasks/MASTER_PLAN.md)，采用**方案 C（混合双模内置 Subagent 编排 + 子包微批次 `--no-ff` 合入）**，覆盖原外部 `grok CLI` 调度及单块开树约定，并在 `rules.md`、`acceptance.md`、`FIX-6-acceptance.md` 同步添加覆盖声明。
- **前后端按期随动闭环**：在 `FIX-6` 后紧接执行 `FE-P0P1` 切通首批 61 页（覆盖已实现的 155 个 `/api/v1` 接口）；此后 `P2` → `P3` → `P4` → `P5` 每完成一期后端即随动完成当期前端切换与 `mock/real` 双跑验收（累计推进：61 → 109 → 152 → 198 → 237 页）。
- **数据库验证门控（`D4` 定案：路径 B，专用服务器部署 MySQL 8.4）**：日常单块开发仅跑隔离 SQLite；期终收尾探测专用服务器连接串（`CROSSERP_MYSQL_TEST_URL` 或 `test-url.txt`），未就绪前允许凭隔离 SQLite `21 角色×AI` 矩阵、三路径一致性与 `tests/integration/test_migrations.py` 迁移往返放行推进下一阶段，验收报告如实记「MySQL 8.4：未验证（待专用服务器就绪后补验）」并在此挂账。
- **追认 `DOC-P2` 接口规模**：正式追认盘点新增 4 个接口，P2 定为 **115 个接口**（全仓 OpenAPI 共 535 操作）。
- **阶段关键工程边界**：P3-02 推演转草稿对所有具推演权限角色开放（逐条重新过权限与审批）；P4-01 前单设抛弃型探针 `P4-00-SPIKE`；P4 自动化验收采用本地确定性 Fake OpenAI SSE 桩，P5-03 交付可插拔 `ApprovalChannel` 与确定性沙盒回调桩；前端不运行 `pnpm install`，由 Python 脚本 `scripts/export_openapi_ts.py` 生成契约类型。
- **2026-11-28 并发调度升级（4 窗口滑动并发池）**：非必须串行（共享单链迁移/共享底座）的任务按 **4 窗口滑动并发池**执行：一次派发最多 4 个独立分离头工作树 Subagent（写集正交、各自独立运行），**谁先完成就立刻启动对谁的独立验收与合入，并立即从待办队列补派下一个无阻塞 Subagent**，取消整批阻塞等待以最大化吞吐。

### 4.5 2026-12-02（AI 能力全面优先采用 DeerFlow 原生框架拍板）

- **最高框架优先原则**：所有 AI 能力（多轮会话持久化 `SqliteSaver`、动态上下文压缩 `DeerFlowSummarizationMiddleware`、长任务规划与未完成待办拦截 `TodoMiddleware`、`TaskContinuity` 便签与压缩历史回查、`SubagentExecutor` `task` 子智能体调度与专职子智能体定制、`upload_files` 附件文档转换与读取）优先并必须直接采用 `deerflow-harness` 原生框架能力实现；`resolve_worker_adapter` 默认启用 `DeerFlowSdkAdapter`，仅无模型端点（`offline://deterministic`）或显式指定 `CROSSERP_AGENT_WORKER_MODE=deterministic` 时回退自研确定性适配器。
- **安全与权限边界保持不变**：即使启用真实 DeerFlow 框架与子智能体池，依然强制 `allow_host_bash=False`、禁绝 `bash` / 代码执行 / `stdio` MCP 工具与 `bash` 子智能体；所有业务读写统一走进程内 `crosserp_*` 受控工具 + 每步零缓存 `CrossErpGuardMiddleware` 实时回查与 `ActionDispatcher`；Python 3.12 隔离运行环境（`df-venv`）运行 `deerflow-harness` 与 `crosserp` 以兼容全部原生框架依赖。

## 5. 开发规则摘要

细节只维护在 [rules.md](tasks/rules.md)，此处是方便同步的摘要。

- 开发工具：新任务用 grok CLI（自动批准、不开子 agent）；一功能一 agent、一个 detached 工作树、独立测试库和分配的端口。
- 禁止防御性编程（t155u）：不写 `.get` 默认值、`or {}`、吞异常、静默 `return`、假成功、兼容开关；错误显式抛出。安全边界（权限、范围、审批、审计、幂等、撤销、AI 风险档、密钥）必须严格实现，不算防御性代码。
- 不得为过关删除或放宽安全相关测试断言；偶发失败只能原样重跑，连续两次失败按真问题处理。修正用新提交，不 amend、不 rebase、不 `reset --hard`、不改已当作基线的提交。
- 合并前：`scripts/check_merge_guard.py` 自动检查，再由独立只读 grok 按 [acceptance.md](tasks/acceptance.md) 验收；不通过不能合。合入后更新本文。
- 不推送，除非 maken 明确授权；不打 tag、不 force push、不重写历史。全量回归和密钥扫描通过后才能谈推送。
- 任何测试、迁移、脚本都不得读写或改名 `~/.crosserp/`。`data.db` 重建只在指定的合并步骤做，旧库只改名备份，不删除。
- 不读 `CrossERP演示密码.txt`、`.env`、任何密钥或令牌文件。
- 禁用端口 5173、8000、4173（maken 预览）、4184；只用分配的端口。
- 拆工作树：先 `cmd /c rmdir` 删除 `frontend\node_modules` 联接，再 `git worktree remove`（不加 `--force`）。
- 提交用 `git commit -F`（UTF-8 说明文件）；不提交 `_task/`、`last.txt`。只 add 自己改的文件，不得 stash/reset/checkout 覆盖他人未提交改动。
- 必须复用的共用函数（权限、店铺范围、执行器工厂、接口元数据/幂等、审批、审计、撤销等）见 rules.md 第 3 节，禁止各模块自写一套。

## 6. 当前状态

核实时间：2026-12-02（Asia/Shanghai）。命令：`git log -n 12 --oneline`、`pytest`、`verify_fe_real_p5.py`、`check_doc_links.py`、`check_api_contract.py`、`check_grants_cover_all_tables.py`、`check_merge_guard.py`、`mypy`、`ruff`、`eslint`、`vue-tsc`、`vite build`（`mock` / `real`）及 15173 全站真机浏览器复验。

- **全周期收官状态（`Stage 1`–`Stage 11` + 企业级全规模演示与全站白话化体验收口）：**
  - **后端全量（535 / 535 接口 · 201 张业务表 · 迁移链头 `0065_p5_hr_office_crm_ads_im`）**：完成 P0–P5 全部领域服务、`21 角色×AI` 矩阵、三路径一致性、AI 防护与字段/密文表隔离；完成 `iam.py` 类型清债、`web/app.py` 历史 Jinja 受控收口与 SPA 托管、`ActionDispatcher` 锁后版本当前读加固、企业级全规模演示种子补齐（60 SKU / 15 客户 / 8 库存预警等完整业务链）以及 AI 助手 `auto` 模型自动优选（`resolve_live_model_id`）与去技术黑话提示词收敛。
  - **前端全量（237 个有效页面 · 27 个 `STAGE11_REAL_MODULES` · 27 处契约收齐）**：完成全站零裸 UUID 渲染（品牌/类目/店铺/仓库/人员/部门/审批/异常原因等全部解析为业务可读名称或编号）、去计算机黑话与中文状态/单位/筛选项/分页汉化、`FormDrawer` 确认与 `type="button"` 修复、AI 助手底部模型选择弹出层与上下文零 UUID 展示修复，并通过 `mock / real` 双构建及 15173 单端口真机全战区（首页审批、商品库存、采销物流 CRM、财务费控、P5 扩展域、审计管理与 AI 助手）复验全绿。
- **MySQL 8.4 挂账项**：按 2026-11-27 拍板（D4 路径 B），本机未配置 `CROSSERP_MYSQL_TEST_URL` 或 `%TEMP%\cx-pw\backend\mysql84\test-url.txt`，全周期以隔离 SQLite 全套门禁验收放行，`Stage 1`–`Stage 11` MySQL 8.4 库级迁移往返与 `-m db` 实测继续记为「未验证（待专用服务器部署就绪后补验）」。
- **工作树状态**：各阶段临时开发工作树已全部随审拆除，零遗留工作树；严禁触碰 `~/.crosserp/`。

## 7. 自主决策记录摘要

依据 maken t164u/t165u：监督方可按推荐直接做，逐条记录，最后汇总。详情在仓库外进度文件；此处只保留编号和一句话。

1. `data.db` 在 P0 全部合并且全量测试通过后，由最后一次合并重建；旧库只改名备份。
2. 审计导出包纳入 P0 尾部，文件走对象存储并落库。
3. 撤销纳入 P0 尾部，供 P1 中风险动作使用。
4. 账户 Token 改存 `api_token` 表，只存哈希。
5. 数据范围改用 IAM 的 `data_scope` 表。
6. 合并时删除 pf-docs 夹带的过程文件 `docs/superpowers`。
7. 遗留防御性写法由合并任务统一清理。
8. P1 为提速从当时的 `a4a00cf` 开工，接口差异在合并时适配。
9. 本机 MySQL 测试连接串 `test-url.txt` 允许读取（不是 maken 的密钥）。
10. 对已完成、无未提交改动的遗留开发进程，核对后结束。
11. `data.db` 重建放在审计导出和撤销合入之后，不提前。
12. 导入拆成 core / dedup / issue / project / rules 五个功能。
13. P1 较重的防御性写法在原工作树返工，不留给合并任务。
14. Listing 与 SKU 只通过 `sku_mapping`（店铺 + 平台 SKU）关联，不加 `sku_id` 外键。
15. 正式表用 `category`、`brand`；合并时删除 SKU 侧重复表；合并顺序为类目 → 品牌 → SKU → Listing → 映射 → 组合装 → 成本。
16. 个人偏好继续放在 `app_setting`，不另建表。
17. 主工作区里的合并任务串行执行（避免同一工作区并行合并）。导入/财务后来改为在独立整合树并行准备，不改变「主工作区一次只合一块」的约束。
18. 保留最早的 `data.db` 原库备份；P0 尾部把过渡库再改名后按最终迁移重建。
19. 所有可登录角色授予 `user:read` / `user:write`（自助账户），与 `user_admin:*` 不重叠。
20. 当时 ESLint 失败判断为既有问题、不是本轮回归，交给后续确认。
21. 审计导出的防御性写法在原树返工。
22. 调整 P0 收尾自动链，改为等待审查门控文件。
23. 追加 sec-fix3 安全修复任务。
24. 撤销功能的防御性写法在原树返工。
25. 导入 core 在原树返工。
26. 导入 dedup 在原树返工。
27. 文件目录默认值只定义一次；测试必须隔离，并确认路径不落到 `~/.crosserp`。
28. 业务写入必须放在 `business_action`，只用工厂构造执行器。
29. 导入 rules 在原树返工。
30. 导入 project 在原树返工。
31. 导入 issue 在原树返工。
32. dedup 第二轮返工改用 grok。
33. 财务按功能拆分并在依赖允许时提前开工。
34. `MappingRule.confirm` 交给后续费用映射任务（权限与风险档按 08 v4）。
35. 合审计导出/撤销前，先把审批提交结果统一为 `ApprovalSubmission`。
36. 在 IAM 层提供唯一的失败关闭店铺范围函数；成本字段走 `sku.cost:read`。
37. P0 收尾增加店铺范围审查门控，避免带着越权问题重建。
38. 导入 issue 第二轮先把当时的 main 合并进本树（不 rebase）。
39. 导入剩余问题并入整合合并任务，不再单独返工以免和统一范围冲突。
40. 在平台层做按调用身份隔离的统一幂等，禁止各模块自写回放。
41. P0 收尾再增加幂等审查门控。
42. P2 单功能任务从 P0 收尾通过后的 main 切出，避免再次缺少统一平台函数。开工时间已被 2026-11-14 决策 53（D3）取代。
43. P0 通过后开 sec-scope2：把数据范围挂到默认角色模板（店铺运营是「本人负责的店铺」）。
44. 商品目录收尾用 grok 在主工作区完成未提交改动，不重新设计幂等。
45. sec-scope2 合入后按同样规则再重建 `data.db`（已获授权，不必再等确认）。
46. 执行器记录审计 diff 的若干默认值属旧技术债，等财务合并后再单开契约任务处理，本轮不扩大范围。后续由 FIX-5 处理，必须在 FIX-4 和 P2 之前合回（2026-11-14）。
47. 导入、财务改为在独立整合树并行合并（t182u），停用 chain6 的自动 merge-p1-ing；合回 main 仍一次一块。
48. P0 放行：新建类撤销空操作属业务正确性问题、非越权，交 `fix-undo-create` 并行修复，不阻塞 `p0tail-ok`。
49. sec-scope2 先行开发（只改 IAM、种子、迁移），合入顺序仍在财务之后。
50. P1 财务金额字段在权限目录没有专用字段点时，经 `serialize` 使用已有 `sku.cost:read`，不自创 `settlement.amount:read`。目录补了专用点后再改映射。
51. D1（2026-11-14 15:37）：财务导入 `IngestBatch.create` 风险档以 OpenAPI 为准，定为中风险；目录只改 `riskTier` 一行（`ontology-entities.yaml:3169`），权限列表不变，也不新造权限名（FIX-3）。
52. D2（2026-11-14 15:37）：同一 `Idempotency-Key` 按调用身份隔离。他人用同一键时各自独立执行，看不到首次结果，不返回 404（FIX-2；22 句措辞由 FIX-0 修改）。
53. D3（2026-11-14 15:37）：FIX-1～5 全部合入 main 之后才开 P2。FIX-6 是 P1 关闭的必要条件。
54. D5（2026-11-14 15:37）：P2 的 12 条设计缺口先补进 08 和 `08/openapi-draft.yaml`（DOC-P2），补完再开 P2；不从页面假数据推字段。
55. DOC-P2 为补齐盘点创建、录入、列表、详情，把 P2 接口数从 111 改为 115。按推荐先合入 `709df68`，待 maken 追认。隔离库全量 pytest 709 passed / 7 skipped。
56. Stage 1（2026-11-27）：P4 `PUT /agent/mode` 上线前，“AI 关”以真人 `ActorType.HUMAN` 走通及 `ActionDispatcher(ai_enabled=False/ai_mode="off")` 拦截非只读 Agent 动作（`AI_MODE_OFF`）作为口径验证。
57. Stage 1（2026-11-27）：三路径测试按 `ingest_project._ACTION_DEFINITIONS` 校验 4 个已登记投射动作，其余 27 个 P1 写动作验证双路径一致性并在 `TWO_PATH_ONLY_REASONS` 登记原因。
58. Stage 1（2026-11-27）：所有 Windows 隔离 `pytest` 命令强制显式追加 `--basetemp` 隔离目录，避免系统共享 `%TEMP%\pytest-of-cimi\pytest-current` 引发 `[WinError 5]` 权限锁。
59. Stage 2（2026-11-28，`Ruling #59`）：因宿主 `pnpm@12.23.0` 在目录联接下运行 `pnpm exec` 会同步改坏主仓相对符号链接，授权用原生 `pnpm@10.6.1` 在断开联接后冻结离线恢复主仓 `frontend/node_modules`，此后所有工作树禁用 `pnpm`/`pnpm exec`/`npx`，一律改用纯 `node node_modules/...` 命令（联接树同步复制 gitignored 的 `icons.css`）。
60. Stage 2（2026-11-28）：并行 `Workspace="share"` 工作副本开工必先 `git fetch` + `checkout --detach FETCH_HEAD` 对齐阶段最新基线；同时记入双跑暴露的 2 项现有后端观测（`catalog_category` 等部分历史路由未挂载 `_write_guard`、`ApproverResolver._candidates` 仅按 `admin`/`finance` 筛选审批人），留待后续阶段按设计统筹补齐，本阶段不擅动 `src/crosserp/`。
61. Stage 3A（2026-11-28）：P2-00 迁移 `0043_iam_warehouse_scope` 接在单链头 `0028_role_template_scopes` 之后；因 `warehouse` 表由 `P2-01-warehouse` (`0044`) 创建，`0043` 暂不加跨表外键、`IAMService.warehouse_scope` 暂以 `assigned_warehouse_ids | agent_warehouse_ids` 作为 `universe_warehouse_ids` 并在 `0044` 补齐 `Warehouse.id` 全集查询；MySQL 8.4 继续按路径 B 挂账。
62. Stage 3B-1（2026-11-28）：交付 `P2-01` 库存底座 5 块 23 接口（迁移 `0044`–`0048`，全仓 85 表，后端累计 `155 + 23 = 178` 个 `/api/v1` 接口）：统一通过 `crosserp.inv.posting.post_stock_movement`（07 A-5.1 移动加权与只追加 `stock_movement`）记账；零修改 `dispatcher.py`/`approval_effect.py`/`permissions.py`/`principal.py`，通过 `register_effect` 与未决 `Approval` 投影实现 `InventoryDoc.post`/`reverse` 与 `StockCount.submit` 待审/驳回流；预警复用 07 C-5.2 口径且 30 天临期基于北京时间日历日独立生效；经隔离探针确认 `CROSSERP_MYSQL_TEST_URL` 与 `%TEMP%\cx-pw\backend\mysql84\test-url.txt` 均未配置，MySQL 8.4 实库回归按路径 B 继续挂账待专用服务器补验。
63. Stage 3B-2a（2026-11-28）：交付 `P2-01` 订单与售后 4 块 12 接口（迁移 `0049`–`0050`，全仓 90 表，后端累计 `178 + 12 = 190` 个 `/api/v1` 接口）：`0049` 建 `sales_order`/`sales_order_line`/`order_exception` 并聚合回填 `order_line`（回填后 `order_line` 只读保留）、`ingest_project` 改由 `_CATALOG` 自动构建并投射至 `SalesOrder`；全写接口严格将存在性(404)与店铺/仓库双维范围(403)前置在 `find_action_replay` 之前并按需在 `replay is None` 后补齐基线 `EntityVersion`；`0050` 建 `sales_return`/`sales_return_line`，`restock` 按原 `sales_order_ship` 流水比例整数舍入追溯入库成本（缺原流水 `422 ORIGINAL_ISSUE_MISSING`），支持 `SalesReturn.cancel` 24h 撤销与 `SalesReturn.dispose` 高风险审批；MySQL 8.4 继续按路径 B 挂账待专用服务器补验。
64. Stage 3B-2b（2026-11-28）：交付 `P2-01` 头程物流 4 块 17 接口（迁移 `0051`–`0052`，全仓 97 表，后端累计 `190 + 17 = 207` 个 `/api/v1` 接口，`P2-01` 全包 13 块 52 接口闭环）：`0051` 建 `carrier`/`rate_card`（5 个 medium 动作 24h 撤销）；`0052` 一次性建齐 `shipment`/`shipment_line`/`shipment_charge`/`tracking_event`/`freight_check` 五表，实现双仓(`originWarehouseId` ∩ `destinationWarehouseId`)范围前置、禁 `transit` 仓、两段 `TRANSIT_WAREHOUSE_ID` 在途库存等额结转、外币 `FX_RATE_REQUIRED` 与匹配 `RateCard` 自动生成 `FreightCheck`；`TrackingEvent.classify` 归类 `delay`/`lost`/`returned` 自动对关联 `SalesOrder` 幂等生成 `OrderException`；`ingest_project` 接入 `TrackingEvent` 与 `FreightCheck.billed` 投射，外部账单遇未知 `shipmentId` 于内层 `dispatch` 前写 `CleansingIssue(kind="unmatched_shipment")` 并跳过不新建运单；同步修订 `PLAN.md` 与 `MASTER_PLAN.md` 微批次接口账目为 `23 + 29 + 63 = 115`；MySQL 8.4 继续按路径 B 挂账待专用服务器补验。
65. Stage 3C-1（2026-11-28）：交付 `P2-02` 采购与供应商 8 块 32 接口（迁移 `0053`–`0057`，全仓 111 表，后端累计 `207 + 32 = 239` 个 `/api/v1` 接口）：按实体依赖调整实施顺序为 `supplier` → `contract` → `po` → `rfq`（含 `notification` 表，`Rfq.send` 仅记 `not_sent` 并写 `kind="rfq_recorded"` 站内通知）→ `receipt`（`0057` 一次性建齐收货/退货/评分/对账单 6 表）→ `preturn`（07 A-5.1 扣减与 `NEGATIVE_STOCK_DENIED` 回滚）→ `score`（90 UTC 日纯有理数加权，无数据不写 `score`）→ `statement`（北京月余额统计，`submit`/`dispute` 不生成应付）；全采购接口统一前置 `store_scope` + `warehouse_scope` 拦截未实现维度及空仓写动作 403；MySQL 8.4 继续按路径 B 挂账待专用服务器补验。
66. Stage 3C-2（2026-11-28）：交付 `P2-02` 补货、站内通知与工作台报表 6 块 31 接口（迁移 `0058`–`0060`，全仓 120 表，单链头 `0060_dash_reports`，后端累计 `239 + 31 = 270` 个 `/api/v1` 接口，完成 `P2` 全 115 接口收口）：`0058` 建补货 3 表支持需求因子/规范化 JSON `inputHash` 试算 Job/安全库存预警联动与 `Notification(kind="replenishment")` 自动写入，`notify` 复用 `0056` 并打通 `CleansingIssue.escalate` 站内通知与 24h 撤销清理，`0059` 建通知订阅规则渠道 4 表并实现密钥只写不回显及 `NotifyChannel.test`（`not_sent`），`0060` 建报表 2 表并实现先滤后计工作台与闭集 `sourceEntity` 导出；在平台矩阵全量复核中发现并最小修复两项共享安全边界（`src/crosserp/api/errors.py` 补齐 `ErrorCode.AI_MODE_OFF: 409` 状态码映射；`src/crosserp/platform/permissions.py::DefaultPermissionService.require` 补齐 `principal.represented_permissions` 委托权限收窄拦截 `404`）；并行完成 P2 全 115 接口 `21角色×AI` 矩阵、三路径一致性与跨模块集成闭环，将 `docs/tasks/p2/PLAN.md` 实际迁移号修正为 `0043`–`0060`；并发调度升级为 **4 窗口滑动并发池**；MySQL 8.4 继续按路径 B 挂账待专用服务器补验。
67. Stage 4（2026-11-28，`FE-P2` 收口）：启用 `STAGE4_REAL_MODULES`（15 模块）并切换 P2 6 大域（`sales`/`inv`/`proc`/`logi`/`notify`/`dash` + `reports`），落地契约 `#3–#4`/`#15–#18`/`#22` 与 `gap-b` 12 个 P2 键（`S09–S13`/`I12–I15`/`D05`/`SYS25–SYS26`），前端累计真实接入 **109 页 / 270 个 `/api/v1` 接口**（默认保持 `mock` 零回归）；双跑期间修复三库通用 `uuid_text_match`（`8564816`/`245e8ec`，解决 SQLite 下带连字符 UUID 列表 `q` 搜索空集）与 `procurement.ts:303` 空别名保护（`a9f91b6`）；经 `scripts/verify_fe_real_p2.py` 隔离端口 `mock / real` 双跑全绿收口（D4 路径 B 本地 SQLite 放行，MySQL 8.4 待专用服务器补验挂账），下一步进入 `Stage 5: P3-BACKEND`。
68. Stage 5A（2026-11-28，P3 核心总账与资金成本 41 接口）：完成 P3 全 10 卡入库与单链迁移 `0061_p3_gl_fin_core`（新增 14 表并扩展 `voucher`/`settlement`/`issue`，全库 134 表，后端累计 `270 + 41 = 311` 个 `/api/v1` 接口）；所有凭证起草/修改/红字冲销/过账统一收敛至唯一出口 `src/crosserp/ledger/write_service.py`（07 A-5.2 到岸分摊尾差规则、方案 A 结算清分、07 B-5.3 结账 7 项清单及反结账申请人/原结账人双重职责分离）；经 4 窗口滑动并发池与独立只读验收闭环，MySQL 8.4 继续按路径 B 挂账待专用服务器补验。
69. Stage 5B（2026-11-28，P3 税务、费用预算与数字孪生 45 接口 + P3 包级关账）：完成单链迁移 `0062_p3_tax_exp_twin`（新增 12 表，全库 **146 张业务表**，后端累计 `311 + 45 = 356` 个 `/api/v1` 接口），基于 `data_scope_filter` 落地 `src/crosserp/exp/scope.py`（全/部门/本人/出纳范围失败关闭，零修改 `iam/scope.py`），在 `undo_restore.py` 注册 Stage 5B 全部 5 个 `medium` 动作 24h 撤销；经 4 窗口滑动并发池交付 `tax`/`claims-policies`/`loans-trips-budgets`/`twin-state-drifts`/`twin-scenarios`，确保 `TwinDrift.resolve` 遵循 `open -> resolving`、钱账偏差不直接改账/禁 AI 接受、`TwinScenario.simulate` 正式表零写入、`promote` 逐条重验仅建草稿；完成 P3 全 86 接口 `21 角色×AI` 矩阵与三路径包级隔离 SQLite 关账，MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验，下一步进入 `Stage 6 (FE-P3)`。
70. Stage 6（2026-11-28，`FE-P3` 收口）：启用 `STAGE6_REAL_MODULES`（19 模块：`STAGE4_REAL_MODULES` + `gl`/`tax`/`exp`/`twin`）与统一审批决议底座 `_p3-approval.ts`，经 4 窗口滑动并发池完成 `finance.ts`（去 `assertGlMockOnly` 阻断）、`fin-gl.ts`/`fin-cost.ts`（契约 `#5` 到岸成本凭证与契约 `#6` 反结账经 `/approvals/{id}/decide`、`fallbackMatcher` 兼容 `resolution.effect.payload.reopenRequestId`）、`gap-a.ts`/`scoped-reads.ts`（契约 `#1` 报销与契约 `#2` 凭证审批统一入口、出口退税双向 `docType` 映射、`toSafeMinorInt` 万分位整数加固、`fetchScopedExpenses` 员工隔离）及 `twin.ts`（15 接口，模拟零写正式库、`CamelModel` 无浮点校验与严格裁剪）+ `dashboard.ts` 切换，前端累计真实接入 **152 页 / 356 个 `/api/v1` 接口**（默认 `mock` 零回归）；经 `scripts/verify_fe_real_p3.py` 隔离端口 `18121/18122` 下 `mock / real` 双跑端到端全绿验收，MySQL 8.4 继续按 D4 路径 B 挂账待专用服务器补验，下一步进入 `Stage 7 (P4-00-SPIKE)`。
71. Stage 7（2026-11-28，`P4-00-SPIKE` 技术探针）：在隔离临时环境完成三路实测并清理临时试验目录（零探针代码入仓），产出 [09 探针实测报告](design/09-P4-DeerFlow-SDK-Worker探针实测报告.md)：(a) `deerflow-harness` 未上 PyPI（404），独立 `worker-venv`（`350` 包）严禁跨 Python 次版本挂载主 `.venv\Lib\site-packages`，仅 `.pth` 共享 `src/`，并通过 `AgentRuntimeAdapter` 解耦离线确定性 Harness 与生产 `DeerFlowSdkAdapter`；(b) 主仓执行器位于 `crosserp.platform.dispatcher`（无 `catalog.dispatcher`），`ToolRegistryValidator` 采用词边界分词防止 `'exec'` 误杀 `crosserp_execute`，P4 迁移需为 `delegation` 补齐 `thread_id`/`permissions_epoch`/`max_autonomy`/`last_seen_at`/`updated_at` 并挂载 `CrossErpGuardMiddleware` 实时作废；(c) 在 `pyproject.toml` 显式声明 `cryptography>=44` 实现 `AES-256-GCM` 密文轮换/AAD 校验与 `SecretStr` 零回显；(d) 测试复用隔离端口 `FakeOpenAISSE` 桩（`32.4 ms` 两轮工具流），业务级 Run/Step/Checkpoint 全面选用原生 SQLAlchemy 三库通用表纳入 Alembic 单链（拒绝 `langgraph-checkpoint-mysql`），下一步进入 `Stage 8 (P4-BACKEND)` 拆卡规划。
72. Stage 8（2026-11-29，`P4-BACKEND` 收口）：拆卡并分 `Stage 8A`（`P4-01` 智能体中心 54 新接口，迁移 `0063_p4_agent_core`，`main @ 9fc5ecff`）+ `Stage 8B`（`P4-02` 知识库与新人上手 35 接口 + `P4-03` 平台连接器与外部账套 13 接口 = 48 新接口，迁移 `0064_p4_kb_integrations`）交付 P4 全包 **102 新接口**（含 P0 2 接口共 104 路径操作，全库 **174 张业务表**，后端累计 **458 个 `/api/v1` 接口**）；落地词边界禁执行白名单、无感委托通行证实时作废、密文表 `grant_{pg,mysql}.sql` 隔离与 `AES-256-GCM` 零回显、`kb/acl.py` 敏感读审计与空间隔离、金蝶/用友/ERPNext 及平台确定性沙盒桩与 24h 撤销联动；在三路径测试中定位并修复 `conversation_service._dispatcher` 与 `ops_usage_service._dispatcher` 未同步读取数据库 `ai_mode` 状态的缺陷并保持测试切面兼容；完成全 104 接口 `21 角色×AI` 矩阵、安全红线与三路径一致性隔离 SQLite 关账，MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验，下一步进入 `Stage 9 (FE-P4)`。
73. Stage 9（2026-11-29，`FE-P4` 收口）：启用 `STAGE9_REAL_MODULES`（22 模块：`STAGE6_REAL_MODULES` + `agent`/`kb`/`integ`），经 4 窗口滑动并发池完成 `agent.ts`/`agent-module.ts`/`workflows.ts`/`agent/http-adapter.ts`（动态路由与 `POST /threads/{id}/messages` SSE 流式问答、契约 `#9–#10`、`#21`、每日摘要与 24h 撤销）、`foundation.ts`/`gap-d.ts`（契约 `#23–#26`、模型/工具密钥只写不回显与 `***` 掩码拦截、仅 `G04`/`G18–G26` 切真而 `HR`/`AM` 保持 mock）、`gap-e.ts`（25 个 `kb`/`onboarding` 函数全接入与 `FormData` 附件/个人档案审计）、`admin.ts`/`gap-b.ts`（契约 `#19` 平台授权、`INT01–INT05` 导入/同步/金蝶/ERPNext/用友/日志接入，保留 `W08`/`SYS19`/`SYS20` 于 mock），将前端累计真实接入推进至 **198 页 / 458 个 `/api/v1` 接口**（默认 `mock` 零回归）；经 `scripts/verify_fe_real_p4.py` 在隔离端口 `18125/18126` 与本地 `FakeOpenAISSE` `18127` 下 `mock / real` 双跑全绿验收（核实 `P4-01c` 第 26 条约定：`ai_mode='off'` 下 `POST /agent/runs` 与 `POST /agent/threads/{id}/messages` 对登录用户阻断返回 `409 AI_MODE_OFF`），MySQL 8.4 继续按 D4 路径 B 挂账待专用服务器补验，下一步进入 `Stage 10 (P5-BACKEND)`。
74. Stage 10（2026-11-29，`P5-BACKEND` 收口）：先串行完成 `S10-0` 底座（迁移 `0065_p5_hr_office_crm_ads_im` 新增 27 表至全库 **201 表**、`grant_{mysql,pg}.sql` 隔离密文表 `im_approval_setting` 禁授 `crosserp_agent`、`src/crosserp/hr/scope.py` 与 `undo_restore.py` 14 个 `medium` 24h 撤销注册），随后经 4 窗口滑动并发池交付 `P5-01a` HR 薪资（24 接口，`UNVERIFIED_RULE_VERSION` 校验与薪资字段脱敏）、`P5-02a` CRM 工单（24 接口，修复 `Lead.convert` / `Opportunity.win` 生成草稿 `SalesOrder` 断点）、`P5-02b` 行政广告（21 接口，固定资产折旧凭证与 `Decimal` 广告效果/分摊）与 `P5-03a` 可插拔 `ApprovalChannel` 及五重安全门控回调（8 接口，`AES-256-GCM` 密文隔离、`SecurityEvent` 与防重放），将全站后端推进至 **535 / 535** `/api/v1` 全接口大满贯；依据 `S10-5B` 三路径验证统一补齐 `hr`/`office`/`ads`/`im` 四模块 `_dispatcher` 与数据库 `ai_mode` 联动（与 `crm` 对齐）；完成全站 535 接口 `21 角色×AI` 矩阵、三路径一致性及薪资/IM 安全红线隔离 SQLite 关账（MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验），下一步进入 `Stage 11 (FE-P5-FINAL)` 收官。
75. Stage 11（2026-11-29，`FE-P5-FINAL` 全项目收官）：完成 `STAGE11_REAL_MODULES` 全站 **27 模块**与剩余 **39 页**（HR `HR01–HR12`、Office `AM01–AM05`、CRM `R01–R14`、Ads `AD01–AD04`、IM `W08`/`SYS19`/`SYS20` 与 `D05` `'win-opportunity'`）切换，收齐 08 第 6 节最后 3 处契约调整（`#7`、`#8`、`#20`）与 `gap-d` 全部 12 个 `*Cents → *AmountMinor: Minor` 迁移，累计达成前端 **237 个有效页面 / 535 个 `/api/v1` 接口**真实双轨适配并保持默认 `VITE_API_MODE=mock` 零回归；双跑联调中定位并根治 `src/crosserp/ads/service.py` 导入建活动与 `EntityVersion` 版本错位缺陷；完成技术债清零（移除 `src/crosserp/api/routers/iam.py` 顶部 `# mypy: ignore-errors` / `# ruff: noqa`、`src/crosserp/web/app.py` 升级 `lifespan` 消警并增设 `CROSSERP_LEGACY_JINJA_ENABLED` 受控收口开关与 `CROSSERP_FRONTEND_DIST_DIR` SPA 托管、更新过时文档），并在全仓终极回归中定位并收口 [test_p1_three_paths.py](../tests/api/test_p1_three_paths.py) 与 P3 `/api/v1/finance/` 路由模块的前缀盘点边界重叠；经 [verify_fe_real_p5.py](../scripts/verify_fe_real_p5.py)（端口 `18135/18136`）、`ruff`/`mypy`/`check_api_contract`/`check_grants_cover_all_tables`/`check_merge_guard` 与四路全仓 `pytest` 终极回归全绿收官（MySQL 8.4 继续按 D4 路径 B 挂账待专用服务器部署就绪后补验）。
76. 2026-12-01（模型接入表单与真实 LLM 工具传参）：开放 `/agent/deerflow`（[AgentSetupPage.vue](../frontend/src/views/agent/AgentSetupPage.vue)）可视化模型配置与连通性测试表单（含阿里云百炼 Token Plan 北京专属地址快捷预设、密钥只写不回显），并在 [worker_adapter.py](../src/crosserp/agent/worker_adapter.py) OpenAI `/chat/completions` 请求体中补齐内置查库/预演工具 `tools` Schema 与系统提示词，使页面填入真实 API Key 后即可流式对话并自动触发工具查库。
77. 2026-12-01（登录首页提速、去技术词与远端模型下拉）：重构 [IAMService.current_permissions](../src/crosserp/iam/service.py) 为单次查库内存判定并优化 [_platform_common.py](../src/crosserp/api/routers/_platform_common.py)，消除登录与首页 ~250 次 N+1 查询瓶颈；扩展 `POST /api/v1/agent/model-config/test` 支持拉取远端 `/models` 列表，重排 [AgentSetupPage.vue](../frontend/src/views/agent/AgentSetupPage.vue) 将模型下拉选框置於 API Key 下方，清理界面及导航中的 `DeerFlow` 等内部技术词，并以单端口 FastAPI 静态产物托管提速页面响应，同步在 [app.py](../src/crosserp/web/app.py) 为 SPA 挂载模式适配放行 Vuetify 动态主题样式与 SVG `data:` 图标遮罩的 CSP 响应头（保留历史 Jinja 模式下严格的 `default-src 'self'`）。
78. 2026-12-02（企业级全规模演示数据、全站去裸 UUID 白话化、AI 模型自动优选与并发版本当前读加固）：修复并扩展 [realistic_seed.py](../src/crosserp/demo/realistic_seed.py) 契约与全规模跨模块关联样本数据；在 [deerflow_engine.py](../src/crosserp/agent/deerflow_engine.py) 与 [worker_adapter.py](../src/crosserp/agent/worker_adapter.py) 增加 `resolve_live_model_id` 处理 `auto` 模型优选并清理面向文员的技术黑话提示词；在 [dispatcher.py](../src/crosserp/platform/dispatcher.py) 增加 `_locked_current_version` 在审计写锁后执行最新版本号当前读，消除同一会话并发流式写 `EntityVersion` 唯一键冲突；全站前端按 6 大战区真机验收清零裸 UUID、英文枚举与技术黑话，完成 [ChatMessageForm.vue](../frontend/src/views/apps/chat/ChatMessageForm.vue) 模型下拉弹出层（`zIndex: 3200`）与 [AssistantDrawer.vue](../frontend/src/components/biz/AssistantDrawer.vue) 上下文纯中文展示及列表联动刷新，并经 `mock`/`real` 双构建与 15173 真机复验全绿。

## 8. 更新规则

### 何时更新

出现下列情况之一，必须更新本文：

- 有提交合入 main（含文档或修复）。
- maken 作出新的产品、架构或流程决定。
- 监督方作出自主决策（追加编号）。
- 一个功能开工、完成开发、进入合并或被打回。
- 发现阻塞、放行条件变化，或工作树/门控状态变化。

### 怎么更新

- 只改「当前状态」，并在第 4 节或第 7 节**追加**新决策；不要重写整份历史。
- 每条更新带日期（Asia/Shanghai）和相关提交号。
- 保持精简：过时的「当前状态」直接删掉或改成现在的事实；已被推翻的流程在对应条目注明「已被后续决定取代」，不要并排保留两套现行说法。
- 不要写入密钥、口令、连接串、`.env` 内容或 `~/.crosserp` 里的数据。
- 更新放在合入 main 的同一提交，或紧接着的下一次提交。更新后改页首「最后更新」一行：日期时间 / 更新者 / 提交号。
- 正文建议控制在约 300 行以内。

## 9. 与仓库外进度文件的关系

- 仓库内以本文和 `docs/tasks/` 为切换 agent 后的同步来源。
- 仓库外监督进度仍记在 box 的 `/workspace/crosserp-design/backend-dev-progress.md`，以及 Windows `%TEMP%\cx-pw\backend\` 的任务卡与 `*-last.txt`。那些文件更细，但不能替代本文。
- 自主决策的完整理由以进度文件为准；本文第 7 节只保留编号和一句话。两者冲突时，以 main 上的代码、测试和已合入的 `docs/tasks/` 为准，并在下一次更新里消除分歧。
