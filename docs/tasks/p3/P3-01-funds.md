# 结算清分、应收应付、核销与资金流水（P3-01-funds）

- **状态：** 未开工（Stage 5A 并行块，依赖 Task S5A-0 `0061_p3_gl_fin_core` 与 `write_service.py` 底座）
- **功能包：** P3-01（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.10、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`、[07 设计](../../design/07-成本记账与补货计划补齐.md) B-5.4/B-5.5

## 方向与业务价值

补齐 §5.10 剩余 10 个资金域接口：平台结算单清分及生单、对账异常打标签、应收应付账款及账龄视图、收付款核销候选与提交审批、银行/平台资金流水查询。

## 范围：接口与实体动作

共 10 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /finance/settlements/{id}/split` | `Settlement.read_split` | `payment_reconciliation:read` | none | L1 | 661 | 9770 | — | 推断 |
| `POST /finance/settlements/{id}/split/draft-voucher` | `Settlement.split_draft_voucher` | `journal_entry:create` | high | L2 | 662 | 9817 | Record | 推断 |
| `POST /finance/issues/{id}/tag` | `ReconIssue.tag` | `integration:write` | low | L3 | 669 | 10150 | Record | 推断 |
| `GET /finance/ar` | `ReceivableView.list` | `report:read` | none | L1 | 681 | 10742 | — | 推断 |
| `GET /finance/ar/aging` | `ReceivableView.read_aging` | `report:read` | none | L1 | 682 | 10784 | — | 推断 |
| `GET /finance/ap` | `PayableView.list` | `accounts_payable:read` | none | L1 | 683 | 10826 | — | 推断 |
| `GET /finance/ap/aging` | `PayableView.read_aging` | `accounts_payable:read` | none | L1 | 684 | 10868 | — | 推断 |
| `GET /finance/clearing` | `Clearing.list` | `payment_entry:read` | none | L1 | 685 | 10910 | — | 推断 |
| `POST /finance/clearing/submit` | `Clearing.submit` | `approval:create` | high | L2 | 686 | 10952 | Record | 推断 |
| `GET /finance/cash` | `CashTransaction.list` | `payment_entry:read` | none | L1 | 687 | 11002 | — | 推断 |

涉及实体（目录位置）：`Settlement`、`ReconIssue`、`ReceivableView`、`PayableView`、`Clearing`（`ontology-entities.yaml` 第 3946 行）、`CashTransaction`（第 3989 行）

## 依赖

- Task S5A-0（`0061_p3_gl_fin_core` 新增 `settlement_split_line`、`cash_transaction`、`clearing`、`fx_rate_daily`、`issue.tags_json`、`settlement` 扩展列）与 `write_service.py`。
- P1-03 结算/对账/费用映射与 P2-02 采购对账/收货底座。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService.store_scope` / `apply_store_scope`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`；清分凭证与核销凭证草稿及审批过账统一经 `crosserp.ledger.write_service`。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`Settlement.read_split`、`ReceivableView.list`、`ReceivableView.read_aging`、`PayableView.list`、`PayableView.read_aging`、`Clearing.list`、`CashTransaction.list`
- **low**（低风险，AI 可直接执行）：`ReconIssue.tag`（白名单标签校验）
- **high**（高风险，AI 最多起草/待审）：`Settlement.split_draft_voucher`、`Clearing.submit`
- 权限点：`payment_reconciliation:read`、`journal_entry:create`、`integration:write`、`report:read`、`accounts_payable:read`、`payment_entry:read`、`approval:create`。

## 金额与时区

- 清分遵循方案 A：同一结算单共用结束日/过账日汇率，校验 `platform_receivable` 净额等于 `payout_fc * rate`（`round_half_up`），存在未确认 `fee_map` 映射或金额不平时拒绝生成草稿；
- 打款核销按 07 B-5.5 确定性匹配，`实收本位币 = round_half_up(payout_fc * payout_rate)`、`已实现汇差 = 账面应收 - 实收本位币 - 银行手续费`，核销两侧金额与补平衡行必须借贷相等。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；权限/范围/幂等/版本冲突行为符合 `rules.md`。
2. 存在未确认费用映射或清分不平时 `split/draft-voucher` 拒绝提交；`Clearing.submit` 仅走 `write_service` 生草稿并经审批后 `post_approved_voucher` 过账。
3. AR/AP 账龄按截止日精确分桶且金额全部为万分位 `Money`。
4. `ReconIssue.tag` 只允许白名单标签，非白名单标签返回 422；所有写入含完整审计链且全新 Session 可查。
5. `check_merge_guard.py` 0 命中。

## 不做

- 不覆盖 P1-03 已交付的 24 个 `/finance/*` 接口；不接入真实银行直连。
