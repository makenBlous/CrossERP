# P5-02a — CRM 客户、线索、商机、联系人、跟进与售后工单（24 接口）

- **所属功能包：** [P5-02-office-crm-ads](P5-02-office-crm-ads.md) | [Stage 10 总览](PLAN.md)
- **状态：** 已完成（`S10-2` 交付 24 接口，独立验收通过）
- **写集：** `src/crosserp/crm/`、`src/crosserp/api/routers/crm.py`、`tests/api/test_p5_crm.py`

## 接口清单（24 个）

`GET /crm/dashboard`、`GET /crm/accounts`、`POST /crm/accounts`、`GET /crm/accounts/{id}`、`POST /crm/accounts/{id}/deactivate`、`GET /crm/leads`、`POST /crm/leads`、`GET /crm/leads/{id}`、`PATCH /crm/leads/{id}/stage`、`POST /crm/leads/{id}/convert`、`GET /crm/opportunities`、`GET /crm/opportunities/{id}`、`POST /crm/opportunities/{id}/win`、`POST /crm/opportunities/{id}/lose`、`GET /crm/contacts`、`GET /crm/contacts/{id}`、`GET /crm/activities`、`POST /crm/activities`、`GET /crm/tickets`、`POST /crm/tickets`、`GET /crm/tickets/{id}`、`PATCH /crm/tickets/{id}/status`、`POST /crm/tickets/{id}/replies`、`GET /crm/reviews`。

## 业务与安全验收标准

1. **线索转化与赢单联动（修复断点 1）**：`Lead.convert` 原子生成或关联 `CrmCustomer`、`CrmContact`、`CrmOpportunity` 并更新线索阶段为 `converted`；`Opportunity.win` 将商机推进至 `won` 并按店铺数据范围校验后生成关联 `SalesOrder` 草稿（含 `SalesOrderLine`）写回 `sales_order_id`。
2. **联系人字段脱敏与数据范围**：`Contact.list`/`get` 通过 `permission_service.serialize` 对 `phone`/`email` 执行字段权限控制；涉及 `store_id` 的商机与评价读/写动作严格复用 `permission_service.store_scope` 隔离。
3. **工单对外回复审批**：`Ticket.replies` 为 `high` 风险（L2），Agent 发起或需审批时进入 `ApprovalGateway` 待审，通过后才写入对外回复记录。
4. **6 个中风险动作 24h 可撤销**：`Customer.create`（`Customer.cancel_draft`）、`Customer.deactivate`（`Customer.revert_deactivate`）、`Lead.create`（`Lead.cancel_draft`）、`Lead.convert`（`Lead.revert_convert`）、`Opportunity.win`（`Opportunity.revert_win` 同步作废仍为草稿的关联 `SalesOrder`）、`Opportunity.lose`（`Opportunity.revert_lose`）均经 `ActionDispatcher` 支持 24h 撤销。
