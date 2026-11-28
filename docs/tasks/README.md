# CrossERP 开发任务总控（P0–P5 + 前端切换）：总览与进度

> **全周期 Subagent 总控入口（2026-11-27 已批准生效）：** 剩余全部后端、前端切换与验收任务统一按 [全周期 Subagent 编排规范（SUBAGENT_SPEC.md）](SUBAGENT_SPEC.md) 与 [全周期主实施计划（MASTER_PLAN.md）](MASTER_PLAN.md) 推进。
> 本目录是任务卡与实施计划的**唯一来源**。每个功能包、每个已拆分的单功能各有一个文件，写明方向、依赖、必须复用的共用函数、验收标准和当前进度。
> 设计依据：[08 后端模块与 API 设计 v4](../design/08-后端模块与API设计.md)（含[实体目录](../design/08/ontology-entities.yaml)、[OpenAPI 草案](../design/08/openapi-draft.yaml)）和 [07 成本记账与补货计划补齐](../design/07-成本记账与补货计划补齐.md)。
> 进度更新于 2026-11-29（Asia/Shanghai）。`FIX-0～6` 与 `DOC-P2`（P2=115 接口已追认）均已合入 `main`；`D4` 定为专用服务器部署 MySQL 8.4（未配连接串前按路径 B 挂账并以隔离 SQLite 验收放行推进）；`Stage 1`–`Stage 9` 已合入 `main`；`Stage 10 (P5-BACKEND)` 已通过 [p5/PLAN](p5/PLAN.md) 交付全部 **77 个新 `/api/v1` 接口**（迁移 `0065_p5_hr_office_crm_ads_im`，全库 **201 张业务表**，后端累计 **535 / 535 个 `/api/v1` 接口**全部完成）并通过隔离 SQLite 包级关账（MySQL 8.4 按 D4 路径 B 挂账）；前端已完成 `Stage 2 (FE-P0P1)` 至 `Stage 9 (FE-P4)` 累计 **198 页 / 458 接口**双跑适配（默认 `mock` 零回归），下一步进入 `Stage 11: FE-P5-FINAL` 全站收官。

## 怎么读

1. 先读 [rules.md](rules.md)（共用规则、必须复用的共用函数、禁止防御性编程、测试纪律）。
2. 再读自己那块的功能文件：`p<批次>/<功能编号>.md`。功能包文件（如 [P1-01-catalog](p1/P1-01-catalog.md)）写包级目标、范围、拆分和包级验收；单功能文件（如 [P1-01-sku](p1/P1-01-sku.md)）写本功能的接口和逐条验收标准。
3. 合并前按 [acceptance.md](acceptance.md) 跑自动检查 `scripts/check_merge_guard.py`，再由独立验收 agent 逐条判定。
4. 每个文件顶部的"旧任务卡"注明它取代的旧卡：仓库内旧卡已移到 [_archive/](_archive/README.md)；仓库外的卡（`%TEMP%\cx-pw\backend\TASK-*.md` 等）只作历史记录。

## 规则优先级

从高到低，冲突时以高者为准：

1. maken 的明确指示（含已记录的拍板）。
2. 安全边界：权限、数据范围、审批、审计、幂等隔离、撤销、AI 风险档、密钥（[rules.md](rules.md) 第 2、3 节）。任何规则都不能用来放松它们。
3. 08 v4 设计（OpenAPI 草案、实体目录）；财务补齐看 07。
4. [rules.md](rules.md)（共用规则）。
5. 功能文件（本目录 `p0/`–`p5/`）。
6. 单次任务卡上的临时补充（只能补充或收紧，不能放松以上任何一条）。

## 依赖图

```
P0-01 平台底座 ─┬─ P0-02 IAM ─┐
                └─ P0-03 审计/审批/执行器/撤销 ─┐
P1-01 商品主数据 ← P0 全部
P1-02 数据进入   ← P0-01(files)、P0-03
P1-03 财务快赢   ← P0（imports/feemap ← P1-02）
P2-01 ← P1-01、P1-02、P0-03；P2-02 ← P2-01
P3-01 ← P1-03、P2-01；P3-02 ← P2-01、P3-01
P4-01 ← P0-02、P0-03、P3-01；P4-02 ← P4-01、P1-02；P4-03 ← P1-02、P3-01、P4-01
P5-01/02 ← P0、P2、P3；P5-03 ← 全部
```

按依赖调度，不整批等待：不依赖卡住块的功能可以先合并、先开下一批。

## 进度表

状态：**已合入**（在 main 上）/ **合入中**（合并任务进行中）/ **待合并**（已在功能工作树提交，等合并）/ **未开工** / **待定**（还没拆成功能文件）/ **草案**（已拆文件，FIX-1～5 和 DOC-P2 完成前不开工）。P1 复验不通过，不能把已合入写成已关闭。

### P0 底座（3 个功能包）

| 功能 | 文件 | 状态 | 提交 |
|---|---|---|---|
| P0-01 认证、会话与平台底座 | [包](p0/P0-01-platform.md) | 已合入 | d0bea5c 等 |
| └ 登录/登出/当前用户/重置密码 | [P0-01-auth](p0/P0-01-auth.md) | 已合入 | b84385e–26ef0a5、64b824b |
| └ 我的账户 | [P0-01-account](p0/P0-01-account.md) | 已合入 | 3fd08b9–2fd57d3 |
| └ 文件对象 | [P0-01-files](p0/P0-01-files.md) | 已合入 | 24ca557–58b54d0 |
| └ 后台任务 | [P0-01-jobs](p0/P0-01-jobs.md) | 已合入 | 285f7af |
| └ 店铺与数据范围 | [P0-01-stores](p0/P0-01-stores.md) | 已合入 | 75a2971–d07372a |
| └ 单据关联 | [P0-01-docs](p0/P0-01-docs.md) | 已合入 | a8ff7c2–fefe4a5 |
| P0-02 权限引擎 | [包](p0/P0-02-iam.md) | 已合入 | 438d5bd–9938aff、86ac2ec |
| └ 数据范围挂到角色 | [P0-02-scope-roles](p0/P0-02-scope-roles.md) | 已合入 | 86ac2ec |
| P0-03 审计、审批、执行器 | [包](p0/P0-03-audit-approval-ontology.md) | 已合入 | f432fe0、6f68c2a、a83896e |
| └ 审计导出包落库 | [P0-03-audit-export](p0/P0-03-audit-export.md) | 已合入 | 6f68c2a |
| └ 中风险撤销与每日摘要 | [P0-03-undo](p0/P0-03-undo.md) | 已合入 | 3cc3037、a83896e |

### P1 主数据、数据进入与快赢（3 个功能包）

| 功能 | 文件 | 状态 | 提交 |
|---|---|---|---|
| P1-01 商品主数据与映射 | [包](p1/P1-01-catalog.md) | 已合入 | cbb6b5c、1f62e85、a83896e |
| └ 类目 | [P1-01-category](p1/P1-01-category.md) | 已合入 | 0e971cf |
| └ 品牌 | [P1-01-brand](p1/P1-01-brand.md) | 已合入 | e144c3e |
| └ SKU 与下拉 | [P1-01-sku](p1/P1-01-sku.md) | 已合入 | 599620d |
| └ Listing | [P1-01-listing](p1/P1-01-listing.md) | 已合入 | 0a7db9b |
| └ SKU 映射 | [P1-01-mapping](p1/P1-01-mapping.md) | 已合入 | 9ef219d |
| └ 组合装 | [P1-01-bundle](p1/P1-01-bundle.md) | 已合入 | d564a4d |
| └ 成本期间 | [P1-01-cost](p1/P1-01-cost.md) | 已合入 | 868a5f3 |
| P1-02 数据进入链路 | [包](p1/P1-02-ingest.md) | 已合入 | 498058c |
| └ 批次核心 | [P1-02-core](p1/P1-02-core.md) | 已合入 | f00580a、498058c |
| └ 去重合并 | [P1-02-dedup](p1/P1-02-dedup.md) | 已合入 | f976cf0、498058c |
| └ 问题处理与转交 | [P1-02-issue](p1/P1-02-issue.md) | 已合入 | 7ea9dfa、498058c |
| └ 投射与替代 | [P1-02-project](p1/P1-02-project.md) | 已合入 | d1631e0、498058c |
| └ 映射规则版本 | [P1-02-rules](p1/P1-02-rules.md) | 已合入 | cc616fa、498058c |
| P1-03 结算对账快赢 | [包](p1/P1-03-finance.md) | 24 个接口已合入（050e9f5、618be84、3891276、4db5c7b），FIX-6 SQLite 包级验收通过（MySQL 待专用服务器补验） | 050e9f5 |
| └ 结算查询 | [P1-03-settle](p1/P1-03-settle.md) | 已合入 | 740ac97、050e9f5 |
| └ 对账运行 | [P1-03-recon](p1/P1-03-recon.md) | 已合入 | 67f3bb1、050e9f5 |
| └ 对账异常 | [P1-03-reconissue](p1/P1-03-reconissue.md) | 已合入 | 199d1b3、050e9f5 |
| └ 利润 | [P1-03-profit](p1/P1-03-profit.md) | 已合入 | faa81e0、050e9f5 |
| └ 科目与汇率 | [P1-03-ref](p1/P1-03-ref.md) | 已合入 | 67df14a、050e9f5 |
| └ 导出产物列表 | [P1-03-exports](p1/P1-03-exports.md) | 已合入 | d3a6926、050e9f5 |
| └ 财务导入 | [P1-03-imports](p1/P1-03-imports.md) | 已合入 | 4db5c7b |
| └ 费用与列映射 | [P1-03-feemap](p1/P1-03-feemap.md) | 已合入 | 3891276 |

### P1 修复与设计补齐（2026-11-14 独立只读验收：不通过）

一次一块，合回后再开下一块。顺序：FIX-0 → FIX-1 → FIX-2 → FIX-3 → FIX-5 → FIX-4 → FIX-6。DOC-P2 不得与 FIX-3 同时改 `08/ontology-entities.yaml`；FIX-3 合回后再改该文件。FIX-1～5 与 DOC-P2 全部合入后才开 P2。FIX-6 是 P1 关闭的必要条件；MySQL 未验证时不得称 P1 通过。D4 待 maken 决定，此前不启动 MySQL。

| 块 | 文件 | 状态 | 顺序 |
|---|---|---|---|
| FIX-0 文档 | [FIX-0-docs](p1/fix/FIX-0-docs.md) | 已合入 a7db8d1 | 1 |
| FIX-1 合并检查 | [FIX-1-guard](p1/fix/FIX-1-guard.md) | 已合入 24831df | 2 |
| FIX-2 财务导入 | [FIX-2-imports](p1/fix/FIX-2-imports.md) | 已合入 5d625f5 | 3 |
| FIX-3 目录风险档 | [FIX-3-catalog](p1/fix/FIX-3-catalog.md) | 已合入 4c97c2a | 4 |
| FIX-5 审计 diff | [FIX-5-audit](p1/fix/FIX-5-audit.md) | 已合入 3c43928 | 5 |
| FIX-4 审批生效 | [FIX-4-approval](p1/fix/FIX-4-approval.md) | 已合入 fbc701f | 6 |
| FIX-6 包级验收 | [FIX-6-acceptance](p1/fix/FIX-6-acceptance.md) | 已通过 SQLite 验收放行（MySQL 待专用服务器补验） | 7 |
| DOC-P2 设计缺口 | [DOC-P2-design](p1/fix/DOC-P2-design.md) | 已合入 709df68 | FIX-3 之前已合入 |

### P2–P5

P2 全部 27 个单功能（115 接口，迁移 `0043`–`0060`）、P3 全部 10 个单功能（86 接口，迁移 `0061`–`0062`）、P4 全部 7 个拆分单功能（102 新接口，迁移 `0063`–`0064`）与 P5 全部 4 个拆分单功能（77 新接口，迁移 `0065`，全库 **201 张业务表**，全站后端累计 **535 / 535 个 `/api/v1` 接口**）均已完成隔离 SQLite 包级关账（MySQL 8.4 按 D4 路径 B 挂账待专用服务器补验）。

| 功能包 | 文件 | 08 v4 依据 | 状态 |
|---|---|---|---|
| P2-00 仓库数据范围 | [P2-00-whscope](p2/P2-00-whscope.md)（见 [PLAN](p2/PLAN.md)） | IAM 范围 | 已合入（Stage 3A 隔离 SQLite 与 21 角色矩阵验收通过；MySQL 待专用服务器补验） |
| P2-01 订单、库存与物流 | [包](p2/P2-01-order-inventory-logistics.md)（见 [PLAN](p2/PLAN.md)） | 5.6、5.7、5.9 | 已合入（13 块 52 接口全部完成隔离 SQLite 包级验收，迁移 `0044`–`0052`；MySQL 8.4 待专用服务器补验） |
| P2-02 补货、采购与站内通知 | [包](p2/P2-02-replenishment-procurement-notify.md) | 5.7、5.8、5.17、5.4；07 | Stage 3C-1（`0053`–`0057`，32 接口）与 Stage 3C-2（`0058`–`0060`，31 接口）全部完成并通过 P2 全 115 接口隔离 SQLite 包级关账（MySQL 8.4 待专用服务器补验） |
| P3-01 资金、总账、核销与税务 | [包](p3/P3-01-finance-ledger-tax.md) | 5.10–5.13；07 | Stage 5A（5 块 41 接口，`0061`）与 Stage 5B（3 块 30 接口，`0062`）共 71 接口全部合入并通过 P3 包级隔离 SQLite 关账（MySQL 8.4 待专用服务器补验） |
| P3-02 数字孪生与推演 | [包](p3/P3-02-twin.md) | 5.25、9.5 | Stage 5B（2 块 15 接口，`0062`）全部合入并通过 P3 包级隔离 SQLite 关账（MySQL 8.4 待专用服务器补验） |
| P4-01 智能体中心与委托通行证 | [包](p4/P4-01-agent.md) | 5.22、10 | 已完成（4 卡 / 54 新接口，详见 [p4/PLAN](p4/PLAN.md)） |
| P4-02 知识库与规则编译 | [包](p4/P4-02-knowledge.md) | 5.20、9.6 | 已完成（2 卡 / 35 接口，详见 [p4/PLAN](p4/PLAN.md)） |
| P4-03 平台适配器与外部账套 | [包](p4/P4-03-connectors-ledger-targets.md) | 5.21、4.11 | 已完成（1 卡 / 13 接口，详见 [p4/PLAN](p4/PLAN.md)） |
| P5-01 人事与薪资 | [包](p5/P5-01-hr-payroll.md) | 5.18 | 已完成（1 卡 / 24 接口，`0065`，详见 [p5/PLAN](p5/PLAN.md)） |
| P5-02 行政、CRM 与广告 | [包](p5/P5-02-office-crm-ads.md) | 5.19、5.15、5.14 | 已完成（2 卡 / 45 接口，`0065`，详见 [p5/PLAN](p5/PLAN.md)） |
| P5-03 IM 审批与全量回归 | [包](p5/P5-03-im-approval-regression.md) | 5.16、5.17、4.11 | 已完成（1 卡 / 8 接口 + 535 后端关账，`Stage 11` 完成 237 页面双跑，详见 [p5/PLAN](p5/PLAN.md)） |

P0-01 至 P5-03（含 `Stage 10: P5-BACKEND`）已全部完成后端交付与隔离 SQLite 包级关账（全库 **201 张业务表**、后端累计 **535 / 535 个 `/api/v1` 接口** = P0+P1 155 + P2 115 + P3 86 + P4 102 + P5 77；MySQL 8.4 按 D4 路径 B 挂账待专用服务器就绪后补验）；`Stage 2 (FE-P0P1)`、`Stage 4 (FE-P2)`（[FE-P2-PLAN](p2/FE-P2-PLAN.md)）、`Stage 6 (FE-P3)`（[FE-P3-PLAN](p3/FE-P3-PLAN.md)）与 `Stage 9 (FE-P4)`（[FE-P4-PLAN](p4/FE-P4-PLAN.md)）已完成前端累计 **198 页 / 458 个 `/api/v1` 接口**双跑适配（默认仍保持 `mock` 零回归）；`Stage 10 (P5-BACKEND)`（[p5/PLAN](p5/PLAN.md)）已收口，下一步进入 `Stage 11 (FE-P5-FINAL)`（237 页收官切换与全仓终极回归）。

P2-01 已完成单功能：[warehouse](p2/P2-01-warehouse.md)、[stockledger](p2/P2-01-stockledger.md)、[invdoc](p2/P2-01-invdoc.md)、[count](p2/P2-01-count.md)、[alert](p2/P2-01-alert.md)、[order](p2/P2-01-order.md)、[ship](p2/P2-01-ship.md)、[return](p2/P2-01-return.md)、[orderexc](p2/P2-01-orderexc.md)、[carrier](p2/P2-01-carrier.md)、[shipment](p2/P2-01-shipment.md)、[tracking](p2/P2-01-tracking.md)、[freight](p2/P2-01-freight.md)。

P2-02 已完成单功能：[supplier](p2/P2-02-supplier.md)、[po](p2/P2-02-po.md)、[receipt](p2/P2-02-receipt.md)、[preturn](p2/P2-02-preturn.md)、[rfq](p2/P2-02-rfq.md)、[contract](p2/P2-02-contract.md)、[score](p2/P2-02-score.md)、[statement](p2/P2-02-statement.md)、[plan](p2/P2-02-plan.md)、[demand](p2/P2-02-demand.md)、[notify](p2/P2-02-notify.md)、[notifyset](p2/P2-02-notifyset.md)、[dash](p2/P2-02-dash.md)、[reports](p2/P2-02-reports.md)。

P3-01 已完成单功能：[vouchers](p3/P3-01-vouchers.md)、[funds](p3/P3-01-funds.md)、[cost](p3/P3-01-cost.md)、[statements-fx](p3/P3-01-statements-fx.md)、[period-opening](p3/P3-01-period-opening.md)、[tax](p3/P3-01-tax.md)、[claims-policies](p3/P3-01-claims-policies.md)、[loans-trips-budgets](p3/P3-01-loans-trips-budgets.md)。

P3-02 已完成单功能：[twin-state-drifts](p3/P3-02-twin-state-drifts.md)、[twin-scenarios](p3/P3-02-twin-scenarios.md)。

P5-01～P5-03 已完成单功能：[P5-01a-hr-payroll](p5/P5-01a-hr-payroll.md)、[P5-02a-crm](p5/P5-02a-crm.md)、[P5-02b-office-ads](p5/P5-02b-office-ads.md)、[P5-03a-im-approvals](p5/P5-03a-im-approvals.md)。

## 新任务卡怎么生成

1. 从本目录对应功能文件出发写任务卡（工作树、端口、测试库、基线提交写在任务卡里），任务卡只能补充或收紧，不能放松功能文件和 rules.md。
2. P2 单功能草案已导入 `p2/`，状态为草案；FIX-1～5 和 DOC-P2 全部合入后才开工，不在草案上直接开发。P3–P5 开工前仍先在功能包文件的"功能拆分"一节拆出单功能文件，提交后再开发。
3. 合并后更新功能文件的"状态"和"进度"、本页进度表，以及 [项目记忆](../PROJECT_MEMORY.md)。

## 旧任务卡归档

- 仓库内：T01–T56 历史任务卡、旧索引和 `backend-phases.md`（P0–P5 旧任务卡）已用 `git mv` 移到 [_archive/](_archive/README.md)，保留历史；新文件顶部注明对应的旧卡。
- 仓库外：merge-p0-tail、merge-p1-ing、merge-p1-fin、sec-scope2 已合入 main，不再是进行中。2026-11-14 15:59 查看 `%TEMP%\cx-pw\backend\`，没有 `_archive/` 子目录；旧卡是否已逐份归档未核实，本轮不移动、不修改。之后新任务卡只从本目录生成。
