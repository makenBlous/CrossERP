# 数字孪生快照、推演副本与转草稿（P3-02-twin-scenarios）

- **状态：** 已完成 Stage 5B 实现与隔离 SQLite 独立验收（合流提交 `96da2ec`；MySQL 8.4 按 D4 路径 B 待专用服务器补验）
- **功能包：** P3-02（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.25/§9.5、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`、[SUBAGENT_SPEC.md](../SUBAGENT_SPEC.md) §3

## 方向与业务价值

支持手工打孪生快照、从快照或当前状态派生隔离推演副本、在副本上试算补货/调价/改费率、对比基线差异（库存天数、现金、毛利）、将选定动作转为真实草稿重走权限与审批链，以及归档推演副本。

## 范围：接口与实体动作

共 7 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `POST /twin/snapshots` | `TwinSnapshot.create` | `report:create` | low | L3 | 1052 | 24141 | Record | 推断 |
| `POST /twin/scenarios` | `TwinScenario.create` | `report:create` | low | L3 | 1053 | 24231 | Record | 推断 |
| `GET /twin/scenarios/{id}` | `TwinScenario.get` | `report:read` | none | L1 | 1054 | 24281 | — | 推断 |
| `POST /twin/scenarios/{id}/simulate` | `TwinScenario.simulate` | `report:create` | low | L3 | 1055 | 24324 | Record | 推断 |
| `GET /twin/scenarios/{id}/diff` | `TwinScenario.read_diff` | `report:read` | none | L1 | 1056 | 24380 | — | 推断 |
| `POST /twin/scenarios/{id}/promote` | `TwinScenario.promote` | `report:submit` | high | L2 | 1057 | 24423 | Record | 推断 |
| `POST /twin/scenarios/{id}/archive` | `TwinScenario.archive` | `report:write` | low | L3 | 1059 | 24941 | ActionInput | 推断 |

涉及实体（目录位置）：`TwinSnapshot`、`TwinScenario`

## 依赖

- Stage 5A 合入、`0062` 迁移与 `P3-02-twin-state-drifts`；P3-01 草稿接口与 P2-01/P2-02 实体边界。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`、`crosserp.ledger.write_service`。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`TwinScenario.get`、`TwinScenario.read_diff`
- **low**（低风险，AI 可直接执行）：`TwinSnapshot.create`、`TwinScenario.create`、`TwinScenario.simulate`、`TwinScenario.archive`
- **high**（高风险，AI 最多起草/待审）：`TwinScenario.promote`
- 权限点：`report:read`、`report:create`、`report:write`、`report:submit`。

## 金额与时区

- 推演副本只写 `twin_scenario` 隔离空间，**推演期间对正式业务表（`voucher`、`stock_movement`、`stock_balance`、`sales_order` 等）零写入**；
- `promote` 依据已拍板决策对所有具推演权限角色开放，逐条动作重新校验发起人当前目标权限点、数据范围、AI 风险档与审批链，严禁跳过校验；已归档场景禁止再次 `simulate` 或 `promote`（返回 `409 SCENARIO_READ_ONLY`）。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；`simulate` 前后对正式业务表行数与哈希比对证实零写入。
2. `promote` 逐条校验目标动作权限与数据范围，越权项拒绝且生成草稿走原审批链。
3. 已归档场景尝试写入返回 409 `SCENARIO_READ_ONLY`；对比 `diff` 金额为万分位 `Money`。
4. `check_merge_guard.py` 0 命中。

## 不做

- 不允许推演副本直接改写正式账、库存余额或自动绕过审批生效。
