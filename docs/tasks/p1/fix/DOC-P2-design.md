# P2 设计缺口补齐（DOC-P2）

- 状态：待开工。D5 已定：12 条设计缺口全部补进设计文档，补完才开 P2。
- 只改 `docs/design/` 下的文件：`08-后端模块与API设计.md`、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`；有必要时改 `07-成本记账与补货计划补齐.md`，并在 08 里说明。源码里的目录副本 `src/crosserp/ontology/catalog/ontology-entities.yaml` 不在本块改，由后续 P2 实现块同步。
- 可以和 FIX-1、FIX-2、FIX-4、FIX-5 并行，因为这些块不改 docs/design。**不得和 FIX-3 同时改 `08/ontology-entities.yaml`**：要么等 FIX-3 合回后再开 DOC-P2，要么 DOC-P2 只改 08 正文和 openapi，等 FIX-3 合回后再改目录 yaml。

## 目标

把 README 列的 12 条缺口和各 p2 文件"设计缺口"一节的全部条目，补成接口、schema、状态机或规则。不能只写"待定"，也不能从页面假数据推字段。每条都要给出处，或者写明是谁、什么时候定的；会计相关的默认值标"演示默认值，真实使用前需核实"。

## 必须补齐

1. 40 个 Record 请求体和 11 个 Record 响应：给出字段、必填项、类型、Money/UTC 格式、`expectedVersion`、校验规则和错误码。
2. 仓库范围和店铺范围同时存在时怎么合并；purchaseOrder 范围的语义。没定稿之前继续拒绝，不得当成"全部"。
3. 负库存：默认拒绝。例外放行要不要做；如果做，给出接口、风险档、审批、事件，和 07 A-5.5 对齐。
4. StockMovement 的金额字段：目录、OpenAPI、07 统一成金额口径。
5. 盘点：创建、录入实盘数量、列表、详情接口，以及 submit/post 的状态流转。
6. Shipment：发出仓、目的仓、运单行、在途库存、事件和费用口径。
7. order_line 和 sales_order 的关系、迁移方式，以及和投射登记怎么衔接。
8. 批量出库是部分成功还是整批回滚；FBA 订单怎么扣库存。
9. 调拨：怎么创建，在途仓是什么，和 post/reverse 的关系。
10. 预警阈值、供应商评分公式、报表定义、工作台指标口径，以及这些指标的范围和字段权限。
11. Rfq.send、NotifyChannel.test 在 P5 之前的行为：不外发、只记状态，或明确不实现。
12. on-hand 和 balances 的区别。

还要补：InventoryAlert.ack 用读权限是否有意为之；Supplier 敏感字段的字段权限要不要单设权限点（只用已有权限点体系，不随便新造）；采购单金额用的日汇率依赖 P3 时，P2 怎么办。

## 验收标准

1. README 的 12 条和各 p2 文件"设计缺口"一节的每一条，都能在 08、OpenAPI 或目录 yaml 里找到对应位置（文件:行号）。
2. 新写的 OpenAPI 字段不再是 Record，权限点、风险档、`x-crosserp` 实体动作和目录一致。
3. P2 接口数仍为 111，除非 maken 批准改范围并在 08 §8.1 里注明。
4. 不改代码、测试和任务完成状态。
5. `check_doc_links`、`check_api_contract` 退出 0；跑 merge guard；独立只读验收 agent 写 `DOC-P2-accept.txt`。

## 不做

不实现 P2；不从页面假数据推字段；不新增第三套权限名；不把未实现的范围当成"全部"。

## 硬约束

不推送，不打标签，不改写历史，不提交 `_task/`、`last.txt`；不读、不改、不重建 `~/.crosserp/data.db`；不读密钥；删除数据前问 maken。不做防御性的兜底式设计，也不放松任何安全要求。
