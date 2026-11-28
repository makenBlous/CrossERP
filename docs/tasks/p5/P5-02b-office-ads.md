# P5-02b — 行政合同、固定资产、折旧、公告用品与广告投放（21 接口）

- **所属功能包：** [P5-02-office-crm-ads](P5-02-office-crm-ads.md) | [Stage 10 总览](PLAN.md)
- **状态：** 已完成（`S10-3` 交付 21 接口并对齐 `_dispatcher` `ai_mode` 联动，独立验收通过）
- **写集：** `src/crosserp/office/`、`src/crosserp/ads/`、`src/crosserp/api/routers/office.py`、`src/crosserp/api/routers/ads.py`、`tests/api/test_p5_office_ads.py`

## 接口清单（21 个）

- **行政（15 个）：** `GET /office/contracts`、`POST /office/contracts`、`PATCH /office/contracts/{id}`、`GET /office/assets`、`POST /office/assets`、`GET /office/assets/{id}`、`POST /office/assets/{id}/checkout`、`POST /office/assets/{id}/return`、`POST /office/assets/{id}/dispose`、`POST /office/assets/depreciation-runs`、`GET /office/announcements`、`POST /office/announcements`、`POST /office/announcements/{id}/publish`、`GET /office/supplies`、`POST /office/supply-requests`。
- **广告（6 个）：** `GET /ads/campaigns`、`GET /ads/imports`、`POST /ads/imports`、`GET /ads/performance`、`GET /ads/allocations`、`PUT /ads/campaigns/{id}/allocation`。

## 业务与安全验收标准

1. **资产全周期与财务凭证联动**：`Asset.create`、`Asset.dispose` 与 `DepreciationRun.create` 为 `high` 风险（L2 起草待审），其中折旧计提与资产处置经 `ledger/write_service.py` 生成平衡凭证草稿；`Announcement.publish` 为 `critical`（仅真人）。
2. **行政与广告 7 个中风险动作 24h 可撤销**：`OfficeContract.create`（`OfficeContract.cancel_draft`）、`OfficeContract.update`（`OfficeContract.revert_update`）、`Asset.checkout`（`Asset.revert_checkout`）、`Asset.return`（`Asset.revert_return`）、`Announcement.create`（`Announcement.cancel_draft`）、`SupplyRequest.create`（`SupplyRequest.cancel_draft` 同步回加 `OfficeSupply.on_hand_qty`）、`IngestBatch.create` 广告花费导入（`IngestBatch.cancel_ad_import` 清理对应 `ad_spend_daily` 并置 `ImportBatch.status = "superseded"`）。
3. **广告店铺隔离与确定性口径**：广告活动、效果（ACoS/ROAS 有理数/Decimal 计算，零浮点）与花费导入按 `permission_service.store_scope` 严格隔离；`AdCampaign.set_allocation` 为 `high` 风险（L2），校验各 SKU 分摊比例 `ratio` 合法且汇总等于 `1` 后生效。
4. **库存扣减边界**：`SupplyRequest.create` 申请数量超过 `OfficeSupply.on_hand_qty` 时拒绝（`409`/`422`），不得产生负库存。
