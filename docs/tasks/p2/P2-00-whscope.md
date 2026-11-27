# 仓库数据范围（IAM 扩展）（P2-00-whscope）

- **状态：** 已合入 `main`（`ecb8e116`；Stage 3A 隔离 SQLite 与 21 角色矩阵验收通过；MySQL 8.4 按路径 B 挂账待专用服务器补验）
- **功能包：** P2-00（见 [README](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** 08 v4 第 5 节接口表、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`；没有出处的一律标"设计缺口"，不自己编，也不从页面假数据推

## 方向与业务价值

P2 的库存、出库、收货、头程都按仓库划范围。iam/scope.py 现在把 warehouse、purchaseOrder 列在 UNIMPLEMENTED_SCOPE_TYPES 里，按拒绝处理。purchaser 和 warehouse_logistics 两个角色模板的 `_dataScopes` 已经写了 warehouse，但不生效。这一块先把 warehouse 范围做成和 store_scope 同级的共用函数，后面各块只调用不自写。

## 范围：接口与实体动作

不新增 HTTP 接口。在 `crosserp.iam.scope` 增加 `WarehouseScope`（`AllWarehouses` 或 `frozenset[UUID]`），`PermissionService.warehouse_scope(principal, entity)` + `apply_warehouse_scope(stmt, column, scope)` + `warehouse_contains(scope, id)`。迁移：角色模板和用户的仓库范围存储（参照 0028_role_template_scopes 的写法）。

## 依赖

- 公共前提（决策 D3、D5 已定）：FIX-1～FIX-5 全部合入 main；DOC-P2 合入 main（本文件的设计缺口已补进 08 和 openapi-draft.yaml）。
- P1 的 FIX-3 已合入（加载器风险档正确）；P0 iam 已合入。

## 必须复用的共用函数

见 rules.md 第 3 节：`make_action_dispatcher`、`api_endpoint`、`PermissionService.store_scope`/`apply_store_scope`、P2-00 的 `warehouse_scope`/`apply_warehouse_scope`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`、平台 FileObject。库存只经 `inv/posting.py::post_stock_movement` 写；账只经 `ledger/write_service.py` 写草稿。不得修改共享组件（dispatcher、middleware、permissions、principal）。需要改的话另开 P1-FIX 类任务。

## 权限点与风险档

- 不新增权限点；只扩展范围类型。

## 金额与时区

- 金额 `Money{amountMinor(万分位), currency}`，禁止浮点；单价、汇率用十进制字符串（08 第 312 行）。
- 时间：数据库和接口一律 UTC，前端按用户时区（默认 Asia/Shanghai）显示；会计期间按北京时间自然月（08 第 315 行，推断）。

## 与导入、店铺范围、审批、撤销的衔接

store_scope 不动，只新增并列函数。之后 P2-01/P2-02 所有按仓库键控的实体（Warehouse、InventoryPosition、StockMovement、InventoryDoc、StockCount、Batch、InventoryAlert、PurchaseReceipt、Shipment）都只用这里的函数。

- 导入：只有订单（P2-01-order）经过 P1-02 的投射进来；投射登记在 `ingest_project.py`，那里手写的 `_ACTION_DEFINITIONS` 和目录重复，改的时候顺手改成读目录。
- 店铺范围：有 storeId 的实体用 store_scope；有仓库键的实体用 P2-00 的 warehouse_scope；都有时按 DOC-P2 定稿后的设计合并。
- 审批：high 动作通过 `approval.decided` 推进（依赖 P1 FIX-4）。
- 撤销：medium 走 agent_undo；已记账的库存流水不能撤销，只能红字冲销。

## 设计缺口（由 DOC-P2 补进设计，补好之前不开工）

- 08 第 75、454 行把 warehouse 列为范围类型，但没写明仓库范围和店铺范围同时存在时怎么合并。建议取交集：一个实体两个维度都有时都要满足。由 DOC-P2 写进 08 定稿。
- purchaseOrder 范围（purchaser 模板里有）在 08 和 OpenAPI 里都没有定义语义（是"自己创建的"还是"指定采购单"？）。**设计缺口**，继续 fail-closed，不得当成"全部"。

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
10. warehouse 范围：AllWarehouses、空集合、指定集合三种都有测试；空集合列表为空，单条 404，写 403。（已完成：`tests/unit/test_warehouse_scope_resolve.py`、`tests/api/test_p2_00_warehouse_scope.py`）
11. 未实现的范围类型（purchaseOrder、department、self、skuCategory 等）继续拒绝，有一条测试断言不会退化成 AllWarehouses。（已完成：`assert_no_unimplemented_scope` 抛出 403 `DATA_SCOPE_DENIED` / `SCOPE_DIMENSION_UNIMPLEMENTED`）
12. `tests/guard/test_iam_matrix.py` 扩到 warehouse 维度，21 个角色模板逐个断言。（已完成：`test_all_21_roles_warehouse_scope_expectations`）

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

- 部门、个人、品类等其他范围类型；purchaseOrder 范围语义。
- 08 第 8.1 节之外的接口；不从页面假数据推接口或字段。

## 待定 / 设计定稿事项

- 无待拍板项。"设计缺口"一节的各条由 DOC-P2 补进 08 和 OpenAPI（决策 D5 已定）；DOC-P2 合入后，开工前按补好的设计更新本文件的接口表和验收标准。
- MySQL 3418 什么时候启动（决策 D4）仍待定；没启动时，验收报告里 `-m db` 一项写"未验证"。
