# 通知订阅、规则与渠道（P2-02-notifyset）

- **状态：** 已实现（Stage 3C-2 / Task 33，commit `1199db76`，迁移 `0059_notify_settings` 新增 4 表、全库 118 表，实现订阅/规则/渠道 9 接口、密钥脱敏与 `NotifyChannel.test` 站内通知；隔离 SQLite 单块验收与 P2 包级关账通过；MySQL 8.4 按路径 B 待专用服务器补验）
- **功能包：** P2-02（见 [README](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** 08 v4 第 5 节接口表、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`；没有出处的一律标"设计缺口"，不自己编，也不从页面假数据推

## 方向与业务价值

订阅、规则、渠道配置。

## 范围：接口与实体动作

共 9 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /notify/subscriptions` | `Subscription.list` | `notification:read` | none | L1 | 823 | 15677 | — | 前端 service 已声明 |
| `PUT /notify/subscriptions` | `Subscription.update` | `notification:write` | critical | L0 | 824 | 15677 | Record（**设计缺口**：字段未展开） | 前端 service 已声明 |
| `GET /notify/rules` | `NotifyRule.list` | `notification:read` | none | L1 | 825 | 15767 | — | 前端 service 已声明 |
| `PATCH /notify/rules/{id}` | `NotifyRule.update` | `notification:write` | critical | L0 | 826 | 15809 | Record（**设计缺口**：字段未展开） | 前端 service 已声明 |
| `GET /notify/channel-plugins` | `ChannelPlugin.list` | `notification:read` | none | L1 | 827 | 15863 | — | 推断新增 |
| `GET /notify/channels` | `NotifyChannel.list` | `notification:read` | none | L1 | 828 | 15905 | — | 前端 service 已声明 |
| `POST /notify/channels` | `NotifyChannel.create` | `notification:create` | critical | L0 | 829 | 15905 | Record（**设计缺口**：字段未展开） | 推断新增 |
| `PATCH /notify/channels/{id}` | `NotifyChannel.update` | `notification:write` | critical | L0 | 830 | 15995 | Record（**设计缺口**：字段未展开） | 推断新增 |
| `POST /notify/channels/{id}/test` | `NotifyChannel.test` | `notification:write` | low | L3 | 831 | 16048 | ActionInput | 推断新增 |

涉及实体（目录位置）：`ChannelPlugin`（ontology-entities.yaml 第 5523 行）、`NotifyChannel`（ontology-entities.yaml 第 5539 行）、`NotifyRule`（ontology-entities.yaml 第 5491 行）、`Subscription`（ontology-entities.yaml 第 5459 行）

## 依赖

- 公共前提（决策 D3、D5 已定）：FIX-1～FIX-5 全部合入 main；DOC-P2 合入 main（本文件的设计缺口已补进 08 和 openapi-draft.yaml）。
- P2-02-notify 合入。

## 必须复用的共用函数

见 rules.md 第 3 节：`make_action_dispatcher`、`api_endpoint`、`PermissionService.store_scope`/`apply_store_scope`、P2-00 的 `warehouse_scope`/`apply_warehouse_scope`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`、平台 FileObject。库存只经 `inv/posting.py::post_stock_movement` 写；账只经 `ledger/write_service.py` 写草稿。不得修改共享组件（dispatcher、middleware、permissions、principal）。需要改的话另开 P1-FIX 类任务。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`ChannelPlugin.list`、`NotifyChannel.list`、`NotifyRule.list`、`Subscription.list`
- **low**（低风险，AI 可直接执行）：`NotifyChannel.test`
- **critical**（AI 禁用，只有真人）：`NotifyChannel.create`、`NotifyChannel.update`、`NotifyRule.update`、`Subscription.update`
- 权限点：`notification:create`、`notification:read`、`notification:write`。目录和 OpenAPI 的权限点、风险档逐条一致（已比对 111 条，0 不一致）。不新造权限点。

## 金额与时区

- 金额 `Money{amountMinor(万分位), currency}`，禁止浮点；单价、汇率用十进制字符串（08 第 312 行）。
- 时间：数据库和接口一律 UTC，前端按用户时区（默认 Asia/Shanghai）显示；会计期间按北京时间自然月（08 第 315 行，推断）。

## 与导入、店铺范围、审批、撤销的衔接

Subscription.update、NotifyRule.update、NotifyChannel.create/update 都是 critical，只有人能做。

- 导入：只有订单（P2-01-order）经过 P1-02 的投射进来；投射登记在 `ingest_project.py`，那里手写的 `_ACTION_DEFINITIONS` 和目录重复，改的时候顺手改成读目录。
- 店铺范围：有 storeId 的实体用 store_scope；有仓库键的实体用 P2-00 的 warehouse_scope；都有时按 DOC-P2 定稿后的设计合并。
- 审批：high 动作通过 `approval.decided` 推进（依赖 P1 FIX-4）。
- 撤销：medium 走 agent_undo；已记账的库存流水不能撤销，只能红字冲销。

## 设计缺口（由 DOC-P2 补进设计，补好之前不开工）

- 外部渠道插件（IM、邮件）属于 P5，P2 只做配置和 test 的桩。**设计缺口**：P2 里 test 发往哪里。

## 验收标准（逐条可测试）

1. 每个接口的 `api_endpoint(entity, action, permission, risk_tier, idempotency)` 和下表、OpenAPI 草案一致（加一条自动比对测试）。
2. 有权 200/201；无权 404；不存在 404；未登录 401；范围外写 403 `DATA_SCOPE_DENIED`；版本冲突 409（rules.md 第 2 节）。
3. 数据范围：列表只返回范围内数据，范围外单条 404，空范围返回空列表；未实现的范围维度按拒绝处理，不得当成"全部"。
4. 幂等：同人同键同体回放；同键不同体 409；他人同键各自独立执行，看不到首次结果，不返回 404（决策 D2 已定）；权限收回后回放 404。只用 dispatcher，不自写。
5. AI 按风险档：medium 有一条撤销成功测试；high 审批前数据不变、审批通过后生效；critical AI 拒绝。
6. 金额全部为 Money 万分位整数，没有浮点；时间存 UTC。
7. 审计含 actor_type、on_behalf_of、request_id；请求结束后用全新 Session 能查到结果。
8. `check_merge_guard.py --base <切出点>` 0 命中，或者命中已在验收报告中逐条豁免（FIX-1 修好之后才有效）。
9. 独立验收报告 `<块>-accept.txt` 结论为"通过"。

## 验收命令

```bash
uv run ruff check . && uv run mypy src
uv run python scripts/check_api_contract.py
uv run python scripts/check_grants.py
uv run python scripts/check_doc_links.py
uv run pytest -q tests/api/test_<块>*.py      # 隔离 HOME，不碰 ~/.crosserp/data.db
uv run pytest -q tests/test_migrations.py     # SQLite 往返
uv run pytest -q -m db                        # MySQL 3418，未起时报告写"未验证"
uv run python scripts/check_merge_guard.py --base <切出点>
```

## 不做

- 外部 IM 插件（P5）。
- 08 第 8.1 节之外的接口；不从页面假数据推接口或字段。

## 待定 / 设计定稿事项

- 无待拍板项。"设计缺口"一节的各条由 DOC-P2 补进 08 和 OpenAPI（决策 D5 已定）；DOC-P2 合入后，开工前按补好的设计更新本文件的接口表和验收标准。
- MySQL 3418 什么时候启动（决策 D4）仍待定；没启动时，验收报告里 `-m db` 一项写"未验证"。
