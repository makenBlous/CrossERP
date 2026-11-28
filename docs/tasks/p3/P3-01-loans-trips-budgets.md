# 员工借款、差旅申请与预算管理（P3-01-loans-trips-budgets）

- **状态：** 已完成 Stage 5B 实现与隔离 SQLite 独立验收（合流提交 `ca81fcc`；MySQL 8.4 按 D4 路径 B 待专用服务器补验）
- **功能包：** P3-01（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.13、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`

## 方向与业务价值

交付员工借款及还款/冲抵/付款、差旅申请及 AI 匹配建议与人工确认、预算查询/编制与调整审批申请。

## 范围：接口与实体动作

共 15 个接口（与 [P3-01-claims-policies](P3-01-claims-policies.md) 9 接口共同构成 §5.13 全部 24 个接口）。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /expense/loans` | `EmployeeAdvance.list` | `employee_advance:read` | none | L1 | 747 | 13127 | — | 前端已声明 |
| `POST /expense/loans` | `EmployeeAdvance.create` | `employee_advance:create` | high | L2 | 748 | 13127 | Record | 推断 |
| `GET /expense/loans/{id}` | `EmployeeAdvance.get` | `employee_advance:read` | none | L1 | 749 | 13217 | — | 前端已声明 |
| `POST /expense/loans/{id}/repay` | `EmployeeAdvance.repay` | `employee_advance:write` | critical | L0 | 750 | 13260 | Record | 前端已声明 |
| `POST /expense/loans/{id}/offset` | `EmployeeAdvance.offset` | `employee_advance:write` | high | L2 | 751 | 13315 | Record | 前端已声明 |
| `POST /expense/loans/{id}/pay` | `EmployeeAdvance.pay` | `employee_advance:submit` | high | L2 | 764 | 25273 | ActionInput | 推断 |
| `GET /expense/trips` | `TravelRequest.list` | `travel_request:read` | none | L1 | 752 | 13370 | — | 前端已声明 |
| `POST /expense/trips` | `TravelRequest.create` | `travel_request:create` | medium | L3 | 753 | 13370 | Record | 前端已声明 |
| `POST /expense/trips/{id}/submit` | `TravelRequest.submit` | `travel_request:submit` | high | L2 | 754 | 13461 | ActionInput | 前端已声明 |
| `POST /expense/trips/{id}/match-suggestion` | `TravelRequest.match_suggestion` | `travel_request:read` | low | L3 | 755 | 13516 | ActionInput | 前端已声明 |
| `POST /expense/trips/{id}/match` | `TravelRequest.match` | `travel_request:write` | high | L2 | 756 | 13571 | Record | 前端已声明 |
| `GET /budget/budgets` | `Budget.list` | `budget:read` | none | L1 | 760 | 13770 | — | 前端已声明 |
| `GET /budget/budgets/{id}` | `Budget.get` | `budget:read` | none | L1 | 761 | 13812 | — | 前端已声明 |
| `PATCH /budget/budgets/{id}` | `Budget.update` | `budget:write` | critical | L0 | 762 | 13812 | Record | 前端已声明 |
| `POST /budget/budgets/{id}/adjustments` | `Budget.adjustments` | `budget:submit` | high | L2 | 763 | 13908 | Record | 推断 |

涉及实体（目录位置）：`EmployeeAdvance`（`ontology-entities.yaml` 第 4637 行）、`TravelRequest`（第 4720 行）、`Budget`（第 4829 行）

## 依赖

- Stage 5A 合入、`0062` 迁移（`employee_advance`、`travel_request`、`budget` 等表）与 `P3-01-claims-policies` 报销实体。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`、`crosserp.ledger.write_service`。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`EmployeeAdvance.list`、`EmployeeAdvance.get`、`TravelRequest.list`、`Budget.list`、`Budget.get`
- **low**（低风险，AI 可直接执行）：`TravelRequest.match_suggestion`（只读匹配建议，不改资金/报销金额）
- **medium**（中风险，AI 可直接执行并写 `agent_undo` 24h 可撤销）：`TravelRequest.create`
- **high**（高风险，AI 最多起草/待审）：`EmployeeAdvance.create`、`EmployeeAdvance.offset`、`EmployeeAdvance.pay`、`TravelRequest.submit`、`TravelRequest.match`、`Budget.adjustments`
- **critical**（危动作，AI 禁用，仅真人）：`EmployeeAdvance.repay`、`Budget.update`
- 权限点：`employee_advance:{read,create,write,submit}`、`travel_request:{read,create,write,submit}`、`budget:{read,write,submit}`。

## 金额与时区

- 借款余额、还款、冲抵报销金额及预算占用额全部使用万分位 `Money`；借款付款 `pay` 与冲抵 `offset` 写账经 `write_service`。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；AI 调用 `repay` / `Budget.update` 拦截 403。
2. `TravelRequest.create` 具备 `agent_undo` 24h 可撤销记录；`match_suggestion` 不产生正式业务写入。
3. 借款还款/冲抵不得超过未还余额；预算调整走审批，审批前预算额度不变。
4. `check_merge_guard.py` 0 命中。

## 不做

- 不绕过审批直接生效预算调整或借款冲抵。
