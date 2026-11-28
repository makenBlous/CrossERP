# 总账查询、三大报表与汇兑重估（P3-01-statements-fx）

- **状态：** 未开工（Stage 5A 并行块，依赖 Task S5A-0 `0061_p3_gl_fin_core` 与 `write_service.py` 底座）
- **功能包：** P3-01（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.11、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`、[07 设计](../../design/07-成本记账与补货计划补齐.md) B-5.7

## 方向与业务价值

提供基于已过账凭证的总账/明细账查询、科目余额表、利润表/资产负债表/现金流量表三大报表投影，以及期末未实现汇兑损益重估与凭证草稿生成。

## 范围：接口与实体动作

共 5 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /accounting/gl` | `LedgerView.list` | `report:read` | none | L1 | 703 | 11585 | — | 前端已声明 |
| `GET /accounting/trial-balance` | `LedgerView.list` | `report:read` | none | L1 | 704 | 11627 | — | 前端已声明 |
| `GET /accounting/statements/{kind}` | `LedgerView.get` | `report:read` | none | L1 | 705 | 11669 | — | 前端已声明 |
| `GET /accounting/fx-revaluations` | `FxRevaluation.list` | `exchange_rate_revaluation:read` | none | L1 | 712 | 12000 | — | 前端已声明 |
| `POST /accounting/fx-revaluations/{id}/draft` | `FxRevaluation.draft` | `exchange_rate_revaluation:create` | high | L2 | 713 | 12042 | Record | 前端已声明 |

涉及实体（目录位置）：`LedgerView`（`ontology-entities.yaml` 第 4165 行）、`FxRevaluation`（第 4296 行）

## 依赖

- Task S5A-0（`0061_p3_gl_fin_core` 新增 `fx_revaluation`、`fx_rate_daily`）与 `write_service.py`。
- P3-01-vouchers 的 `Voucher` 过账状态口径（仅统计 `state == "posted"`，排除 `draft`/`pending`/`rejected`/`reversed`/`void`）。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService.store_scope`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`；`FxRevaluation.draft` 生成凭证草稿与审批过账统一走 `crosserp.ledger.write_service`。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`LedgerView.list`、`LedgerView.get`、`FxRevaluation.list`
- **high**（高风险，AI 最多起草/待审）：`FxRevaluation.draft`
- 权限点：`report:read`、`exchange_rate_revaluation:read`、`exchange_rate_revaluation:create`。

## 金额与时区

- 总账、科目余额表与三大报表**严格只聚合 `Voucher.state == "posted"` 的凭证行**，草稿与已冲销凭证不入账表计算；`statements/{kind}` 仅接受白名单 `income`/`balance`/`cashflow`，非法 `kind` 返回 422。
- 期末汇兑重估只针对外币货币性资产/负债（`platform_receivable`、`platform_reserve`、`bank_deposit`、`ap`），存货不参与；使用 `fx_rate_daily`（或显式已审批期末汇率）按 `round_half_up` 计算 `diff_cny = revalued_cny - base_cny`，生成 `fx_unrealized` 平衡凭证草稿，默认 `no_reversal`。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；权限与未登录校验完整。
2. 未过账草稿与已冲销凭证不计入 GL、试算平衡与三大报表；试算平衡总借方等于总贷方。
3. `FxRevaluation.draft` 缺期末汇率时显式报错拒绝，成功时生成平衡草稿并走审批。
4. 金额全部为万分位 `Money` 或 `Decimal`，无浮点；审计与幂等隔离全通过。
5. `check_merge_guard.py` 0 命中。

## 不做

- 不实现多法人合并抵消报表（v1.0 单法人）。
