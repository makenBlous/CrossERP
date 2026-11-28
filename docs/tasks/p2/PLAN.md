# Stage 3（P2-BACKEND）全域实施路线规划（PLAN）

- **状态：** Stage 3A（`P2-00`）、Stage 3B（`P2-01` 13 块 52 接口，`0044`–`0052`）、Stage 3C-1（`P2-02` 采购与供应商 8 块 32 接口，`0053`–`0057`）与 Stage 3C-2（`P2-02` 补货/通知/工作台 6 块 31 接口，`0058`–`0060` + P2 全包 115 接口关账）已全部完成隔离 SQLite 验收（共 18 个 P2 迁移 `0043`–`0060`，单链头 `0060_dash_reports`，全库 120 张业务表 / 270 个 `/api/v1` 接口；MySQL 8.4 按路径 B 挂账待专用服务器补验）。
- **依据：** [MASTER_PLAN.md](../MASTER_PLAN.md)、[08 后端模块与 API 设计 v4](../../design/08-后端模块与API设计.md)（第 5、8.1、15 章）、[OpenAPI 草案](../../design/08/openapi-draft.yaml)、[实体目录](../../design/08/ontology-entities.yaml)、[07 成本记账与补货计划补齐](../../design/07-成本记账与补货计划补齐.md)。
- **工程规则：** [rules.md](../rules.md)、[acceptance.md](../acceptance.md)、[任务总览](../README.md)。

## 1. 阶段总账与边界

P2 全域按 **115 个 `/api/v1` 接口**（对应 08 第 15.15 节追认口径：`5.6` 订单售后 12 + `5.7` 库存补货 32 + `5.8` 采购供应商 32 + `5.9` 物流头程 17 + `5.17` 站内通知 12 + `5.4` 工作台报表 10 = 115）与 **1 个仓库数据范围底座（`P2-00`）** 划分，按 4 个微批次串行合入 `main` 保持单链 Alembic 迁移：

| 微批次 | 包含模块 | 接口数 | 迁移号预留 | 关键共用依赖 |
|---|---|---|---|---|
| **Stage 3A**（前置底座） | [P2-00-whscope](P2-00-whscope.md) | 0 | `0043_iam_warehouse_scope` | `PermissionService.warehouse_scope`、`apply_warehouse_scope`、`warehouse_contains`、`assert_no_unimplemented_scope` |
| **Stage 3B-1**（库存底座 5 块） | [P2-01-warehouse](P2-01-warehouse.md) → [P2-01-stockledger](P2-01-stockledger.md) → [P2-01-invdoc](P2-01-invdoc.md) → [P2-01-count](P2-01-count.md) → [P2-01-alert](P2-01-alert.md) | 23 | `0044`–`0048` | `post_stock_movement`（唯一记账出口）、系统唯一在途仓 `kind=transit`、`WarehouseScope` |
| **Stage 3B-2**（订单与头程物流 8 块） | [P2-01-order](P2-01-order.md) → [P2-01-orderexc](P2-01-orderexc.md) → [P2-01-ship](P2-01-ship.md) → [P2-01-return](P2-01-return.md) → [P2-01-carrier](P2-01-carrier.md) → [P2-01-shipment](P2-01-shipment.md) → [P2-01-tracking](P2-01-tracking.md) → [P2-01-freight](P2-01-freight.md) | 29（`5.6` 订单售后 12 + `5.9` 物流头程 17） | `0049`–`0052` | `store_scope` ∩ `warehouse_scope` 双维/双仓交集、`post_stock_movement`、`ingest_project.py` 读取目录 |
| **Stage 3C**（补货、采购、通知与工作台 14 块） | [P2-02-demand](P2-02-demand.md) → [P2-02-plan](P2-02-plan.md) → [P2-02-supplier](P2-02-supplier.md) → [P2-02-contract](P2-02-contract.md) → [P2-02-rfq](P2-02-rfq.md) → [P2-02-po](P2-02-po.md) → [P2-02-receipt](P2-02-receipt.md) → [P2-02-preturn](P2-02-preturn.md) → [P2-02-statement](P2-02-statement.md) → [P2-02-score](P2-02-score.md) → [P2-02-notifyset](P2-02-notifyset.md) → [P2-02-notify](P2-02-notify.md) → [P2-02-dash](P2-02-dash.md) → [P2-02-reports](P2-02-reports.md) | 63（`P2-02` 补货采购通知工作台全部 14 块） | `0053`–`0060`（3C-1 `0053`–`0057`；3C-2 `0058`–`0060`） | `WarehouseScope`、`post_stock_movement`、`P2DecimalString`、`Money`（`SCALE=10000`）、`sku.cost:read` / `supplier:write` 字段策略 |

> 注：按模块功能包口径，`P2-01`（[P2-01-order-inventory-logistics](P2-01-order-inventory-logistics.md)）含库存与订单物流 13 块共 52 接口、`P2-02`（[P2-02-replenishment-procurement-notify](P2-02-replenishment-procurement-notify.md)）含补货采购通知工作台 14 块共 63 接口，合计 115 接口；按实施微批次口径，Stage 3B-1 交付库存核心 5 块 23 接口（含 08 第 15.5 节追认盘点 6 接口），Stage 3B-2 与 Stage 3C 补齐其余全部 92 接口，总账严格等于 115 接口。

## 2. 分阶段实施详情与跨块依赖

### 2.1 Stage 3A：前置底座 `P2-00 WarehouseScope`（迁移 `0043`）

- **目标**：打通仓库数据范围解析与数据库持久化底座，消除各业务块自写仓库范围过滤的风险。
- **核心交付**：
  - `src/crosserp/db/schema.py` 与 `0043_iam_warehouse_scope.py`（接 `0028_role_template_scopes`）：`user_warehouse_grant`、`agent_warehouse_scope`（因 `warehouse` 表在 `0044` 创建，`0043` 暂不设数据库级 `warehouse_id` 外键）。
  - `src/crosserp/iam/scope.py`：`WAREHOUSE_SCOPE_TYPES`、`AllWarehouses` / `ALL_WAREHOUSES` / `WarehouseScope`、`warehouse_contains`、`apply_warehouse_scope`、`choose_warehouse_entity_rules`、`assert_no_unimplemented_scope`、`resolve_warehouse_scope`。
  - `src/crosserp/platform/permissions.py` & `src/crosserp/iam/service.py`：`PermissionService.warehouse_scope` 与 `DefaultPermissionService.warehouse_scope`，支持 `UserWarehouseGrant` + `AgentWarehouseScope` 交集收窄、无规则空集不退化为 `ALL_WAREHOUSES`、未实现维度（`purchaseOrder` 等）统一抛出 `403 DATA_SCOPE_DENIED`（`details.rule = "SCOPE_DIMENSION_UNIMPLEMENTED"`）。
  - 授权脚本 `grant_mysql.sql` / `grant_pg.sql` 覆盖新表；`tests/guard/test_iam_matrix.py` 扩展至 21 角色仓库维度。

### 2.2 Stage 3B-1：库存底座 5 块（迁移 `0044`–`0048`）

1. **`P2-01-warehouse`（`0044`，4 接口）**：`Warehouse` 主数据、系统唯一在途仓（`kind=transit`）迁移播种及 `KIND_TRANSIT_FORBIDDEN` 约束；补齐 `IAMService.warehouse_scope` 中 `Warehouse` 全集引用；全接口受 `warehouse_scope` 保护。
2. **`P2-01-stockledger`（`0045`，5 接口）**：`Batch`、`StockBalance`、`StockMovement`（只追加禁止更新删除）；唯一记账入口 `crosserp/inv/posting.py::post_stock_movement`（07 A-5.1 移动加权计算、`NEGATIVE_STOCK_DENIED` 拒绝负库存）；`/inventory/on-hand` 与 `/inventory/balances` 路径隔离视图及 `sku.cost:read` 字段脱敏。
3. **`P2-01-invdoc`（`0046`，6 接口）**：`InventoryDoc`（入库/出库/两段式虚拟在途仓调拨）与全额红字冲销（`PARTIAL_REVERSE_FORBIDDEN`）；出库与调拨校验发出仓与目的仓均落入 `warehouse_scope`。
4. **`P2-01-count`（`0047`，6 接口）**：`StockCount` 盘点闭环（`draft → counting → submitted → approved → posted`），`post` 为 `critical` 仅真人并经 `post_stock_movement` 记账。
5. **`P2-01-alert`（`0048`，2 接口）**：`InventoryAlert`（`below_safety`、`overstock`、`near_expiry`）按 `warehouse_scope` 过滤，`ack` 使用 `stock_ledger:read` + `low` 审计留痕。

### 2.3 Stage 3B-2：订单与头程物流 8 块（迁移 `0049`–`0056`）

- **跨块硬依赖**：
  - 订单履约发货（`P2-01-ship`）、销售退货再入库（`P2-01-return`）与头程发运/到货（`P2-01-shipment`）**必须**调用 `post_stock_movement` 记账，且在写入与读取时校验 `store_scope` 与 `warehouse_scope` 双维交集（同时存在 `storeId` 与仓库键时两维均须满足；调拨与头程发出仓/目的仓均须在范围内）。
  - `P2-01-order` 迁出历史 `order_line` 至 `sales_order` / `sales_order_line`，并改写 `ingest_project.py` 读取本体目录替代手写 `_ACTION_DEFINITIONS`。
- **实施顺序**：
  - `P2-01-order`（`0049`）→ `P2-01-orderexc`（`0050`）→ `P2-01-ship`（`0051`，整批事务发货 + FBA 仓强扣 `WAREHOUSE_REQUIRED`）→ `P2-01-return`（`0052`，`restock` 回溯原出库流水成本）→ `P2-01-carrier`（`0053`，承运商与分段运价卡）→ `P2-01-shipment`（`0054`，两段式在途仓流转与费用记录）→ `P2-01-tracking`（`0055`）→ `P2-01-freight`（`0056`）。

### 2.4 Stage 3C：补货、采购、通知与工作台 14 块（实际迁移 `0053`–`0060`）

- **Stage 3C-1（采购供应链 8 块，迁移 `0053`–`0057`）**：
  - `P2-02-supplier`（`0053`，`bankAccount`/`taxId` 走 `supplier:write` 字段策略）→ `P2-02-contract`（`0054`）→ `P2-02-po`（`0055`，外币强传正数 `rate`）→ `P2-02-rfq`（`0056`，含 `notification` 表，`Rfq.send` 记 `not_sent` + 站内通知）→ `P2-02-receipt`（`0057` 建齐收退评对账 6 表，部分收货/超收 `OVER_RECEIPT`、依赖 `post_stock_movement` 与 `warehouse_scope`）→ `P2-02-preturn`（复用 `0057`，依赖 `post_stock_movement` 与 `warehouse_scope`）→ `P2-02-score`（复用 `0057`，90 日动态加权评分）→ `P2-02-statement`（复用 `0057`，北京月余额对账单）。
- **Stage 3C-2（补货、通知与工作台 6 块，迁移 `0058`–`0060` + P2 包级关账）**：
  - `P2-02-demand`（`0058` 补货 3 表，`edc2897b`）→ `P2-02-plan`（复用 `0058`，`20b4eb0c`，规范化 JSON `inputHash` + 异步试算 `Job` + 安全库存联动预警）→ `P2-02-notify`（复用 `0056`，`e7bdc0bf`，打通 `P1-02-issue` 转交真实站内通知）→ `P2-02-notifyset`（`0059` 4 表，`1199db76`，密钥脱敏与 `NotifyChannel.test`）→ `P2-02-dash`（`f175781f`，先过滤后计数）→ `P2-02-reports`（`0060` 2 表，`b408070c`，闭集 `sourceEntity` 与脱敏/范围过滤）→ `P2-CLOSE`（全 115 接口 `21角色×AI` 矩阵、三路径一致性与跨模块集成闭环）。

## 3. 迁移号预留与门禁规范

1. **单链迁移号段**：
   - `0043`：`P2-00`（`0043_iam_warehouse_scope.py`，接 `0028_role_template_scopes`）
   - `0044`–`0048`：Stage 3B-1（库存底座 5 块）
   - `0049`–`0052`：Stage 3B-2（订单与头程物流 8 块）
   - `0053`–`0057`：Stage 3C-1（采购与供应商 8 块 32 接口）
   - `0058`–`0060`：Stage 3C-2（补货、通知与工作台报表 6 块 31 接口；全 P2 实际落地 `0043`–`0060` 共 18 个迁移，全库 120 张业务表，单链头 `0060_dash_reports`）
2. **每微批次合入红线**：
   - 新增表必同步更新 `scripts/sql/grant_mysql.sql` 与 `scripts/sql/grant_pg.sql`（通过 `scripts/check_grants_cover_all_tables.py` 与 `tests/guard/test_grants_cover_tables.py`），并同步更新 `tests/integration/test_migrations.py` 的表数量断言。
   - 迁移只能使用 SQLAlchemy 通用类型（`Uuid`、`String`、`Money4`、`FxRate`、`UtcDateTime` 等），禁止方言专属 DDL。
   - 每个微批次提交前必须全绿通过：`ruff format --check`、`ruff check`、`mypy src`、`check_api_contract.py`、`check_grants_cover_all_tables.py`、`check_doc_links.py`、`export_openapi_ts.py --check`、`check_merge_guard.py --base <切出点>` 与隔离 SQLite 测试套件（含 SQLite 迁移往返）；专用服务器 MySQL 8.4 按路径 B 探测，未就绪时在验收报告与 `PROJECT_MEMORY.md` 挂账。
