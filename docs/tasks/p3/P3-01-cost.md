# 成本结转、到岸分摊与暂估对账（P3-01-cost）

- **状态：** 未开工（Stage 5A 并行块，依赖 Task S5A-0 `0061_p3_gl_fin_core` 与 `write_service.py` 底座）
- **功能包：** P3-01（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.11、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`、[07 设计](../../design/07-成本记账与补货计划补齐.md) 第 A 章

## 方向与业务价值

实现移动加权出库成本结转运行、头程到岸成本分摊单（按计费重/实重/体积/件数/货值/自定义权重分摊至批次×SKU，拆分为在库与已售并处理尾差）、GRNI 暂估应付余额查询及库存台账与总账核对。

## 范围：接口与实体动作

共 8 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /accounting/cogs-runs` | `CogsRun.list` | `stock_ledger:read` | none | L1 | 710 | 11903 | — | 前端已声明 |
| `POST /accounting/cogs-runs` | `CogsRun.create` | `journal_entry:create` | high | L2 | 711 | 11903 | Record | 前端已声明 |
| `GET /accounting/landed-cost-vouchers` | `LandedCostVoucher.list` | `landed_cost_voucher:read` | none | L1 | 714 | 12097 | — | 推断 |
| `POST /accounting/landed-cost-vouchers` | `LandedCostVoucher.create` | `landed_cost_voucher:create` | high | L2 | 715 | 12097 | Record | 推断 |
| `GET /accounting/landed-cost-vouchers/{id}` | `LandedCostVoucher.get` | `landed_cost_voucher:read` | none | L1 | 716 | 12188 | — | 推断 |
| `POST /accounting/landed-cost-vouchers/{id}/submit` | `LandedCostVoucher.submit` | `landed_cost_voucher:submit` | high | L2 | 717 | 12231 | ActionInput | 推断 |
| `GET /accounting/grni` | `LedgerView.list` | `purchase_receipt:read` | none | L1 | 718 | 12286 | — | 推断 |
| `GET /accounting/inventory-reconciliation` | `LedgerView.list` | `stock_ledger:report` | none | L1 | 719 | 12328 | — | 推断 |

涉及实体（目录位置）：`CogsRun`（`ontology-entities.yaml` 第 4254 行）、`LandedCostVoucher`（第 4334 行）、`LedgerView`（第 4165 行）

## 依赖

- Task S5A-0（`0061_p3_gl_fin_core` 新增 `cogs_run`、`landed_cost_voucher`、`landed_cost_charge`、`landed_cost_allocation`）与 `write_service.py`。
- P2-01 `stock_movement` / `shipment` / `shipment_charge` 与 P2-02 `purchase_receipt`。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService.store_scope` / `warehouse_scope`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`；`CogsRun` 与 `LandedCostVoucher` 凭证生成和过账统一走 `crosserp.ledger.write_service`；如到岸分摊影响在库余额成本，台账调价必须经 `crosserp.inv.posting` 保持只追加流水。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`CogsRun.list`、`LandedCostVoucher.list`、`LandedCostVoucher.get`、`LedgerView.list`
- **high**（高风险，AI 最多起草/待审）：`CogsRun.create`、`LandedCostVoucher.create`、`LandedCostVoucher.submit`
- 权限点：`stock_ledger:read`、`journal_entry:create`、`landed_cost_voucher:read`、`landed_cost_voucher:create`、`landed_cost_voucher:submit`、`purchase_receipt:read`、`stock_ledger:report`。

## 金额与时区

- 移动加权成本结转取已确认出库 `stock_movement.amount_delta` 绝对值之和，借 `cogs`、贷 `inventory`。
- 到岸成本分摊严格按 07 A-5.2：`rounded_i = round_half_up(pool * weight_i / weight_sum)`，尾差 `tail = pool - sum(rounded_i)` 加至绝对值最大行（并列加至最后一行）；分摊权重合计为 0 时拒绝并整单失败。
- 在库/已售按数量拆进 `inventory` / `cogs`（对方科目 `landed_cost_clearing`），尾差规则同上。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；未授权角色或范围外访问严格按 404/403 拦截。
2. 07 A-5.2 等权尾差用例（1,200,001 拆为 600,001 与 600,000）与在库/已售拆分逐分精确。
3. 权重合计为 0、缺外币汇率或已结账期间均明确报错拒绝；`LandedCostVoucher.submit` 审批前不写账、批准后才过账。
4. `GET /accounting/grni` 与 `GET /accounting/inventory-reconciliation` 精确对齐台账余额与已过账科目余额。
5. `check_merge_guard.py` 0 命中。

## 不做

- 不启用制造业 BOM/标准成本财务过账；不重算已结账月份历史库存流水。
