# 税务跟踪与出口退税单证（P3-01-tax）

- **状态：** 已完成 Stage 5B 实现与隔离 SQLite 独立验收（合流提交 `7d44a11`；MySQL 8.4 按 D4 路径 B 待专用服务器补验）
- **功能包：** P3-01（见 [PLAN](PLAN.md)、[任务总览](../README.md)）
- **规则：** [rules.md](../rules.md)；验收流程 [acceptance.md](../acceptance.md)
- **依据：** [08 v4](../../design/08-后端模块与API设计.md) §5.12、`08/openapi-draft.yaml`、`08/ontology-entities.yaml`、[07 设计](../../design/07-成本记账与补货计划补齐.md) B-5.7

## 方向与业务价值

提供 VAT 申报跟踪（平台代扣仅备查 `vat_memo_line`、卖家自负只计提不申报）与出口退税单证上传、齐套校验及向税务申报登记。

## 范围：接口与实体动作

共 6 个接口。

| 方法 路径 | 实体动作 | 权限点 | 风险 | AI | 08 行 | OpenAPI 行 | 请求体 | 来源 |
|---|---|---|---|---|---|---|---|---|
| `GET /tax/vat-returns` | `VatReturn.list` | `vat_return:read` | none | L1 | 730 | 12571 | — | 前端已声明 |
| `POST /tax/vat-returns/{id}/submit` | `VatReturn.submit` | `vat_return:write` | high | L2 | 731 | 12613 | ActionInput | 前端已声明 |
| `GET /tax/export-rebates` | `ExportRebateCase.list` | `export_tax_rebate:read` | none | L1 | 732 | 12668 | — | 前端已声明 |
| `POST /tax/export-rebates/{id}/documents` | `ExportRebateCase.documents` | `export_tax_rebate:write` | medium | L3 | 733 | 12710 | Record | 前端已声明 |
| `POST /tax/export-rebates/{id}/validate` | `ExportRebateCase.validate` | `export_tax_rebate:write` | low | L3 | 734 | 12774 | ActionInput | 前端已声明 |
| `POST /tax/export-rebates/{id}/file` | `ExportRebateCase.file` | `export_tax_rebate:submit` | critical | L0 | 735 | 25219 | ActionInput | 推断 |

涉及实体（目录位置）：`VatReturn`（`ontology-entities.yaml` 第 4450 行）、`ExportRebateCase`（第 4490 行）

## 依赖

- Stage 5A 合入、`0062` 迁移（`vat_return`、`tax_site_config`、`vat_memo_line`、`export_rebate_case` 等表）及平台 `FileObject`。

## 必须复用的共用函数

`make_action_dispatcher`、`api_endpoint`、`PermissionService.store_scope`、`ApprovalGateway.submit`、`AuditRecorder`、`PermissionService.serialize`、`crosserp.ledger.write_service`。

## 权限点与风险档

- **none**（只读，AI 可直接调用）：`VatReturn.list`、`ExportRebateCase.list`
- **low**（低风险，AI 可直接执行）：`ExportRebateCase.validate`
- **medium**（中风险，AI 可直接执行并写 `agent_undo` 24h 可撤销）：`ExportRebateCase.documents`
- **high**（高风险，AI 最多起草/待审）：`VatReturn.submit`
- **critical**（危动作，AI 禁用，仅真人）：`ExportRebateCase.file`
- 权限点：`vat_return:read`、`vat_return:write`、`export_tax_rebate:read`、`export_tax_rebate:write`、`export_tax_rebate:submit`。

## 金额与时区

- 按「站点 × 店铺」`tax_site_config.liability` 区分：`marketplace_collects` 仅备查不计提 `vat_output`；`seller_self` 按 `round_half_up(gross * r_num / (r_den + r_num))` 计提，只做计提与开票数据留存，不做对外税局申报。

## 验收标准（逐条可测试）

1. `api_endpoint` 与 OpenAPI 草案一致；`ExportRebateCase.file` 对 AI 严格拦截 403。
2. `ExportRebateCase.documents` 支持中风险 24h 撤销并关联 `FileObject`。
3. 平台代扣场景确认不产生 `vat_output` 凭证行；仅卖家自负站点计提。
4. 全量权限/范围/幂等/审计与 `check_merge_guard.py` 0 命中。

## 不做

- 不对接境外税局直报 XML 接口，不自动计算具体出口退税率。
