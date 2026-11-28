# 费用报销与费用标准（P3-01-claims-policies）

- **状态：** 已完成 Stage 5B 实现与隔离 SQLite 独立验收（合流提交 `c43fe7a`；MySQL 8.4 按 D4 路径 B 待专用服务器补验）
- **功能包：** P3-01（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.13、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`

## 方向与业务价值

交付报销单列表、创建、详情、草稿修改、提交审批、出纳打款（生成凭证草稿），以及费用标准的查询、新建与修改（与报销审批职责分离）。

## 范围：接口与实体动作

共 9 个接口（与 [P3-01-loans-trips-budgets](P3-01-loans-trips-budgets.md) 15 接口共同构成 §5.13 全部 24 个接口）。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /expense/claims` | `ExpenseClaim.list` | `expense_claim:read` | none | L1 | 741 | 12829 | — | 前端已声明 |
| `POST /expense/claims` | `ExpenseClaim.create` | `expense_claim:create` | high | L2 | 742 | 12829 | Record | 前端已声明 |
| `GET /expense/claims/{id}` | `ExpenseClaim.get` | `expense_claim:read` | none | L1 | 743 | 12922 | — | 前端已声明 |
| `PATCH /expense/claims/{id}` | `ExpenseClaim.update` | `expense_claim:write` | high | L2 | 744 | 12922 | Record | 推断 |
| `POST /expense/claims/{id}/submit` | `ExpenseClaim.submit` | `expense_claim:submit` | high | L2 | 745 | 13017 | ActionInput | 前端已声明 |
| `POST /expense/claims/{id}/pay` | `ExpenseClaim.pay` | `payment_entry:submit` | critical | L0 | 746 | 13073 | ActionInput | 推断 |
| `GET /expense/policies` | `ExpensePolicy.list` | `expense_claim_type:read` | none | L1 | 757 | 13626 | — | 前端已声明 |
| `POST /expense/policies` | `ExpensePolicy.create` | `expense_claim_type:write` | critical | L0 | 758 | 13626 | Record | 推断 |
| `PATCH /expense/policies/{id}` | `ExpensePolicy.update` | `expense_claim_type:write` | critical | L0 | 759 | 13716 | Record | 前端已声明 |

涉及实体（目录位置）：`ExpenseClaim`（`ontology-entities.yaml` 第 4551 行）、`ExpensePolicy`（第 4790 行）

## 依赖

- Stage 5A 合入与 `0062` 迁移（`expense_claim`、`expense_policy` 等表）。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`、`crosserp.ledger.write_service`。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`ExpenseClaim.list`、`ExpenseClaim.get`、`ExpensePolicy.list`
- **high**（高风险，AI 最多起草/待审）：`ExpenseClaim.create`、`ExpenseClaim.update`、`ExpenseClaim.submit`
- **critical**（危动作，AI 禁用，仅真人）：`ExpenseClaim.pay`、`ExpensePolicy.create`、`ExpensePolicy.update`
- 权限点：`expense_claim:read`、`expense_claim:create`、`expense_claim:write`、`expense_claim:submit`、`payment_entry:submit`、`expense_claim_type:read`、`expense_claim_type:write`。

## 金额与时区

- 报销金额采用万分位 `Money`，仅审批通过的报销单允许 `pay`，打款经 `write_service.create_balanced_voucher_draft` 生成凭证草稿，不绕过写账出口；费用标准修改与报销审批保留职责分离，且不设金额门槛（单级审批，按 08 v4 解析审批人）。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；AI 调用 `pay` / `ExpensePolicy.create` / `ExpensePolicy.update` 拦截 403。
2. 未审批报销单禁止 `pay`；打款生成的凭证借贷平衡并可追溯至 `ExpenseClaim`。
3. 个人/部门/全部数据范围隔离、幂等、乐观锁与审计均通过。
4. `check_merge_guard.py` 0 命中。

## 不做

- 不自建独立 `/expense/claims/{id}/decide` 审批接口（契约调整 `#1` 统一走 `POST /approvals/{id}/decide`）。
