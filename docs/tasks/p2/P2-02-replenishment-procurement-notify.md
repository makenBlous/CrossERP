# 补货、采购与站内通知（P2-02-replenishment-procurement-notify 功能包）

- **旧任务卡：** [backend-phases.md P2-02](../_archive/backend-phases.md)（已归档）；仓库外无
- **状态：** 已完成实施与 P2 包级关账（Stage 3C-1 采购 8 块 32 接口 `0053`–`0057` + Stage 3C-2 补货/通知/工作台 6 块 31 接口 `0058`–`0060`，全库 120 表 / 累计 270 个 `/api/v1` 接口，P2 全 115 接口通过隔离 SQLite 包级验收；MySQL 8.4 按路径 B 挂账待专用服务器补验）
- **设计依据：** [08 v4](../../design/08-后端模块与API设计.md) 第 8.1 节分期；[实体目录](../../design/08/ontology-entities.yaml)、[OpenAPI 草案](../../design/08/openapi-draft.yaml)
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)

## 方向与业务价值

打通「补货 → 采购 → 收货 → 头程 → 出库」，并提供站内待办和工作台。

## 范围

路径前缀 `/inventory/replenishment/*`、`/procurement/*`、`/notify/*`、`/dashboard/*`、`/reports/*`。补货计算、到岸成本相关口径见 [07 设计](../../design/07-成本记账与补货计划补齐.md)。依据 08 v4 第 5.7 节（补货部分）、第 5.8 节（proc，32 个）、第 5.17 节（notify 的站内部分）、第 5.4 节（dash，10 个）；补货计算见 07 设计。

## 涉及实体

`ReplenishmentPlan`、`DemandFactor`、`Supplier`、`PurchaseOrder`、`PurchaseReceipt`、`PurchaseReturn`、`Rfq`、`PurchaseContract`、`SupplierScore`、`SupplierStatement`、`Notification`、`Subscription`、`NotifyRule`、`NotifyChannel`、`DashboardView`、`Report` 等。

## 权限与 AI 风险

计划试算 `low`；采购、合同、询价和退货草稿多为 `medium`；供应商维护、收货、提交和争议处理 `high`；采购订单取消 `critical`。审批不设金额上限。

## 依赖

P2-01、P0-03。

## 功能拆分（每个功能一个文件、一个工作树）

全部 14 个子功能块均已在 Stage 3C-1（`0053`–`0057`）与 Stage 3C-2（`0058`–`0060`）完成实施并通过隔离 SQLite 验收与 P2 包级关账：

- [P2-02-supplier](P2-02-supplier.md)
- [P2-02-po](P2-02-po.md)
- [P2-02-receipt](P2-02-receipt.md)
- [P2-02-preturn](P2-02-preturn.md)
- [P2-02-rfq](P2-02-rfq.md)
- [P2-02-contract](P2-02-contract.md)
- [P2-02-score](P2-02-score.md)
- [P2-02-statement](P2-02-statement.md)
- [P2-02-plan](P2-02-plan.md)
- [P2-02-demand](P2-02-demand.md)
- [P2-02-notify](P2-02-notify.md)
- [P2-02-notifyset](P2-02-notifyset.md)
- [P2-02-dash](P2-02-dash.md)
- [P2-02-reports](P2-02-reports.md)

## 包级验收标准（全部功能合入后逐条验证）

1. `uv run pytest tests/web tests/integration -k "replenish or procurement or notification" -q` 通过。
2. 采购状态机非法跳转返回统一错误；计划版本可追溯。
3. 通知查询与已读动作按本人范围；P1-02-issue 的转交改为生成真实站内通知。
4. 包内每个功能文件的验收标准全部通过，且各自的独立验收报告结论为"通过"。
5. 同一动作三路径一致：网页、主/子智能体（带委托通行证）、导入投射的成功结果、拒绝原因和审计字段一致（08 第 8.1 节）。
6. 21 角色 × AI 开/关 的真实接口回归通过（08 第 8.1 节）。
7. 迁移往返：MySQL 8.4 与 SQLite 都 `upgrade head → downgrade base → upgrade head`，单一 head。
8. 不删除已有测试；安全断言无放松（check_merge_guard 对包内全部合并提交 0 未豁免命中）。
9. mock 点击与 OpenAPI 契约一致；前端默认 mock 模式回归不变；密钥扫描无命中。

## 进度

Stage 3C-1（采购与供应商 8 块 32 接口，迁移 `0053`–`0057`，commit `7de2c6ca` 合入）与 Stage 3C-2（`demand` / `plan` / `notify` / `notifyset` / `dash` / `reports` 6 块 31 接口，迁移 `0058`–`0060`）已全部交付并通过 P2 全 115 接口包级关账验收（全库 120 表 / 270 个 `/api/v1` 接口；MySQL 8.4 按路径 B 挂账）；下一步进入 `Task 11: Stage 4 (FE-P2)`。

## 待定 / 需拍板

补货阈值和采购审批模板使用演示默认值，真实使用前需核实。
