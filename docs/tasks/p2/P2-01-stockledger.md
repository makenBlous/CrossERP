# 库存余额与移动加权台账（含唯一记账入口）（P2-01-stockledger）

- **状态：** 已完成实施与隔离 SQLite 验收（Stage 3B-1 / Task 10，`0045_inv_stockledger`；MySQL 8.4 按路径 B 挂账待专用服务器补验）
- **功能包：** P2-01（见 [README](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** 08 v4 第 5 节接口表、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`；没有出处的一律标"设计缺口"，不自己编，也不从页面假数据推

## 方向与业务价值

P2 的核心。所有入库、出库、调拨、盘点、收货、头程到货都只能经过一个记账函数写 StockMovement 和余额，按 07 A-5.1 移动加权计价。这一块只提供读接口和这个记账函数，不提供写接口。

## 范围：接口与实体动作

共 5 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /inventory/on-hand` | `InventoryPosition.list` | `stock_ledger:read` | none | L1 | 563 | 5912 | — | 前端 service 已声明 |
| `GET /inventory/balances` | `InventoryPosition.list` | `stock_ledger:read` | none | L1 | 564 | 5954 | — | 前端 service 已声明 |
| `GET /inventory/movements` | `StockMovement.list` | `stock_ledger:read` | none | L1 | 565 | 5998 | — | 前端 service 已声明 |
| `GET /inventory/stock-ledger` | `StockMovement.list` | `stock_ledger:read` | none | L1 | 566 | 6040 | — | 推断新增 |
| `GET /inventory/batches` | `Batch.list` | `batch:read` | none | L1 | 574 | 6450 | — | 推断新增 |

新增 `crosserp/inv/posting.py::post_stock_movement(session, *, warehouse_id, internal_sku, batch_id, qty_delta, value_delta|None, source_doc, posted_at)`，它是唯一的库存写出口（写进 rules.md 第 3 节共用函数表）。迁移：stock_balance（仓库 × SKU × 批次唯一）、stock_movement（只追加）、batch。

涉及实体（目录位置）：`Batch`（ontology-entities.yaml 第 2144 行）、`InventoryPosition`（ontology-entities.yaml 第 1965 行）、`StockMovement`（ontology-entities.yaml 第 2002 行）

## 依赖

- 公共前提（决策 D3、D5 已定）：FIX-1～FIX-5 全部合入 main；DOC-P2 合入 main（本文件的设计缺口已补进 08 和 openapi-draft.yaml）。
- P2-01-warehouse 合入；P1 FIX-5（审计 diff 契约）合入。

## 必须复用的共用函数

见 rules.md 第 3 节：`make_action_dispatcher`、`api_endpoint`、`PermissionService.store_scope`/`apply_store_scope`、P2-00 的 `warehouse_scope`/`apply_warehouse_scope`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`、平台 FileObject。库存只经 `inv/posting.py::post_stock_movement` 写；账只经 `ledger/write_service.py` 写草稿。不得修改共享组件（dispatcher、middleware、permissions、principal）。需要改的话另开 P1-FIX 类任务。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`Batch.list`、`InventoryPosition.list`、`StockMovement.list`
- 权限点：`batch:read`、`stock_ledger:read`。目录和 OpenAPI 的权限点、风险档逐条一致（已比对 111 条，0 不一致）。不新造权限点。

## 金额与时区

- 入库：new_qty = old_qty + q，new_amount = old_amount + a（07 A-5.1，第 232 行起）。
- 出库：issue_amount = round_half_up(old_amount * q_out / old_qty)，正数时 round_half_up(n/d) = (n + d//2)//d（07 第 246、251 行）；金额都是万分位整数，不用浮点。
- 台账每行写 qty_delta、amount_delta、balance_qty、balance_amount。OpenAPI 的 StockLedgerEntry 用 qtyDelta/valueDelta/balanceQty/balanceValue/movingAverageUnitCost，单价用十进制字符串（08 第 312 行）。
- 负库存默认拒绝（07 A-5.5，第 370 行）。拒绝时返回业务错误，不写任何流水。
- 成本字段（valueDelta、balanceValue、movingAverageUnitCost）按 `sku.cost:read` 走 `PermissionService.serialize`，没有这个权限点的角色看到的响应里不带这些字段。
- `postedAt` 存 UTC，接口返回 UTC ISO-8601（08 第 315 行）。
- 金额 `Money{amountMinor(万分位), currency}`，禁止浮点；单价、汇率用十进制字符串（08 第 312 行）。
- 时间：数据库和接口一律 UTC，前端按用户时区（默认 Asia/Shanghai）显示；会计期间按北京时间自然月（08 第 315 行，推断）。

## 与导入、店铺范围、审批、撤销的衔接

InventoryDoc、StockCount、PurchaseReceipt、Shipment.arrive、SalesOrder.ship 都只调用 `post_stock_movement`。按仓库过滤用 P2-00 的函数。

- 导入：只有订单（P2-01-order）经过 P1-02 的投射进来；投射登记在 `ingest_project.py`，那里手写的 `_ACTION_DEFINITIONS` 和目录重复，改的时候顺手改成读目录。
- 店铺范围：有 storeId 的实体用 store_scope；有仓库键的实体用 P2-00 的 warehouse_scope；都有时按 DOC-P2 定稿后的设计合并。
- 审批：high 动作通过 `approval.decided` 推进（依赖 P1 FIX-4）。
- 撤销：medium 走 agent_undo；已记账的库存流水不能撤销，只能红字冲销。

## 设计缺口（由 DOC-P2 补进设计，补好之前不开工）

- 07 A-5.5 允许"平台已发货、入库还没到"的负库存例外，要有临时成本、补单修正和例外放行，但 08 第 5.7 节没有对应接口（07 里叫 I18）。**设计缺口**：P2 只做默认拒绝，例外流程等补进 08 再开。
- 目录里 StockMovement 用 `unitCost`，OpenAPI 和 07 用金额（valueDelta/amount）。两处不一致，**设计缺口**；建议以 07/OpenAPI 的金额为准，修改目录。
- `/inventory/on-hand` 和 `/inventory/balances` 都映射到 InventoryPosition.list，两者的区别（是否含在途、是否按批次汇总）草案没写。**设计缺口**。
- 期末结转、成本调整单、到岸成本重估属于 gl（P3），这里只发出 `inventory.valuation.posted` 事件（08 第 3.2 节，推断）。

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
10. 用 07 的例子做表驱动测试：结存 10 件 7,850,001，出 4 件，出库金额 = 3,140,000（07 第 256 行）。
11. 负库存出库被拒绝，余额和流水行数都不变。
12. 并发：两个出库同时扣同一个余额，最终不会变成负数（SQLite 和 MySQL 都要测，MySQL 用行锁，READ COMMITTED 见 08 第 1632 行）。
13. 台账只追加：没有任何更新或删除 stock_movement 的代码路径（用 grep 测试守住）。
14. 没有 sku.cost:read 的角色读台账时，响应里没有成本字段。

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

- 负库存例外、成本调整单、期末结转、到岸成本分摊、批次效期预警规则。
- 08 第 8.1 节之外的接口；不从页面假数据推接口或字段。

## 待定 / 设计定稿事项

- 无待拍板项。"设计缺口"一节的各条由 DOC-P2 补进 08 和 OpenAPI（决策 D5 已定）；DOC-P2 合入后，开工前按补好的设计更新本文件的接口表和验收标准。
- MySQL 3418 什么时候启动（决策 D4）仍待定；没启动时，验收报告里 `-m db` 一项写"未验证"。
