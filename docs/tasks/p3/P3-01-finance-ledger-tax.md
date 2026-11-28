# 资金、总账、核销与税务（P3-01-finance-ledger-tax 功能包）

- **旧任务卡：** [backend-phases.md P3-01](../_archive/backend-phases.md)（已归档）；仓库外无
- **状态：** 已完成 P3 包级隔离 SQLite 关账（Stage 5A 5 块 41 接口 `0061` + Stage 5B 3 块 30 接口 `0062` 共 71 接口，全库 146 表；MySQL 8.4 按 D4 路径 B 待专用服务器补验）
- **设计依据：** [08 v4](../../design/08-后端模块与API设计.md) 第 8.1 节分期；[实体目录](../../design/08/ontology-entities.yaml)、[OpenAPI 草案](../../design/08/openapi-draft.yaml)
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)

## 方向与业务价值

接入应收应付、核销、清分、总账、成本、税务、费用报销和预算；全部按 high 处理，只能经 ledger 写账。

## 范围

`finance`、`ledger`、`tax`、`expense`、`budget`；路径前缀 `/finance/receivables`、`/finance/payables`、`/finance/writeoffs`、`/ledger`、`/tax`、`/expenses`、`/budgets`。07 设计新增的到岸成本分摊、暂估差额、计价明细账、库存总账核对、冲销、期初、反结账审批、结算差额见 [07 设计](../../design/07-成本记账与补货计划补齐.md)。 依据 08 v4 第 5.10 节（其余结算与资金）、第 5.11 节（gl，31 个）、第 5.12 节（tax，6 个）、第 5.13 节（exp，24 个）；成本核算与记账补齐见 07 设计。

## 涉及实体

`Receivable`、`Payable`、`Writeoff`、`Voucher`、`VoucherLine`、`TaxRule`、`ExpenseClaim`、`Budget`。

## 权限与 AI 风险

所有查询 `none`；生成凭证、调账、过账、付款和核销等写账多为 `high`；凭证导出 `critical`；AI 只能起草/待审。

## 依赖

P1-03、P2-01、P0-03；唯一写出口 `ledger/write_service.py`。

## 功能拆分（每个功能一个文件、一个工作树）

已按 [Stage 5 实施路线规划](PLAN.md) 与 [08 v4](../../design/08-后端模块与API设计.md) §5.10–§5.13 拆分为 8 张单功能任务卡（共 71 个 `/api/v1` 接口；Stage 5A 先交付 5 块 41 接口，Stage 5B 交付税务与报销预算 3 块 30 接口）：

- **Stage 5A（总账与资金成本，41 接口，迁移 `0061_p3_gl_fin_core`）：**
  - [P3-01-vouchers](P3-01-vouchers.md)（10 接口：凭证全链路、生成规则与红字冲销）
  - [P3-01-funds](P3-01-funds.md)（10 接口：结算清分、AR/AP 账龄、核销与资金流水）
  - [P3-01-cost](P3-01-cost.md)（8 接口：成本结转运行、到岸成本分摊、GRNI 与库存核对）
  - [P3-01-statements-fx](P3-01-statements-fx.md)（5 接口：总账、科目余额表、三大报表与期末汇兑重估）
  - [P3-01-period-opening](P3-01-period-opening.md)（8 接口：会计期间结账、反结账审批与期初建账）
- **Stage 5B（税务与费用预算，30 接口，迁移 `0062`）：**
  - [P3-01-tax](P3-01-tax.md)（6 接口：VAT 跟踪与出口退税单证）
  - [P3-01-claims-policies](P3-01-claims-policies.md)（9 接口：报销单与费用标准）
  - [P3-01-loans-trips-budgets](P3-01-loans-trips-budgets.md)（15 接口：员工借款、差旅与预算）

## 包级验收标准（全部功能合入后逐条验证）

1. `uv run pytest tests/guard tests/integration tests/web -k "ledger or voucher or finance" -q` 通过。
2. 未审批写出返回 403；借贷逐分平衡。
3. 账务写入只经 `ledger/write_service.py`（全仓 grep 无第二写出口）。
4. 包内每个功能文件的验收标准全部通过，且各自的独立验收报告结论为"通过"。
5. 同一动作三路径一致：网页、主/子智能体（带委托通行证）、导入投射的成功结果、拒绝原因和审计字段一致（08 第 8.1 节）。
6. 21 角色 × AI 开/关 的真实接口回归通过（08 第 8.1 节）。
7. 迁移往返：MySQL 8.4 与 SQLite 都 `upgrade head → downgrade base → upgrade head`，单一 head。
8. 不删除已有测试；安全断言无放松（check_merge_guard 对包内全部合并提交 0 未豁免命中）。
9. mock 点击与 OpenAPI 契约一致；前端默认 mock 模式回归不变；密钥扫描无命中。

## 进度

已完成 Stage 5A（41 接口，`0061_p3_gl_fin_core`）与 Stage 5B（30 接口，`0062_p3_tax_exp_twin`）全部 8 块 71 接口，并通过 P3 包级隔离 SQLite 关账与 `21 角色×AI` 矩阵及三路径一致性验收（MySQL 8.4 按 D4 路径 B 挂账）。

## 待定 / 需拍板

科目编码、汇兑损益和税率使用演示默认值（08 第 12.2 节第 1 条），真实使用前需核实；外部账套先金蝶、再用友。
