# Stage 5（P3-BACKEND）全域实施路线规划（PLAN）

- **状态：** Stage 5A（底座 `0061_p3_gl_fin_core` + 5 块 41 接口）与 Stage 5B（底座 `0062_p3_tax_exp_twin` + 5 块 45 接口）共 **86 接口**全部完成并通过 P3 包级隔离 SQLite 关账验收（全库 **146 表** / 累计 **356 个 `/api/v1` 接口**；MySQL 8.4 按 D4 路径 B 待专用服务器补验），下一步推进 `Stage 6 (FE-P3)`
- **依据：** [MASTER_PLAN.md](../MASTER_PLAN.md)、[SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)（§5.10–§5.13、§5.25、§8.1）、[OpenAPI 草案](../../design/08/openapi-draft.yaml)、[实体目录](../../design/08/ontology-entities.yaml)、[07 成本记账与补货计划补齐](../../design/07-成本记账与补货计划补齐.md)。
- **工程规则：** [rules.md](../rules.md)、[acceptance.md](../acceptance.md)、[任务总览](../README.md)。

## 1. 阶段总账与双微批次路线

P3 全域共 **86 个 `/api/v1` 接口**（`P3-01` 资金/总账/成本/税务/报销预算 71 接口 + `P3-02` 数字孪生与推演 15 接口；其中 `§5.10` 新增 10 + `§5.11` 31 + `§5.12` 6 + `§5.13` 24 + `§5.25` 15 = 86），拆分为 2 个微批次、10 张单功能任务卡串行/并发交付：

| 微批次 | 包含模块 | 接口数 | 迁移号 | 关键共用依赖与编排策略 |
|---|---|---|---|---|
| **Stage 5A（核心总账与资金成本，41 接口，`270 → 311`）** | [P3-01-vouchers](P3-01-vouchers.md) (10) + [P3-01-funds](P3-01-funds.md) (10) + [P3-01-cost](P3-01-cost.md) (8) + [P3-01-statements-fx](P3-01-statements-fx.md) (5) + [P3-01-period-opening](P3-01-period-opening.md) (8) | 41 | `0061_p3_gl_fin_core`（`120 → 134` 表） | **先串行底座（Task S5A-0）**：ORM 扩展（`voucher`/`settlement`/`issue` + 14 张新表）、`0061` 单链迁移、`grant_mysql.sql`/`grant_pg.sql` 授权更新、`ledger/write_service.py` 唯一写账底座；**后 4 窗口滑动并发池**交付 5 块正交路由与测试 |
| **Stage 5B（税务、报销预算与数字孪生，45 接口，`311 → 356` + P3 包级关账）** | [P3-01-tax](P3-01-tax.md) (6) + [P3-01-claims-policies](P3-01-claims-policies.md) (9) + [P3-01-loans-trips-budgets](P3-01-loans-trips-budgets.md) (15) + [P3-02-twin-state-drifts](P3-02-twin-state-drifts.md) (8) + [P3-02-twin-scenarios](P3-02-twin-scenarios.md) (7) | 45 | `0062` | **先串行底座**：`0062` 单链迁移与授权脚本更新；**后 4 窗口滑动并发池**交付 5 块并叠加 P3 全 86 接口 `21 角色×AI` 矩阵、三路径一致性与推演零正式库写入闭环 |

> 说明：§5.13 `exp` 共 24 个接口，按实体边界实际落入 `P3-01-claims-policies`（报销单 6 + 费用标准 3 = 9 接口）与 `P3-01-loans-trips-budgets`（借款 6 + 差旅 5 + 预算 4 = 15 接口），两卡合计严格等于 24 个接口；Stage 5B 合计严格等于 45 个接口，P3 全包合计严格等于 86 个接口。

## 2. 分阶段实施详情与跨块依赖

### 2.1 Stage 5A：Task S5A-0 底座 + 5 个并行功能块（迁移 `0061`）

1. **Task S5A-0（串行底座）**：
   - `voucher`（`store_id` 放宽可空并新增 `voucher_no`、`docstatus`、`origin`、`on_behalf_of`、`reverses_voucher_id`、`reversed_by_voucher_id`、`replaces_voucher_id`、`adjusts_voucher_id`、`company_id`、`provenance_json`、`updated_at`）、`settlement`（`source`、`status`、`voucher_id`）、`issue`（`tags_json`）三表增量改造；
   - 新建 14 张 P3 核心表（`fx_rate_daily`、`settlement_split_line`、`cash_transaction`、`clearing`、`accounting_period`、`period_reopen_request`、`cogs_run`、`fx_revaluation`、`landed_cost_voucher`、`landed_cost_charge`、`landed_cost_allocation`、`opening_batch`、`opening_stock_line`、`opening_invoice_line`），全库 `120 → 134` 张业务表；
   - `config/accounts.example.yaml` 补齐 07 §0.3 新增 16 键及 `bank_deposit.direction: either`；
   - `src/crosserp/ledger/write_service.py` 新增 `P3_DEMO_ACCOUNTS`、`resolve_posting_accounts`、`create_balanced_voucher_draft`、`revise_voucher_draft`、`post_approved_voucher`、`create_reversal_voucher_draft`；所有账务写操作只能经此唯一写账出口。
2. **Stage 5A 5 个功能块（写集正交，4 窗口并发）**：
   - `P3-01-vouchers`（10 接口）：凭证查询/规则/修改/提交/从利润或订单生成/红字冲销/可冲销候选/唯一导出；
   - `P3-01-funds`（10 接口）：结算清分/清分生单/异常打标签/应收应付及账龄/核销列表与提交/资金流水；
   - `P3-01-cost`（8 接口）：成本结转运行/到岸成本分摊单创建查询提交/GRNI 暂估余额/库存总账核对；
   - `P3-01-statements-fx`（5 接口）：总账明细账/科目余额表/三大报表/期末未实现汇兑重估；
   - `P3-01-period-opening`（8 接口）：会计期间与结账清单/关账/反结账申请与列表/期初批次导入试算启用。

### 2.2 Stage 5B：税务、报销预算与数字孪生（迁移 `0062`）

1. **`P3-01-tax`（6 接口）**：VAT 申报跟踪与提交（只计提/备查不对外申报）、出口退税单证上传/齐套校验/登记申报；
2. **`P3-01-claims-policies`（9 接口）**：报销单全生命周期（创建/详情/修改/提交/打款）与费用标准（查询/创建/修改）；
3. **`P3-01-loans-trips-budgets`（15 接口）**：员工借款（创建/查询/还款/冲抵/付款）、差旅申请（创建/提交/智能匹配建议与确认）、预算（查询/详情/编制/调整申请）；
4. **`P3-02-twin-state-drifts`（8 接口）**：企业孪生总览、时点状态回看、同步保真状态、历史快照列表、孪生偏差列表/纠偏/接受/转交升级；
5. **`P3-02-twin-scenarios`（7 接口）**：手动快照、派生推演、副本模拟（推演期间严禁写正式库）、基线对比、转真实草稿（对所有具推演权限角色开放并逐条重验权限与审批）与归档。

## 3. 迁移号与门禁规范

1. **单链迁移号段**：
   - `0061_p3_gl_fin_core`：Stage 5A（接 `0060_dash_reports`，全库 `120 → 134` 张业务表）；
   - `0062_*`：Stage 5B（接 `0061_p3_gl_fin_core`）。
2. **硬性红线**：
   - 全仓账务写出与过账只能调用 `src/crosserp/ledger/write_service.py`，禁止业务路由直接写入 `Voucher`/`VoucherLine` 或修改 `Voucher.state`；
   - 金额一律万分位整数 `Money = {amountMinor: int, currency}`（`SCALE = 10000`）或 `Decimal`，禁止浮点与 AI 计算金额；
   - 推演副本操作（`simulate`）期间严禁写入正式业务表；
   - 严格通过 `check_merge_guard.py`（0 命中）、`check_grants_cover_all_tables.py`、`check_api_contract.py`、`check_doc_links.py`、`ruff`、`mypy` 与隔离 SQLite 迁移往返及矩阵/三路径验收（MySQL 8.4 按 D4 路径 B 探测挂账）。
