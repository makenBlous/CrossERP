# 会计期间结账、反结账与期初建账（P3-01-period-opening）

- **状态：** 未开工（Stage 5A 并行块，依赖 Task S5A-0 `0061_p3_gl_fin_core` 与 `write_service.py` 底座）
- **功能包：** P3-01（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.11、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`、[07 设计](../../design/07-成本记账与补货计划补齐.md) B-5.2/B-5.3

## 方向与业务价值

实现会计期间管理与 7 项结账清单校验、期末关账、反结账申请与审批红字冲销、以及期初科目/库存/应收应付三类数据导入、试算平衡与启用锁定。

## 范围：接口与实体动作

共 8 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /accounting/periods` | `AccountingPeriod.list` | `period_closing_voucher:read` | none | L1 | 706 | 11714 | — | 前端已声明 |
| `POST /accounting/periods/{period}/close` | `AccountingPeriod.close` | `period_closing_voucher:approve` | critical | L0 | 707 | 11751 | ActionInput | 前端已声明 |
| `GET /accounting/period-reopen-requests` | `AccountingPeriod.list` | `period_closing_voucher:cancel` | none | L1 | 708 | 11806 | — | 推断 |
| `POST /accounting/periods/{period}/reopen-requests` | `AccountingPeriod.reopen_requests` | `period_closing_voucher:cancel` | critical | L0 | 709 | 11848 | Record | 推断 |
| `GET /accounting/opening` | `OpeningBatch.list` | `journal_entry:create` | none | L1 | 720 | 12370 | — | 推断 |
| `POST /accounting/opening/imports` | `IngestBatch.create` | `journal_entry:create` | high | L2 | 721 | 12407 | Record | 推断 |
| `POST /accounting/opening/trial` | `OpeningBatch.trial` | `journal_entry:create` | low | L3 | 722 | 12471 | Record | 推断 |
| `POST /accounting/opening/activate` | `OpeningBatch.activate` | `journal_entry:submit` | critical | L0 | 723 | 12521 | ActionInput | 推断 |

涉及实体（目录位置）：`AccountingPeriod`（`ontology-entities.yaml` 第 4196 行）、`OpeningBatch`（第 4396 行）

## 依赖

- Task S5A-0（`0061_p3_gl_fin_core` 新增 `accounting_period`、`period_reopen_request`、`opening_batch`、`opening_stock_line`、`opening_invoice_line`）与 `write_service.py`。
- P2-01 `crosserp.inv.posting.post_stock_movement`（期初启用同步写入期初库存余额与流水）。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService`、`ApprovalGateway.submit`、`AuditRecorder`、`crosserp.inv.posting.post_stock_movement`、`crosserp.ledger.write_service`。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`AccountingPeriod.list`、`OpeningBatch.list`
- **low**（低风险，AI 可直接执行）：`OpeningBatch.trial`
- **high**（高风险，AI 最多起草/待审）：`IngestBatch.create`（`/accounting/opening/imports`）
- **critical**（危动作，AI 禁用，仅真人）：`AccountingPeriod.close`、`AccountingPeriod.reopen_requests`、`OpeningBatch.activate`
- 权限点：`period_closing_voucher:read`、`period_closing_voucher:approve`、`period_closing_voucher:cancel`、`journal_entry:create`、`journal_entry:submit`。

## 金额与时区

- 结账清单按 07 B-5.3 校验（未过账单据、库存与总账一致、汇率重估、GRNI 暂估、无 open 负库存、损益结转平衡、结算方案 A 完整），任一失败拒绝关账；关账生成损益结转凭证经 `write_service` 记账。
- 反结账审批记录 `closed_by_snapshot`（不能由原结账人或申请人自批），批准后通过 `create_reversal_voucher_draft` + `post_approved_voucher(..., allow_closed_period=True)` 冲销结转凭证并将期间设为 `reopened`。
- 期初试算要求借贷相等且库存期初合计等于 `inventory` 科目借方，差 1 个 `SCALE` 即拒绝启用，严禁“尾差进本年利润”抹平。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；AI 调用 3 个 `critical` 动作全部返回 403。
2. 结账清单有未过账单据或不满足项时 `close` 返回 409/422；期间 `closed` 后普通记账被 `write_service` 拦截返回 409 `PERIOD_CLOSED`。
3. 反结账审批严格执行职责分离（申请人/原关账人不可自批）。
4. 期初试算不平或库存期初金额不匹配时 `activate` 拒绝；启用成功后同时写入期初总账凭证与期初库存流水并锁定批次。
5. `check_merge_guard.py` 0 命中。

## 不做

- 不实现 07 B-11 已废弃的单人模式冷静期逻辑（统一按 08 v4 审批解析规则执行）。
