# 数字孪生状态视图、同步保真与偏差纠偏（P3-02-twin-state-drifts）

- **状态：** 已完成 Stage 5B 实现与隔离 SQLite 独立验收（合流提交 `4a5581b` / `924afbe`；MySQL 8.4 按 D4 路径 B 待专用服务器补验）
- **功能包：** P3-02（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.25/§9.5、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`

## 方向与业务价值

提供企业数字孪生总览、单个实体时点回看（`asOf`）、各数据源同步保真与延迟状态、历史快照列表，以及系统状态与外部事实偏差（库存/资金/物流）的纠偏、确认接受与转交升级。

## 范围：接口与实体动作

共 8 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /twin/overview` | `TwinState.list` | `report:read` | none | L1 | 1046 | 23922 | — | 推断 |
| `GET /twin/state/{type}/{id}` | `TwinState.get` | `authenticated` | none | L1 | 1047 | 23959 | — | 推断 |
| `GET /twin/sync-status` | `TwinState.list` | `report:read` | none | L1 | 1048 | 24007 | — | 推断 |
| `GET /twin/drifts` | `TwinDrift.list` | `report:read` | none | L1 | 1049 | 24044 | — | 推断 |
| `POST /twin/drifts/{id}/resolve` | `TwinDrift.resolve` | `stock_reconciliation:create` | medium | L3 | 1050 | 24086 | Record | 推断 |
| `POST /twin/drifts/{id}/accept` | `TwinDrift.accept` | `stock_reconciliation:approve` | medium | L3 | 1058 | 24886 | Record | 推断 |
| `POST /twin/drifts/{id}/escalate` | `TwinDrift.escalate` | `stock_reconciliation:create` | medium | L3 | 1060 | 25603 | Record | 推断 |
| `GET /twin/snapshots` | `TwinSnapshot.list` | `report:read` | none | L1 | 1051 | 24141 | — | 推断 |

涉及实体（目录位置）：`TwinState`（`ontology-entities.yaml` 第 7855 行）、`TwinDrift`、`TwinSnapshot`

## 依赖

- Stage 5A 合入、`0062` 迁移（`twin_snapshot`、`twin_drift`、`twin_scenario` 等表）、P2-01/P2-02 通知与库存流水、P3-01 草稿底座。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService`（含按实体类型权限与 `store_scope`/`warehouse_scope` 校验）、`AuditRecorder`、`PermissionService.serialize`；钱账类纠偏仅生成盘点/凭证草稿经 `ledger/write_service.py` 走审批。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`TwinState.list`、`TwinState.get`（内部回查目标实体读权限）、`TwinDrift.list`、`TwinSnapshot.list`
- **medium**（中风险，AI 可直接执行并写 `agent_undo` 24h 可撤销；钱账偏差须人工确认且不得直接改正式账）：`TwinDrift.resolve`、`TwinDrift.accept`、`TwinDrift.escalate`
- 权限点：`report:read`、`authenticated`、`stock_reconciliation:create`、`stock_reconciliation:approve`。

## 金额与时区

- 同步频率默认值为演示配置（库存每日、物流每 6 小时、银行每日），时点回看 `asOf` 与快照时间均存 UTC；金额差异为万分位 `Money`。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；`GET /twin/state/{type}/{id}` 严格回查对应实体权限与数据范围，越权返回 404。
2. 钱账偏差 `resolve` 不直接修改正式账务或库存余额，仅生成草稿走审批；`accept` 对钱账偏差拒绝 AI 直接确认；`escalate` 写站内通知并记录 `agent_undo`。
3. 24h 中风险撤销、幂等与审计全部通过；`check_merge_guard.py` 0 命中。

## 不做

- 不在纠偏动作中直接覆盖已过账凭证或绕过审批写正式账。
