# 凭证与冲销全链路（P3-01-vouchers）

- **状态：** 已完成 Stage 5A 实现与隔离 SQLite 独立验收（提交 `372a81b` / `105d4d3`；MySQL 8.4 按 D4 路径 B 待专用服务器补验）
- **功能包：** P3-01（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.11、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`、[07 设计](../../design/07-成本记账与补货计划补齐.md) B-5.1

## 方向与业务价值

交付凭证列表、详情、草稿修改、提交审批、由利润/订单生成草稿、生成规则查询、唯一出口导出、全额红字冲销与可冲销候选查询，打通从业务草稿到审批过账及红字冲销的唯一总账主链。

## 范围：接口与实体动作

共 10 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /finance/vouchers` | `Voucher.list` | `journal_entry:read` | none | L1 | 694 | 11086 | — | 已有 |
| `GET /finance/vouchers/{id}` | `Voucher.get` | `journal_entry:read` | none | L1 | 695 | 11129 | — | 已有 |
| `PATCH /finance/vouchers/{id}` | `Voucher.update` | `journal_entry:write` | high | L2 | 724 | 11129 | Record | 推断 |
| `POST /finance/vouchers/{id}/submit` | `Voucher.submit` | `journal_entry:submit` | high | L2 | 696 | 11225 | ActionInput | 已有 |
| `POST /finance/vouchers/from-profit` | `Voucher.from_profit` | `journal_entry:create` | high | L2 | 697 | 11282 | Record | 已有 |
| `POST /finance/vouchers/from-order` | `Voucher.from_order` | `journal_entry:create` | high | L2 | 698 | 11333 | Record | 前端已声明 |
| `GET /finance/voucher-rules` | `Voucher.list` | `journal_entry:read` | none | L1 | 699 | 11384 | — | 前端已声明 |
| `POST /finance/vouchers/{id}/exports` | `Voucher.exports` | `journal_entry:export` | critical | L0 | 700 | 11426 | Record | 已有 |
| `POST /finance/vouchers/{id}/reverse` | `Voucher.reverse` | `journal_entry:write` | high | L2 | 701 | 11487 | Record | 推断 |
| `GET /accounting/reversals/candidates` | `Voucher.read_candidates` | `journal_entry:write` | none | L1 | 702 | 11543 | — | 推断 |

涉及实体（目录位置）：`Voucher`（`ontology-entities.yaml` 第 4042 行）

## 依赖

- Task S5A-0（`0061_p3_gl_fin_core` 迁移与 `ledger/write_service.py` 新增 P3 写账原语）已落定。
- P1-03 利润快照与 P2-01 销售订单已合入。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService.store_scope` / `apply_store_scope`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`；全部凭证写草稿、改草稿、审批过账与红字冲销必须经 `crosserp.ledger.write_service`（`create_balanced_voucher_draft`、`revise_voucher_draft`、`post_approved_voucher`、`create_reversal_voucher_draft`、`export`），严禁路由直接 `session.add(Voucher(...))` 或改写 `Voucher.state`。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`Voucher.list`、`Voucher.get`、`Voucher.read_candidates`
- **high**（高风险，AI 最多起草/待审或退回发起人确认，审批前不过账）：`Voucher.update`、`Voucher.submit`、`Voucher.from_profit`、`Voucher.from_order`、`Voucher.reverse`
- **critical**（危动作，AI 禁用，仅真人）：`Voucher.exports`
- 权限点：`journal_entry:read`、`journal_entry:write`、`journal_entry:create`、`journal_entry:submit`、`journal_entry:export`。

## 金额与时区

- 借贷逐分平衡（`Money` 万分位整数 `SCALE = 10000`），禁止浮点；单行非负且只能单边有数；占位编码 `待会计核实-*` 禁止过账。
- 红字冲销全额对调原凭证分录借贷方向（`reverses_voucher_id` / `reversed_by_voucher_id`），禁止部分冲销；冲销目标期间若已 `closed` 返回 `409 PERIOD_CLOSED`。
- 时间存 UTC，期间按自然月 `YYYY-MM`。

## 与导入、店铺范围、审批、撤销的衔接

- `store_id` 非空凭证按 `store_scope` 隔离；公司级总账凭证（`store_id is None`）仅对具全部店铺权限或合法公司范围访问可见。
- `Voucher.submit` 锁定 `approval/payload.py` 内容哈希并在 `approval.decided` 通过时调用 `post_approved_voucher` 过账。

## 验收标准（逐条可测试）

1. `api_endpoint` 元数据与 OpenAPI 草案 100% 一致（`check_api_contract.py` 通过）。
2. 有权 200/201；无权 404；不存在 404；未登录 401；范围外写 403 `DATA_SCOPE_DENIED`；`expectedVersion` 冲突 409。
3. 借贷不平返回 422 `LEDGER_UNBALANCED`；占位科目过账返回 422 `PLACEHOLDER_ACCOUNT_CODE`；未审批过账返回 403；重复冲销或非 `posted` 冲销返回 409 `ILLEGAL_TRANSITION`；已结账期间返回 409 `PERIOD_CLOSED`。
4. 导出仅走 `write_service.export` 消费一次性审批令牌；AI 调用 `Voucher.exports` 拦截返回 403。
5. 幂等隔离、审计链（`actor_type` / `on_behalf_of` / `request_id`）及全新 Session 可查结果全部验证通过。
6. `check_merge_guard.py` 0 命中。

## 不做

- 不在本块实现结算清分、核销、结账与汇兑重估；不手工修改已过账凭证分录。
