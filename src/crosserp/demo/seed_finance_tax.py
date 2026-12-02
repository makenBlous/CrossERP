"""结算对账、总账凭证、资金报销与税务出口退税领域规模化播种。"""

# 中文演示业务文本与说明使用全角标点。
# ruff: noqa: RUF001

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.db.schema import (
    AccountingPeriod,
    Batch,
    Budget,
    CashTransaction,
    CleansingIssue,
    Clearing,
    CogsRun,
    DedupCandidate,
    DocumentLink,
    EmployeeAdvance,
    ExpenseClaim,
    ExpensePolicy,
    ExportRebateCase,
    FxRateDaily,
    FxRevaluation,
    ImportBatch,
    Issue,
    LandedCostAllocation,
    LandedCostCharge,
    LandedCostVoucher,
    MappingRule,
    OpeningBatch,
    OpeningInvoiceLine,
    OpeningStockLine,
    PeriodReopenRequest,
    ProfitSnapshot,
    PurchaseOrder,
    RawRow,
    ReconRun,
    SalesOrder,
    Settlement,
    SettlementSplitLine,
    Shipment,
    Sku,
    Store,
    TaxSiteConfig,
    TravelRequest,
    VatMemoLine,
    VatReturn,
    Voucher,
    VoucherLine,
    Warehouse,
)
from crosserp.demo.seed_helpers import demo_uuid


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def seed_ingest_cleansing_and_fx(
    session: Session,
    *,
    admin_id: UUID,
    batches: list[ImportBatch],
    raw_rows: list[RawRow],
    settlements: list[Settlement],
    now: datetime,
) -> None:
    """播种清洗隔离、去重候选、映射规则、日汇率与结算清分行。"""
    if batches and raw_rows:
        issue_specs = (
            (
                "c1",
                0,
                "missing_sku_mapping",
                "sku",
                "平台商品编码 AMZ-TMP-881 尚未关联内部货号",
                {"suggestedSku": "INT-CUP-500"},
                "open",
                True,
            ),
            (
                "c2",
                1,
                "unknown_fee_type",
                "amount_description",
                "发现未归类平台费用描述：Vine Enrollment Fee",
                {"suggestedCategory": "marketing_fee"},
                "open",
                True,
            ),
            (
                "c3",
                2,
                "fx_rate_missing",
                "currency",
                "CAD 临时结算行缺少当日中间价汇率",
                {"suggestedRate": "5.1800"},
                "escalated",
                True,
            ),
            (
                "c4",
                3,
                "invalid_date_format",
                "posted_at",
                "源表日期字段包含非标准时区缩写 PST8PDT",
                {"normalizedFormat": "UTC"},
                "resolved",
                False,
            ),
            (
                "c5",
                4,
                "duplicate_order_line",
                "order_id",
                "同一订单号在跨期导出文件内重复出现",
                {"action": "dedup_skip"},
                "resolved",
                False,
            ),
            (
                "c6",
                5,
                "negative_qty_return",
                "qty",
                "退货明细数量标记为正数且金额为负",
                {"expectedQty": -1},
                "open",
                True,
            ),
            (
                "c7",
                6,
                "blank_warehouse_code",
                "fulfillment_center",
                "多渠道订单未提供履约仓编码，需指派发运仓",
                {"suggestedWarehouse": "WH-FBA-ONT8"},
                "open",
                False,
            ),
            (
                "c8",
                7,
                "tax_jurisdiction_unverified",
                "tax_collection_model",
                "欧洲站代扣增值税标识缺失，等待税务复核",
                {"suggestedLiability": "marketplace_collects"},
                "escalated",
                True,
            ),
        )
        for key, row_idx, kind, field, msg, sugg, st, money_imp in issue_specs:
            raw_obj = raw_rows[row_idx % len(raw_rows)]
            session.add(
                CleansingIssue(
                    id=demo_uuid(f"clean_issue.{key}"),
                    batch_id=raw_obj.batch_id,
                    raw_record_id=raw_obj.id,
                    row_no=raw_obj.row_no,
                    kind=kind,
                    field=field,
                    message=msg,
                    suggestion_json=sugg,
                    status=st,
                    handler="agent" if st != "resolved" else "human",
                    agent_attempts=1 if st != "open" else 0,
                    assignee_user_id=admin_id,
                    money_impact=money_imp,
                    version=1,
                    resolution_json={"resolvedBy": "admin", "note": "已完成核对修正"}
                    if st == "resolved"
                    else {},
                    escalation_json={"reason": "涉及税率或外币折算需财务确认"}
                    if st == "escalated"
                    else {},
                    created_at=now - timedelta(days=3, hours=row_idx),
                    updated_at=now - timedelta(hours=4),
                )
            )

    dedup_specs = (
        (
            "dd1",
            "supplier",
            ["SUP-SZ-001", "SUP-SZ-001-DUP"],
            "工商统一社会信用代码与收款银行账户尾号完全一致",
            "exact",
            "open",
        ),
        (
            "dd2",
            "sku",
            ["INT-MUG-300", "INT-MUG-300-OLD"],
            "商品条形码 EAN 与箱规尺寸完全重复",
            "high",
            "merged",
        ),
        (
            "dd3",
            "crm_customer",
            ["CUST-DE-002", "CUST-DE-ALICE"],
            "联系人邮箱域名与欧洲增值税号匹配",
            "high",
            "open",
        ),
        (
            "dd4",
            "carrier",
            ["CAR-MATSON", "CAR-MATSON-FAST"],
            "美森快船提单前缀相同但属独立清关代理账号",
            "medium",
            "rejected",
        ),
        (
            "dd5",
            "sku",
            ["INT-PAD-A5", "INT-PAD-A5-GIFT"],
            "SKU 英文品名高度相似但属于不同颜色款式",
            "low",
            "open",
        ),
    )
    for key, etype, ids, reason, conf, st in dedup_specs:
        session.add(
            DedupCandidate(
                id=demo_uuid(f"dedup.{key}"),
                entity_type=etype,
                ids=ids,
                reason=reason,
                confidence=conf,
                status=st,
                version=1,
                provenance={"source": "realistic_seed", "rule": "entity_similarity_v2"},
                merged_target_id=ids[0] if st == "merged" else None,
                created_at=now - timedelta(days=4),
                updated_at=now - timedelta(hours=6),
            )
        )

    rule_specs = (
        (
            "fee_amazon_us_commission",
            "v2026.11",
            "fee_map",
            {"sourceType": "ReferralFee", "accountKey": "platform_fee", "label": "平台佣金"},
            "active",
            True,
        ),
        (
            "fee_amazon_us_fba",
            "v2026.11",
            "fee_map",
            {
                "sourceType": "FBAPerUnitFulfillmentFee",
                "accountKey": "fba_fee",
                "label": "FBA 尾程配送费",
            },
            "active",
            True,
        ),
        (
            "fee_amazon_ads_ppc",
            "v2026.11",
            "fee_map",
            {"sourceType": "CostOfAdvertising", "accountKey": "ad_cost", "label": "站内广告扣费"},
            "active",
            True,
        ),
        (
            "col_shopify_payout",
            "v2026.10",
            "column_map",
            {"platform": "shopify", "amountCol": "Net", "feeCol": "Fee", "currencyCol": "Currency"},
            "active",
            True,
        ),
        (
            "tax_de_marketplace_vat",
            "v2026.11",
            "tax_rule",
            {"site": "DE", "liability": "marketplace_collects", "rate": "0.19"},
            "active",
            True,
        ),
        (
            "fx_boc_spot_mid",
            "v2026.11",
            "fx_source",
            {"provider": "BOC", "publishHourUtc": 1, "rounding": "HALF_UP"},
            "draft",
            False,
        ),
    )
    for idx, (rkey, rver, kind, body, st, verified) in enumerate(rule_specs):
        session.add(
            MappingRule(
                id=demo_uuid(f"map_rule.{rkey}.{rver}"),
                rule_key=rkey,
                rule_version=rver,
                kind=kind,
                body_json=body,
                status=st,
                verified=verified,
                version=1,
                created_at=now - timedelta(days=12 - idx),
                updated_at=now - timedelta(days=1),
                created_by=admin_id,
            )
        )

    rate_specs = (
        ("USD", "CNY", 72480, 10000),
        ("EUR", "CNY", 78540, 10000),
        ("GBP", "CNY", 91820, 10000),
        ("JPY", "CNY", 476, 10000),
        ("CAD", "CNY", 51850, 10000),
        ("AUD", "CNY", 47210, 10000),
    )
    for day_offset in range(6):
        rdate = (now - timedelta(days=day_offset)).date()
        for c_idx, (from_c, to_c, rnum, rden) in enumerate(rate_specs):
            adj = (day_offset % 3) * 15 - (c_idx % 2) * 10
            session.add(
                FxRateDaily(
                    id=demo_uuid(f"fx_daily.{rdate.isoformat()}.{from_c}.{to_c}"),
                    rate_date=rdate,
                    from_ccy=from_c,
                    to_ccy=to_c,
                    rate_num=rnum + adj,
                    rate_den=rden,
                    source="中国人民银行中间价",
                    status="approved" if day_offset > 0 else "pending",
                    requested_by=admin_id,
                    approved_by=admin_id if day_offset > 0 else None,
                    version=1,
                    created_at=now - timedelta(days=day_offset),
                    updated_at=now - timedelta(days=day_offset),
                )
            )

    for s_idx, sett in enumerate(settlements):
        ccy = sett.currency
        rate = Decimal("7.8540") if ccy == "EUR" else Decimal("7.2480")
        gross = abs(sett.total) if sett.total != Decimal("0") else Decimal("4200.0000")
        splits = (
            ("principal_revenue", (gross * Decimal("1.2800")).quantize(Decimal("0.0001"))),
            ("platform_commission", (gross * Decimal("-0.1500")).quantize(Decimal("0.0001"))),
            ("fulfillment_fee", (gross * Decimal("-0.1000")).quantize(Decimal("0.0001"))),
            ("refund_reserve", (gross * Decimal("-0.0300")).quantize(Decimal("0.0001"))),
        )
        for b_idx, (bucket, amt_fc) in enumerate(splits):
            session.add(
                SettlementSplitLine(
                    id=demo_uuid(f"split.{s_idx}.{b_idx}.{bucket}"),
                    settlement_id=sett.id,
                    bucket=bucket,
                    currency=ccy,
                    amount_fc=amt_fc,
                    amount_cny=(amt_fc * rate).quantize(Decimal("0.0001")),
                    rate_text=str(rate),
                    fee_map_id=demo_uuid("map_rule.fee_amazon_us_commission.v2026.11"),
                    created_at=now - timedelta(days=2),
                )
            )
    session.flush()


def seed_recon_and_profit(
    session: Session,
    *,
    stores_by_name: dict[str, Store],
    sku_by_code: dict[str, Sku],
    now: datetime,
    current_period: str,
) -> list[ReconRun]:
    """补充近两期全店铺对账运行、异常问题及多店铺 SKU 利润快照。"""
    periods = ["2026-11", current_period] if current_period != "2026-11" else ["2026-10", "2026-11"]
    store_list = list(stores_by_name.values())
    recon_runs: list[ReconRun] = []

    top_skus = [
        "INT-CUP-500",
        "INT-MUG-300",
        "INT-THERM-1L",
        "INT-EAR-PRO",
        "INT-HUB-7IN1",
        "INT-LAMP-02",
        "INT-GAN-100W",
        "INT-GAN-65W",
        "INT-STAND-AL",
        "INT-WEBCAM-4K",
        "INT-BOT-750",
        "INT-PAD-A5",
        "INT-TENT-2P",
        "INT-PET-FEED4L",
        "INT-PACK-35L",
    ]
    base_prices = {
        "INT-CUP-500": Decimal("29.9000"),
        "INT-MUG-300": Decimal("24.5000"),
        "INT-THERM-1L": Decimal("39.9000"),
        "INT-EAR-PRO": Decimal("79.9000"),
        "INT-HUB-7IN1": Decimal("36.9000"),
        "INT-LAMP-02": Decimal("54.9000"),
        "INT-GAN-100W": Decimal("49.9000"),
        "INT-GAN-65W": Decimal("35.9000"),
        "INT-STAND-AL": Decimal("42.0000"),
        "INT-WEBCAM-4K": Decimal("89.9000"),
        "INT-BOT-750": Decimal("21.9000"),
        "INT-PAD-A5": Decimal("18.5000"),
        "INT-TENT-2P": Decimal("149.0000"),
        "INT-PET-FEED4L": Decimal("86.0000"),
        "INT-PACK-35L": Decimal("68.0000"),
    }

    for p_idx, period in enumerate(periods):
        for s_idx, store in enumerate(store_list):
            run_id = demo_uuid(f"recon_run.{period}.{store.name}")
            groups_total = 48 + s_idx * 9 + p_idx * 6
            groups_matched = groups_total - (1 if s_idx % 2 == 0 else 0)
            run = ReconRun(
                id=run_id,
                store_id=store.id,
                period=period,
                as_of=(now - timedelta(days=(1 - p_idx) * 15)).date(),
                rule_set_version="recon_v4.2",
                started_at=now - timedelta(days=5 - p_idx * 3, hours=s_idx),
                finished_at=now
                - timedelta(days=5 - p_idx * 3, hours=s_idx)
                + timedelta(seconds=18),
                status="done",
                groups_total=groups_total,
                groups_matched=groups_matched,
                non_order_lines=6 + s_idx,
                created_by="admin",
            )
            session.add(run)
            session.flush()
            recon_runs.append(run)

            ccy = store.currency
            fx = Decimal("7.8540") if ccy == "EUR" else Decimal("7.2480")
            for k_idx, sku_code in enumerate(top_skus[:7] if s_idx < 3 else top_skus[7:14]):
                if sku_code not in sku_by_code:
                    continue
                unit_price = base_prices[sku_code]
                qty_sold = 35 + ((s_idx * 11 + k_idx * 7 + p_idx * 5) % 95)
                qty_refunded = 1 + (k_idx % 3)
                qty_net = qty_sold - qty_refunded
                rev = (unit_price * Decimal(qty_sold)).quantize(Decimal("0.0001"))
                fees = (rev * Decimal("0.2350")).quantize(Decimal("0.0001"))
                refunds = (unit_price * Decimal(qty_refunded)).quantize(Decimal("0.0001"))
                cogs = (rev * Decimal("0.2800")).quantize(Decimal("0.0001"))
                freight = (rev * Decimal("0.0750")).quantize(Decimal("0.0001"))
                ads = (rev * Decimal("0.0920")).quantize(Decimal("0.0001"))
                promo = (rev * Decimal("0.0300")).quantize(Decimal("0.0001"))
                profit = (rev - fees - refunds - cogs - freight - ads - promo).quantize(
                    Decimal("0.0001")
                )
                profit_cny = (profit * fx).quantize(Decimal("0.0001"))
                session.add(
                    ProfitSnapshot(
                        id=demo_uuid(f"profit.{period}.{store.name}.{sku_code}"),
                        period=period,
                        internal_sku=sku_code,
                        store_id=store.id,
                        revenue=rev,
                        fees=fees,
                        refunds=refunds,
                        cogs=cogs,
                        freight=freight,
                        ads=ads,
                        profit=profit,
                        currency=ccy,
                        calc_version="profit_v3.4",
                        inputs_hash=_sha256_text(f"{period}:{store.name}:{sku_code}"),
                        qty_sold=qty_sold,
                        qty_refunded=qty_refunded,
                        qty_net=qty_net,
                        promotion=promo,
                        fx_rate=fx,
                        profit_cny=profit_cny,
                        ads_included=True,
                        status="ok",
                        recon_run_id=run_id,
                    )
                )

    issue_specs: tuple[tuple[str, str, str, str, str, dict[str, Any]], ...] = (
        (
            "iss1",
            "AMOUNT_MISMATCH",
            "warning",
            "open",
            "结算单与订单实收存在 4.80 美元尾差(促销券跨期分摊)",
            {
                "order_id": "SO-US-2026-9901",
                "sku": "INT-CUP-500",
                "principal": "29.90",
                "item_price": "34.70",
                "diff": "4.80",
            },
        ),
        (
            "iss2",
            "NOT_IN_ERP",
            "warning",
            "open",
            "结算单存在系统内未查到的补发赔付订单记录, 待运营认领",
            {
                "order_id": "SO-US-2026-9988",
                "sku": "INT-EAR-PRO",
            },
        ),
        (
            "iss3",
            "UNKNOWN_FEE_TYPE",
            "info",
            "resolved",
            "欧洲站物流仓储附加费已人工重分类至仓储成本",
            {
                "source_file": "amazon_de_settlement.csv",
                "row_no": 42,
                "amount_type": "WarehouseStorageAdj",
                "amount_description": "DE Warehouse Storage Fee",
            },
        ),
        (
            "iss4",
            "REFUND_WITHOUT_ORDER",
            "warning",
            "open",
            "买家仅退款未匹配到原销售订单, 建议核查历史期订单导入",
            {
                "order_id": "SO-DE-2026-9811",
                "sku": "INT-THERM-1L",
            },
        ),
        (
            "iss5",
            "FEE_OVERCHARGE",
            "info",
            "resolved",
            "单件配送费高于标准费率参考值 1.90 美元, 已复核确认",
            {
                "order_id": "SO-US-2026-9903",
                "sku": "INT-HUB-7IN1",
                "fee_amount": "8.40",
                "fee_reference": "6.50",
                "qty": 1,
                "fee_expected": "6.50",
            },
        ),
        (
            "iss6",
            "SETTLEMENT_UNBALANCED",
            "warning",
            "open",
            "Shopify 打款批次明细合计与总额存在 11.50 美元差额",
            {
                "settlement_id": "SYN-SETTLE-SH-202611",
                "total_amount": "12300.00",
                "line_sum": "12288.50",
                "diff": "11.50",
            },
        ),
    )
    session.flush()
    for idx, (ikey, kind, sev, st, note, extra_detail) in enumerate(issue_specs):
        run_obj = recon_runs[idx % len(recon_runs)]
        detail_payload: dict[str, Any] = {"period": run_obj.period, "summary": note, **extra_detail}
        session.add(
            Issue(
                id=demo_uuid(f"recon_issue.{ikey}"),
                recon_run_id=run_obj.id,
                kind=kind,
                severity=sev,
                detail_json=detail_payload,
                status=st,
                resolution_note="已完成人工认领并记入差异备查" if st == "resolved" else None,
                tags_json=["对账复核", sev],
                created_at=now - timedelta(days=3, hours=idx),
            )
        )
    session.flush()
    return recon_runs


def seed_ledger_and_vouchers(
    session: Session,
    *,
    admin_id: UUID,
    stores_by_name: dict[str, Store],
    settlements: list[Settlement],
    warehouses: dict[str, Warehouse],
    shipments: dict[str, Shipment],
    now: datetime,
    current_period: str,
) -> dict[str, Any]:
    """播种会计期间、期初建账、凭证分录、结转重估、到岸成本、资金核销与单据血缘。"""
    period_specs = (
        (
            "2026-09",
            "closed",
            [
                {
                    "key": "settlement_reconciled",
                    "title": "全站结算核对",
                    "passed": True,
                    "details": {"matchedRate": "100%"},
                },
                {
                    "key": "inventory_cogs",
                    "title": "期末存货结转",
                    "passed": True,
                    "details": {"status": "posted"},
                },
            ],
        ),
        (
            "2026-10",
            "closed",
            [
                {
                    "key": "settlement_reconciled",
                    "title": "全站结算核对",
                    "passed": True,
                    "details": {"matchedRate": "99.4%"},
                },
                {
                    "key": "inventory_cogs",
                    "title": "期末存货结转",
                    "passed": True,
                    "details": {"status": "posted"},
                },
                {
                    "key": "fx_revaluation",
                    "title": "汇兑重估入账",
                    "passed": True,
                    "details": {"currency": "USD/EUR"},
                },
            ],
        ),
        (
            "2026-11",
            "closing",
            [
                {
                    "key": "settlement_reconciled",
                    "title": "全站结算核对",
                    "passed": True,
                    "details": {"matchedRate": "98.8%"},
                },
                {
                    "key": "landed_cost",
                    "title": "到岸成本分摊",
                    "passed": True,
                    "details": {"vouchers": 3},
                },
                {
                    "key": "voucher_posted",
                    "title": "凭证终审过账",
                    "passed": False,
                    "details": {"pendingVouchers": 2},
                },
            ],
        ),
        (
            current_period,
            "open",
            [
                {
                    "key": "settlement_import",
                    "title": "日常结算导入",
                    "passed": True,
                    "details": {"batches": 6},
                },
                {
                    "key": "voucher_audit",
                    "title": "待审凭证核对",
                    "passed": False,
                    "details": {"draftCount": 3},
                },
            ],
        ),
    )
    created_periods: set[str] = set()
    for period, st, checklist in period_specs:
        if period in created_periods:
            continue
        created_periods.add(period)
        session.add(
            AccountingPeriod(
                id=demo_uuid(f"acct_period.{period}"),
                period=period,
                status=st,
                checklist_json=checklist,
                closed_by=admin_id if st == "closed" else None,
                closed_at=now - timedelta(days=10) if st == "closed" else None,
                version=1,
                created_at=now - timedelta(days=45),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    session.add(
        PeriodReopenRequest(
            id=demo_uuid("reopen.2026-09"),
            period="2026-09",
            reason="补录德国站点 9 月底一笔海外仓仓储费调整分录",
            impact_text="影响 2026-09 仓储成本约 1,280.00 元人民币",
            affected_voucher_ids_json=[],
            requested_by=admin_id,
            closed_by_snapshot=admin_id,
            approved_by=admin_id,
            status="approved",
            version=1,
            created_at=now - timedelta(days=25),
            updated_at=now - timedelta(days=24),
        )
    )
    session.add(
        PeriodReopenRequest(
            id=demo_uuid("reopen.2026-10"),
            period="2026-10",
            reason="供应商 10 月末模具分摊发票跨月寄达，申请反结账补计成本",
            impact_text="影响 2026-10 在途库存及应付暂估约 4,500.00 元人民币",
            affected_voucher_ids_json=[],
            requested_by=admin_id,
            closed_by_snapshot=admin_id,
            status="pending",
            version=1,
            created_at=now - timedelta(days=2),
            updated_at=now - timedelta(hours=12),
        )
    )

    store_list = list(stores_by_name.values())
    us_store = stores_by_name["amazon-us"]
    de_store = stores_by_name["amazon-de"]
    sh_store = stores_by_name["shopify-main"]

    voucher_specs = (
        (
            "VCH-202610-001",
            "2026-10",
            us_store.id,
            "settlement",
            "SETT-US-1001",
            "posted",
            1,
            "USD",
            Decimal("18420.0000"),
            "platform_receivable",
            "112201",
            "应收平台款",
            "sales_revenue",
            "600101",
            "主营业务收入",
            "确认北美旗舰店 10 月销售结算收入",
        ),
        (
            "VCH-202610-002",
            "2026-10",
            us_store.id,
            "cogs",
            "COGS-202610",
            "posted",
            1,
            "CNY",
            Decimal("48600.0000"),
            "cogs",
            "640101",
            "主营业务成本",
            "inventory",
            "140501",
            "库存商品",
            "结转 10 月出库商品采购成本",
        ),
        (
            "VCH-202610-003",
            "2026-10",
            de_store.id,
            "settlement",
            "SETT-DE-1002",
            "posted",
            1,
            "EUR",
            Decimal("9650.0000"),
            "platform_receivable",
            "112201",
            "应收平台款",
            "sales_revenue",
            "600101",
            "主营业务收入",
            "确认德国自营店 10 月结算净额",
        ),
        (
            "VCH-202610-004",
            "2026-10",
            sh_store.id,
            "cash_clearing",
            "CLR-SH-1001",
            "posted",
            1,
            "USD",
            Decimal("12300.0000"),
            "bank_deposit",
            "100201",
            "银行存款-美元户",
            "platform_receivable",
            "112201",
            "应收平台款",
            "Shopify 独立站货款回笼入账",
        ),
        (
            "VCH-202610-005",
            "2026-10",
            None,
            "fx_revaluation",
            "FX-202610-USD",
            "posted",
            1,
            "CNY",
            Decimal("3420.5000"),
            "platform_receivable",
            "112201",
            "应收平台款",
            "fx_unrealized",
            "660302",
            "未实现汇兑损益",
            "10 月末美元外币余额汇兑重估",
        ),
        (
            "VCH-202611-001",
            "2026-11",
            us_store.id,
            "settlement",
            "SETT-US-1101",
            "approved",
            1,
            "USD",
            Decimal("22680.0000"),
            "platform_receivable",
            "112201",
            "应收平台款",
            "sales_revenue",
            "600101",
            "主营业务收入",
            "北美旗舰店 11 月上半月结算入账",
        ),
        (
            "VCH-202611-002",
            "2026-11",
            us_store.id,
            "ad_cost",
            "AD-202611-US",
            "approved",
            1,
            "USD",
            Decimal("3840.0000"),
            "ad_cost",
            "660102",
            "销售费用-站内广告",
            "platform_receivable",
            "112201",
            "应收平台款",
            "Amazon SP 广告扣款分摊确认",
        ),
        (
            "VCH-202611-003",
            "2026-11",
            de_store.id,
            "platform_fee",
            "FEE-202611-DE",
            "posted",
            1,
            "EUR",
            Decimal("2980.0000"),
            "fba_fee",
            "660103",
            "销售费用-FBA配送",
            "platform_receivable",
            "112201",
            "应收平台款",
            "德国仓 FBA 尾程配送费结算",
        ),
        (
            "VCH-202611-004",
            "2026-11",
            None,
            "landed_cost",
            "LCV-202611-01",
            "approved",
            1,
            "CNY",
            Decimal("19600.0000"),
            "inventory",
            "140501",
            "库存商品",
            "landed_cost_clearing",
            "140402",
            "到岸成本暂估",
            "美森快船到达仓商品分摊海运头程",
        ),
        (
            "VCH-202611-005",
            "2026-11",
            None,
            "purchase_receipt",
            "RCV-202611-01",
            "posted",
            1,
            "CNY",
            Decimal("56400.0000"),
            "inventory",
            "140501",
            "库存商品",
            "grni",
            "220202",
            "应付暂估款",
            "饮水杯具批次采购验收入库暂估",
        ),
        (
            "VCH-202611-006",
            "2026-11",
            None,
            "cogs",
            "COGS-202611",
            "approved",
            1,
            "CNY",
            Decimal("61250.0000"),
            "cogs",
            "640101",
            "主营业务成本",
            "inventory",
            "140501",
            "库存商品",
            "11 月销售商品加权成本结转",
        ),
        (
            "VCH-202611-007",
            "2026-11",
            None,
            "expense_claim",
            "EXP-202611-02",
            "posted",
            1,
            "CNY",
            Decimal("4860.0000"),
            "admin_expense",
            "660201",
            "管理费用-差旅费",
            "bank_deposit",
            "100202",
            "银行存款-人民币基本户",
            "深圳秋季选品展会差旅报销付款",
        ),
        (
            "VCH-202611-008",
            "2026-11",
            de_store.id,
            "vat_return",
            "VAT-DE-202611",
            "pending_approval",
            0,
            "EUR",
            Decimal("2140.0000"),
            "vat_output",
            "222101",
            "应交税费-海外VAT",
            "platform_receivable",
            "112201",
            "应收平台款",
            "德国站 11 月自缴 VAT 计提凭证",
        ),
        (
            f"VCH-{current_period.replace('-', '')}-001",
            current_period,
            us_store.id,
            "settlement",
            "SETT-US-CURR",
            "pending_approval",
            0,
            "USD",
            Decimal("15920.0000"),
            "platform_receivable",
            "112201",
            "应收平台款",
            "sales_revenue",
            "600101",
            "主营业务收入",
            "本期北美旗舰店首周结算草稿",
        ),
        (
            f"VCH-{current_period.replace('-', '')}-002",
            current_period,
            sh_store.id,
            "settlement",
            "SETT-SH-CURR",
            "draft",
            0,
            "USD",
            Decimal("8450.0000"),
            "platform_receivable",
            "112201",
            "应收平台款",
            "sales_revenue",
            "600101",
            "主营业务收入",
            "本期 Shopify 独立站销售结算草稿",
        ),
        (
            f"VCH-{current_period.replace('-', '')}-003",
            current_period,
            None,
            "freight_check",
            "FRT-CURR-02",
            "pending_approval",
            0,
            "CNY",
            Decimal("16950.0000"),
            "inventory_in_transit",
            "140401",
            "在途物资",
            "ap",
            "220201",
            "应付账款-头程物流",
            "欧洲空运头程账单暂估待审",
        ),
        (
            f"VCH-{current_period.replace('-', '')}-004",
            current_period,
            None,
            "expense_claim",
            "EXP-CURR-01",
            "draft",
            0,
            "CNY",
            Decimal("3280.0000"),
            "admin_expense",
            "660203",
            "管理费用-办公采购",
            "bank_deposit",
            "100202",
            "银行存款-人民币基本户",
            "办公耗材采购付款草稿",
        ),
        (
            f"VCH-{current_period.replace('-', '')}-005",
            current_period,
            None,
            "payroll",
            "PAY-CURR-01",
            "pending_approval",
            0,
            "CNY",
            Decimal("194500.0000"),
            "admin_expense",
            "660205",
            "应付职工薪酬",
            "bank_deposit",
            "100202",
            "银行存款-人民币基本户",
            "月度全员实发工资及社保计提凭证",
        ),
        (
            f"VCH-{current_period.replace('-', '')}-006",
            current_period,
            de_store.id,
            "fx_revaluation",
            "FX-CURR-EUR",
            "draft",
            0,
            "CNY",
            Decimal("1890.0000"),
            "platform_receivable",
            "112201",
            "应收平台款",
            "fx_unrealized",
            "660302",
            "未实现汇兑损益",
            "本期欧元账户重估试算草稿",
        ),
        (
            "VCH-202610-006",
            "2026-10",
            us_store.id,
            "manual_adjust",
            "ADJ-202610-REV",
            "reversed",
            1,
            "USD",
            Decimal("1200.0000"),
            "sales_revenue",
            "600101",
            "主营业务收入",
            "platform_receivable",
            "112201",
            "应收平台款",
            "已红字冲销的重算调账凭证",
        ),
    )

    vouchers: dict[str, Voucher] = {}
    for idx, (
        vno,
        period,
        st_id,
        src_type,
        src_id,
        state,
        docst,
        ccy,
        amt,
        d_key,
        d_code,
        d_name,
        c_key,
        c_code,
        c_name,
        memo,
    ) in enumerate(voucher_specs):
        vid = demo_uuid(f"voucher.{vno}")
        v_row = Voucher(
            id=vid,
            voucher_no=vno,
            store_id=st_id,
            period=period,
            source_type=src_type,
            source_id=src_id,
            state=state,
            docstatus=docst,
            origin="agent" if idx % 5 == 4 else "human",
            on_behalf_of=admin_id if idx % 5 == 4 else None,
            currency=ccy,
            total_debit=amt,
            total_credit=amt,
            inputs_hash=_sha256_text(f"in:{vno}:{amt}"),
            accounts_hash=_sha256_text(f"acc:{d_code}:{c_code}"),
            provenance_json={"source": "realistic_seed", "voucherNo": vno},
            created_by="admin",
            created_at=now - timedelta(days=28 - (idx % 20)),
            updated_at=now - timedelta(hours=idx + 1),
        )
        session.add(v_row)
        session.flush()
        vouchers[vno] = v_row
        session.add(
            VoucherLine(
                id=demo_uuid(f"vline.{vno}.1"),
                voucher_id=vid,
                line_no=1,
                account_key=d_key,
                account_code=d_code,
                account_name=d_name,
                debit=amt,
                credit=Decimal("0.0000"),
                summary=memo,
                source_ref=src_id,
            )
        )
        session.add(
            VoucherLine(
                id=demo_uuid(f"vline.{vno}.2"),
                voucher_id=vid,
                line_no=2,
                account_key=c_key,
                account_code=c_code,
                account_name=c_name,
                debit=Decimal("0.0000"),
                credit=amt,
                summary=memo,
                source_ref=src_id,
            )
        )
    session.flush()

    v_list = list(vouchers.values())
    ob = OpeningBatch(
        id=demo_uuid("opening_batch.2026-09"),
        as_of=datetime(2026, 9, 30, tzinfo=now.tzinfo).date(),
        period="2026-09",
        status="posted",
        trial_debit=Decimal("1850000.0000"),
        trial_credit=Decimal("1850000.0000"),
        stock_total=Decimal("642000.0000"),
        voucher_id=v_list[0].id,
        approved_by=admin_id,
        balances_json=[
            {
                "accountCode": "100201",
                "accountName": "银行存款-美元户",
                "debit": "420000.00",
                "credit": "0.00",
            },
            {
                "accountCode": "140501",
                "accountName": "库存商品",
                "debit": "642000.00",
                "credit": "0.00",
            },
            {
                "accountCode": "220201",
                "accountName": "应付账款",
                "debit": "0.00",
                "credit": "318000.00",
            },
        ],
        version=1,
        created_by=admin_id,
        created_at=now - timedelta(days=60),
        updated_at=now - timedelta(days=59),
        provenance_json={"source": "realistic_seed"},
    )
    session.add(ob)
    session.flush()

    wh_sz = warehouses["sz"]
    wh_ont = warehouses["fba_ont8"]
    for idx, (sku_c, qty, amt, wh_obj) in enumerate(
        (
            ("INT-CUP-500", 1200, Decimal("45600.0000"), wh_ont),
            ("INT-MUG-300", 800, Decimal("24800.0000"), wh_ont),
            ("INT-EAR-PRO", 600, Decimal("79200.0000"), wh_sz),
            ("INT-GAN-100W", 900, Decimal("77400.0000"), wh_sz),
        )
    ):
        session.add(
            OpeningStockLine(
                id=demo_uuid(f"open_stock.{idx}"),
                batch_id=ob.id,
                warehouse_id=wh_obj.id,
                internal_sku=sku_c,
                qty=qty,
                amount=amt,
                lot_no=f"OPEN-LOT-0{idx + 1}",
                created_at=now - timedelta(days=60),
            )
        )
    for idx, (side, partner, doc_no, ccy, fc, cny) in enumerate(
        (
            (
                "ar",
                "Amazon North America Services",
                "AR-OPEN-001",
                "USD",
                Decimal("24500.0000"),
                Decimal("177576.0000"),
            ),
            (
                "ar",
                "Amazon EU Sarl",
                "AR-OPEN-002",
                "EUR",
                Decimal("14200.0000"),
                Decimal("111526.8000"),
            ),
            (
                "ap",
                "永康市恒瑞不锈钢制品有限公司",
                "AP-OPEN-001",
                "CNY",
                Decimal("84600.0000"),
                Decimal("84600.0000"),
            ),
            (
                "ap",
                "东莞市声学创新电子科技公司",
                "AP-OPEN-002",
                "CNY",
                Decimal("112000.0000"),
                Decimal("112000.0000"),
            ),
        )
    ):
        session.add(
            OpeningInvoiceLine(
                id=demo_uuid(f"open_inv.{idx}"),
                batch_id=ob.id,
                store_id=us_store.id if ccy == "USD" else de_store.id,
                side=side,
                partner_ref=partner,
                doc_no=doc_no,
                currency=ccy,
                amount_fc=fc,
                amount_cny=cny,
                due_on=(now + timedelta(days=15 + idx * 5)).date(),
                created_at=now - timedelta(days=60),
            )
        )

    for idx, (period, st, vno, total_c) in enumerate(
        (
            ("2026-10", "posted", "VCH-202610-002", Decimal("48600.0000")),
            ("2026-11", "approved", "VCH-202611-006", Decimal("61250.0000")),
            (current_period, "calculated", "VCH-202611-006", Decimal("24890.0000")),
        )
    ):
        session.add(
            CogsRun(
                id=demo_uuid(f"cogs_run.{idx}.{period}"),
                store_id=us_store.id,
                period=period,
                status=st,
                voucher_id=vouchers[vno].id,
                total_cost=total_c,
                currency="CNY",
                lines_json=[
                    {"sku": "INT-CUP-500", "qty": 420, "unitCost": "38.00", "cost": "15960.00"}
                ],
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=20 - idx * 8),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    for idx, (period, ccy, base_c, reval_c, st) in enumerate(
        (
            ("2026-10", "USD", Decimal("420000.0000"), Decimal("423420.5000"), "posted"),
            ("2026-11", "EUR", Decimal("185000.0000"), Decimal("186410.0000"), "approved"),
            (current_period, "GBP", Decimal("92000.0000"), Decimal("92740.0000"), "draft"),
        )
    ):
        session.add(
            FxRevaluation(
                id=demo_uuid(f"fx_reval.{idx}.{period}.{ccy}"),
                period=period,
                currency=ccy,
                base_currency="CNY",
                base_cny=base_c,
                revalued_cny=reval_c,
                diff_cny=(reval_c - base_c),
                rate_text="7.2480" if ccy == "USD" else ("7.8540" if ccy == "EUR" else "9.1820"),
                reversal_policy="next_period_first_day",
                status=st,
                voucher_id=vouchers["VCH-202610-005"].id,
                details_json={"accountCode": "112201", "openFcBalance": "58000.00"},
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=15 - idx * 5),
                updated_at=now - timedelta(hours=8),
                provenance_json={"source": "realistic_seed"},
            )
        )

    lcv_specs = (
        (
            "lcv1",
            "ship5",
            "2026-11",
            "weight",
            "posted",
            Decimal("19600.0000"),
            "INT-GAN-100W",
            "fba_abe8",
        ),
        (
            "lcv2",
            "ship6",
            "2026-11",
            "value",
            "approved",
            Decimal("14200.0000"),
            "INT-GAN-65W",
            "fba_fra3",
        ),
        (
            "lcv3",
            "ship7",
            "2026-10",
            "quantity",
            "posted",
            Decimal("12900.0000"),
            "INT-HUB-7IN1",
            "fba_ont8",
        ),
        (
            "lcv4",
            "ship12",
            current_period,
            "weight",
            "draft",
            Decimal("13600.0000"),
            "INT-PACK-35L",
            "fba_fra3",
        ),
    )
    for lkey, sh_k, period, basis, st, tot, sku_c, wh_k in lcv_specs:
        lcv_id = demo_uuid(f"lcv.{lkey}")
        session.add(
            LandedCostVoucher(
                id=lcv_id,
                shipment_id=shipments[sh_k].id,
                store_id=us_store.id,
                period=period,
                basis=basis,
                status=st,
                docstatus=1 if st in {"approved", "posted"} else 0,
                total_cost=tot,
                tail_difference=Decimal("0.0000"),
                currency="CNY",
                voucher_id=vouchers["VCH-202611-004"].id,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=10),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
        session.flush()
        session.add(
            LandedCostCharge(
                id=demo_uuid(f"lcv_chg.{lkey}.1"),
                lcv_id=lcv_id,
                charge_type="ocean_freight",
                currency="CNY",
                amount_fc=tot,
                rate_text="1.0000",
                amount_cny=tot,
                basis=basis,
                created_at=now - timedelta(days=10),
            )
        )
        default_batch_id = session.scalar(select(Batch.id).limit(1))
        session.add(
            LandedCostAllocation(
                id=demo_uuid(f"lcv_alloc.{lkey}.1"),
                lcv_id=lcv_id,
                batch_id=default_batch_id,
                internal_sku=sku_c,
                warehouse_id=warehouses[wh_k].id,
                weight=1200,
                qty_total=500,
                qty_sold=180,
                qty_on_hand=320,
                amount=tot,
                to_stock=(tot * Decimal("0.6400")).quantize(Decimal("0.0001")),
                to_cogs=(tot * Decimal("0.3600")).quantize(Decimal("0.0001")),
                tail_flag=False,
                created_at=now - timedelta(days=10),
            )
        )

    cash_txns: list[CashTransaction] = []
    cash_specs = (
        (
            "ct1",
            us_store,
            "BANK-USD-CMB",
            "USD",
            Decimal("18420.0000"),
            Decimal("133508.1600"),
            "Amazon Payments Inc",
            "matched",
        ),
        (
            "ct2",
            de_store,
            "BANK-EUR-HSBC",
            "EUR",
            Decimal("9650.0000"),
            Decimal("75791.1000"),
            "Amazon Payments Europe",
            "matched",
        ),
        (
            "ct3",
            sh_store,
            "BANK-USD-CMB",
            "USD",
            Decimal("12300.0000"),
            Decimal("89150.4000"),
            "Stripe Payouts US",
            "matched",
        ),
        (
            "ct4",
            us_store,
            "BANK-USD-CMB",
            "USD",
            Decimal("14880.0000"),
            Decimal("107850.2400"),
            "Amazon Payments Inc",
            "unmatched",
        ),
        (
            "ct5",
            None,
            "BANK-CNY-ICBC",
            "CNY",
            Decimal("-56400.0000"),
            Decimal("-56400.0000"),
            "永康市恒瑞不锈钢制品有限公司",
            "matched",
        ),
        (
            "ct6",
            None,
            "BANK-CNY-ICBC",
            "CNY",
            Decimal("-19600.0000"),
            Decimal("-19600.0000"),
            "美森快船华南订舱代理",
            "matched",
        ),
        (
            "ct7",
            None,
            "BANK-CNY-ICBC",
            "CNY",
            Decimal("-4860.0000"),
            Decimal("-4860.0000"),
            "深圳参展差旅报销付款",
            "matched",
        ),
        (
            "ct8",
            de_store,
            "BANK-EUR-HSBC",
            "EUR",
            Decimal("6420.0000"),
            Decimal("50422.6800"),
            "PayPal Europe SARL",
            "unmatched",
        ),
        (
            "ct9",
            us_store,
            "BANK-USD-CMB",
            "USD",
            Decimal("-3840.0000"),
            Decimal("-27832.3200"),
            "Amazon Advertising Fee",
            "matched",
        ),
        (
            "ct10",
            None,
            "BANK-CNY-ICBC",
            "CNY",
            Decimal("-84200.0000"),
            Decimal("-84200.0000"),
            "东莞市声学创新电子科技公司",
            "matched",
        ),
        (
            "ct11",
            None,
            "BANK-CNY-ICBC",
            "CNY",
            Decimal("-16950.0000"),
            Decimal("-16950.0000"),
            "中外运跨境空运专运结算",
            "unmatched",
        ),
        (
            "ct12",
            sh_store,
            "BANK-USD-CMB",
            "USD",
            Decimal("5490.0000"),
            Decimal("39791.5200"),
            "Shopify Payments Settlement",
            "unmatched",
        ),
    )
    for idx, (ckey, st_obj, acct, ccy, amt, base_amt, cp, st) in enumerate(cash_specs):
        ct = CashTransaction(
            id=demo_uuid(f"cash_txn.{ckey}"),
            store_id=st_obj.id if st_obj is not None else None,
            account_id=acct,
            currency=ccy,
            amount=amt,
            base_amount=base_amt,
            value_date=(now - timedelta(days=idx + 1)).date(),
            counterparty=cp,
            reference_no=f"BNK-REF-2026-{idx + 501:04d}",
            status=st,
            version=1,
            created_at=now - timedelta(days=idx + 1),
            updated_at=now - timedelta(hours=3),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(ct)
        cash_txns.append(ct)
    session.flush()

    for idx in range(10):
        st_obj = store_list[idx % len(store_list)]
        # 保留多笔平台结算单拥有未核销余额, 以便 /finance/ar 与账龄分桶展示真实平台应收
        sett_obj = settlements[idx % len(settlements)] if settlements and idx < 6 else None
        ct_obj = cash_txns[idx % len(cash_txns)]
        qst = "cleared" if idx < 6 else "pending_review"
        cst = "posted" if idx < 5 else "draft"
        clear_amt = abs(ct_obj.amount)
        if sett_obj is not None and sett_obj.total > Decimal("0"):
            partial_cap = (sett_obj.total * Decimal("0.3500")).quantize(Decimal("0.01"))
            if partial_cap > Decimal("0"):
                clear_amt = min(clear_amt, partial_cap)
        session.add(
            Clearing(
                id=demo_uuid(f"clearing.clr{idx + 1}"),
                store_id=st_obj.id,
                settlement_id=sett_obj.id if sett_obj is not None else None,
                cash_txn_id=ct_obj.id,
                currency=sett_obj.currency if sett_obj is not None else ct_obj.currency,
                amount=clear_amt,
                bank_charge=Decimal("15.0000") if ct_obj.currency != "CNY" else Decimal("0.0000"),
                fx_diff=Decimal("18.4000") if ct_obj.currency != "CNY" else Decimal("0.0000"),
                rule_id="clear_by_settlement_ref",
                queue_status=qst,
                status=cst,
                items_json=[{"ref": ct_obj.reference_no, "amount": str(clear_amt)}],
                voucher_id=vouchers["VCH-202610-004"].id if cst == "posted" else None,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=12 - idx),
                updated_at=now - timedelta(hours=4),
                provenance_json={"source": "realistic_seed"},
            )
        )

    for idx, (f_type, f_id, t_type, t_id, rel) in enumerate(
        (
            (
                "settlement",
                str(settlements[0].id) if settlements else "SETT-0",
                "voucher",
                str(vouchers["VCH-202610-001"].id),
                "generates_voucher",
            ),
            (
                "clearing",
                str(demo_uuid("clearing.clr1")),
                "cash_transaction",
                str(cash_txns[0].id),
                "clears_cash",
            ),
            (
                "shipment",
                str(shipments["ship5"].id),
                "landed_cost_voucher",
                str(demo_uuid("lcv.lcv1")),
                "allocates_landed_cost",
            ),
            (
                "landed_cost_voucher",
                str(demo_uuid("lcv.lcv1")),
                "voucher",
                str(vouchers["VCH-202611-004"].id),
                "generates_voucher",
            ),
            (
                "cogs_run",
                str(demo_uuid("cogs_run.0.2026-10")),
                "voucher",
                str(vouchers["VCH-202610-002"].id),
                "generates_voucher",
            ),
            (
                "fx_revaluation",
                str(demo_uuid("fx_reval.0.2026-10.USD")),
                "voucher",
                str(vouchers["VCH-202610-005"].id),
                "generates_voucher",
            ),
        )
    ):
        session.add(
            DocumentLink(
                id=demo_uuid(f"doc_link.{idx}"),
                from_type=f_type,
                from_id=f_id,
                to_type=t_type,
                to_id=t_id,
                relation=rel,
                created_at=now - timedelta(days=5),
            )
        )

    session.flush()
    return {"vouchers": vouchers, "cashTransactions": cash_txns}


def seed_expenses_and_tax(
    session: Session,
    *,
    admin_id: UUID,
    users_by_name: dict[str, UUID],
    stores_by_name: dict[str, Store],
    settlements: list[Settlement],
    vouchers: dict[str, Voucher],
    orders: list[SalesOrder],
    purchase_orders: dict[str, PurchaseOrder],
    now: datetime,
    current_period: str,
) -> dict[str, Any]:
    """播种费控报销预算、海外站税务口径、VAT 备查与申报及出口退税案卷。"""
    pol_specs = (
        (
            "POL-TRAVEL-CN",
            "国内差旅住宿与交通标准",
            "travel",
            Decimal("1800.0000"),
            {"hotelCapPerNight": 600, "mealPerDay": 150},
        ),
        (
            "POL-TRAVEL-EXPO",
            "海外展会参展专项标准",
            "travel",
            Decimal("18000.0000"),
            {"flightClass": "economy", "requiresPreApproval": True},
        ),
        (
            "POL-OFFICE-SUP",
            "日常办公耗材与快递标准",
            "office",
            Decimal("2000.0000"),
            {"requiresInvoice": True},
        ),
        (
            "POL-SAMPLE-DEV",
            "新品选品与打样打车费用标准",
            "sample",
            Decimal("5000.0000"),
            {"sampleReceiptRequired": True},
        ),
        (
            "POL-TEAM-BUILD",
            "季度部门团建经费标准",
            "welfare",
            Decimal("3000.0000"),
            {"perHeadCap": 300},
        ),
    )
    policies: dict[str, ExpensePolicy] = {}
    for code, name, cat, cap, rules in pol_specs:
        pol = ExpensePolicy(
            id=demo_uuid(f"exp_pol.{code}"),
            code=code,
            name=name,
            category=cat,
            currency="CNY",
            cap_amount=cap,
            rules_json=rules,
            active=True,
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=40),
            updated_at=now - timedelta(days=5),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(pol)
        policies[code] = pol

    budget_specs = (
        ("ops", Decimal("120000.0000"), Decimal("48600.0000"), "active"),
        ("supply_chain", Decimal("90000.0000"), Decimal("31200.0000"), "active"),
        ("finance", Decimal("45000.0000"), Decimal("14800.0000"), "active"),
        ("product_rnd", Decimal("85000.0000"), Decimal("52400.0000"), "active"),
        ("warehouse", Decimal("65000.0000"), Decimal("28900.0000"), "active"),
        ("hr_admin", Decimal("55000.0000"), Decimal("22100.0000"), "active"),
    )
    budgets: dict[str, Budget] = {}
    for dept, amt, used, st in budget_specs:
        b = Budget(
            id=demo_uuid(f"budget.{dept}.{current_period}"),
            department=dept,
            period=current_period,
            currency="CNY",
            amount=amt,
            used=used,
            status=st,
            adjustments_json=[],
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=30),
            updated_at=now - timedelta(days=2),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(b)
        budgets[dept] = b
    session.flush()

    ops_uid = users_by_name["ops"]
    buyer_uid = users_by_name["buyer"]
    fin_uid = users_by_name["finance"]

    trips: dict[str, TravelRequest] = {}
    for tkey, tno, uid, dept, dest, purpose, bgt_amt, st in (
        (
            "tr1",
            "TRP-2026-001",
            ops_uid,
            "ops",
            "深圳 · 跨境选品展",
            "拜访核心户外装备与水杯制造商并洽谈 Q4 旺季产能锁定",
            Decimal("6500.0000"),
            "completed",
        ),
        (
            "tr2",
            "TRP-2026-002",
            buyer_uid,
            "supply_chain",
            "浙江 · 永康/义乌",
            "实地验厂新开模钛杯产线及检查首批大货抽检",
            Decimal("4200.0000"),
            "approved",
        ),
        (
            "tr3",
            "TRP-2026-003",
            ops_uid,
            "ops",
            "德国 · 柏林 IFA",
            "欧洲市场海外仓现场盘点与旺季广告策略对接",
            Decimal("22000.0000"),
            "submitted",
        ),
        (
            "tr4",
            "TRP-2026-004",
            fin_uid,
            "finance",
            "上海 · 税务合规峰会",
            "参加跨境出口退税与欧盟 VAT 新政研讨",
            Decimal("3800.0000"),
            "approved",
        ),
        (
            "tr5",
            "TRP-2026-005",
            admin_id,
            "product_rnd",
            "东莞 · 声学实验室",
            "确认主动降噪耳机 Pro 二代固件测试与包装结构打样",
            Decimal("2400.0000"),
            "draft",
        ),
    ):
        tr = TravelRequest(
            id=demo_uuid(f"travel.{tkey}"),
            trip_no=tno,
            employee_id=uid,
            department=dept,
            destination=dest,
            purpose=purpose,
            start_date=(now - timedelta(days=8)).date(),
            end_date=(now - timedelta(days=5)).date(),
            currency="CNY",
            budget=bgt_amt,
            status=st,
            suggestions_json=[],
            version=1,
            created_by=uid,
            created_at=now - timedelta(days=14),
            updated_at=now - timedelta(days=1),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(tr)
        trips[tkey] = tr
    session.flush()

    claims: dict[str, ExpenseClaim] = {}
    claim_specs = (
        (
            "exp1",
            "EXP-202611-001",
            ops_uid,
            "ops",
            "paid",
            Decimal("4860.0000"),
            "POL-TRAVEL-CN",
            "tr1",
            "VCH-202611-007",
            "深圳秋季跨境电商选品展往返机票及酒店",
        ),
        (
            "exp2",
            "EXP-202611-002",
            buyer_uid,
            "supply_chain",
            "approved",
            Decimal("2680.0000"),
            "POL-TRAVEL-CN",
            "tr2",
            None,
            "永康验厂高铁及当地住宿报销",
        ),
        (
            "exp3",
            "EXP-202611-003",
            admin_id,
            "product_rnd",
            "submitted",
            Decimal("3890.0000"),
            "POL-SAMPLE-DEV",
            None,
            None,
            "桌面无线挂灯新开模打样及包装设计打样费",
        ),
        (
            "exp4",
            "EXP-202612-001",
            fin_uid,
            "finance",
            "draft",
            Decimal("3280.0000"),
            "POL-OFFICE-SUP",
            None,
            "VCH-202611-007",
            "财务凭证专用装订机与档案耗材采购",
        ),
        (
            "exp5",
            "EXP-202612-002",
            ops_uid,
            "ops",
            "submitted",
            Decimal("1850.0000"),
            "POL-TEAM-BUILD",
            None,
            None,
            "黑五网一冲刺复盘部门团建餐费",
        ),
        (
            "exp6",
            "EXP-202612-003",
            buyer_uid,
            "supply_chain",
            "paid",
            Decimal("1420.0000"),
            "POL-SAMPLE-DEV",
            None,
            None,
            "快递寄送欧盟合规认证测试样品运费",
        ),
        (
            "exp7",
            "EXP-202612-004",
            admin_id,
            "hr_admin",
            "approved",
            Decimal("960.0000"),
            "POL-OFFICE-SUP",
            None,
            None,
            "新入职运营及仓储人员办公套装补购",
        ),
        (
            "exp8",
            "EXP-202612-005",
            ops_uid,
            "ops",
            "draft",
            Decimal("2150.0000"),
            "POL-TRAVEL-EXPO",
            "tr3",
            None,
            "柏林展会前期物料印刷及展台预订定金",
        ),
    )
    for ckey, cno, uid, dept, st, tot, pol_c, tr_k, v_k, item_desc in claim_specs:
        ec = ExpenseClaim(
            id=demo_uuid(f"expense_claim.{ckey}"),
            claim_no=cno,
            employee_id=uid,
            department=dept,
            status=st,
            currency="CNY",
            total=tot,
            lines_json=[{"category": dept, "description": item_desc, "amount": str(tot)}],
            attachments_json=[],
            budget_id=budgets[dept].id,
            travel_request_id=trips[tr_k].id if tr_k is not None else None,
            policy_id=policies[pol_c].id,
            voucher_id=vouchers[v_k].id if v_k is not None else None,
            origin="human",
            paid_by=admin_id if st == "paid" else None,
            paid_at=now - timedelta(days=2) if st == "paid" else None,
            payment_account="BANK-CNY-ICBC" if st == "paid" else None,
            version=1,
            created_by=uid,
            created_at=now - timedelta(days=6),
            updated_at=now - timedelta(hours=10),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(ec)
        claims[ckey] = ec
    session.flush()

    advance_specs: tuple[
        tuple[str, str, UUID, str, Decimal, Decimal, str, str, str | None], ...
    ] = (
        (
            "adv1",
            "ADV-2026-001",
            ops_uid,
            "ops",
            Decimal("5000.0000"),
            Decimal("140.0000"),
            "partially_offset",
            "深圳选品展差旅备用金",
            "exp1",
        ),
        (
            "adv2",
            "ADV-2026-002",
            buyer_uid,
            "supply_chain",
            Decimal("3000.0000"),
            Decimal("3000.0000"),
            "paid",
            "义乌及永康供应商验厂现金押金",
            None,
        ),
        (
            "adv3",
            "ADV-2026-003",
            admin_id,
            "product_rnd",
            Decimal("8000.0000"),
            Decimal("8000.0000"),
            "approved",
            "德国市场新品摄影工作室预付款借款",
            None,
        ),
        (
            "adv4",
            "ADV-2026-004",
            fin_uid,
            "finance",
            Decimal("2000.0000"),
            Decimal("0.0000"),
            "settled",
            "上海税务峰会备用金已全额冲销",
            None,
        ),
    )
    for idx, (akey, lno, uid, dept, amt, out_amt, st, reason, adv_ckey) in enumerate(advance_specs):
        session.add(
            EmployeeAdvance(
                id=demo_uuid(f"advance.{akey}"),
                loan_no=lno,
                employee_id=uid,
                department=dept,
                currency="CNY",
                amount=amt,
                outstanding=out_amt,
                status=st,
                reason=reason,
                offset_claim_id=claims[adv_ckey].id if adv_ckey is not None else None,
                paid_by=admin_id if st in {"paid", "partially_offset", "settled"} else None,
                paid_at=now - timedelta(days=12 - idx)
                if st in {"paid", "partially_offset", "settled"}
                else None,
                repayments_json=[],
                version=1,
                created_by=uid,
                created_at=now - timedelta(days=14 - idx),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    us_store = stores_by_name["amazon-us"]
    de_store = stores_by_name["amazon-de"]
    sh_store = stores_by_name["shopify-main"]

    for idx, (st_obj, site, liab, r_num, exp_mode) in enumerate(
        (
            (us_store, "US", "marketplace_collects", 0, "refund"),
            (de_store, "DE", "seller_self", 19, "refund"),
            (de_store, "FR", "marketplace_collects", 20, "exempt"),
            (de_store, "GB", "marketplace_collects", 20, "refund"),
            (sh_store, "US", "not_applicable", 0, "exempt"),
        )
    ):
        session.add(
            TaxSiteConfig(
                id=demo_uuid(f"tax_cfg.{idx}.{site}"),
                store_id=st_obj.id,
                site=site,
                liability=liab,
                vat_rate_num=r_num,
                vat_rate_den=100,
                cn_export_mode=exp_mode,
                effective_from=datetime(2026, 1, 1, tzinfo=now.tzinfo).date(),
                approved_by=admin_id,
                status="active",
                version=1,
                created_at=now - timedelta(days=90),
                updated_at=now - timedelta(days=5),
                provenance_json={"source": "realistic_seed"},
            )
        )

    for idx in range(12):
        st_obj = de_store if idx % 2 == 0 else us_store
        site = ["DE", "FR", "GB", "US"][idx % 4]
        ccy = "EUR" if site in {"DE", "FR"} else ("GBP" if site == "GB" else "USD")
        fc = Decimal("420.0000") + Decimal(idx * 65)
        fx = (
            Decimal("7.8540")
            if ccy == "EUR"
            else (Decimal("9.1820") if ccy == "GBP" else Decimal("7.2480"))
        )
        session.add(
            VatMemoLine(
                id=demo_uuid(f"vat_memo.{idx}"),
                settlement_id=settlements[idx % len(settlements)].id if settlements else None,
                store_id=st_obj.id,
                site=site,
                period="2026-11" if idx < 6 else current_period,
                currency=ccy,
                amount_fc=fc,
                amount_cny=(fc * fx).quantize(Decimal("0.0001")),
                note=f"{site} 站点平台代扣代缴税额备查记录 #{idx + 1}",
                created_at=now - timedelta(days=idx + 1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    for idx, (st_obj, ctry, period, ccy, amt, plat_col, st) in enumerate(
        (
            (de_store, "DE", "2026-10", "EUR", Decimal("2380.0000"), False, "submitted"),
            (de_store, "DE", "2026-11", "EUR", Decimal("2140.0000"), False, "accrued"),
            (de_store, "FR", "2026-11", "EUR", Decimal("960.0000"), True, "submitted"),
            (de_store, "GB", current_period, "GBP", Decimal("1480.0000"), True, "draft"),
            (us_store, "US", current_period, "USD", Decimal("890.0000"), True, "draft"),
        )
    ):
        session.add(
            VatReturn(
                id=demo_uuid(f"vat_ret.{idx}.{ctry}.{period}"),
                store_id=st_obj.id,
                country=ctry,
                period=period,
                currency=ccy,
                amount=amt,
                platform_collected=plat_col,
                accrual_only=True,
                status=st,
                voucher_id=vouchers["VCH-202611-008"].id if ctry == "DE" else None,
                submitted_by=admin_id if st == "submitted" else None,
                submitted_at=now - timedelta(days=5) if st == "submitted" else None,
                details_json={"taxableSales": "12480.00", "platformCollected": plat_col},
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=12 - idx),
                updated_at=now - timedelta(hours=10),
                provenance_json={"source": "realistic_seed"},
            )
        )

    po_vals = list(purchase_orders.values())
    for idx, (cno, st_obj, period, reb_amt, comp, st, docs) in enumerate(
        (
            (
                "REB-2026-001",
                us_store,
                "2026-10",
                Decimal("14820.0000"),
                "complete",
                "filed",
                ["报关单", "增值税专用发票", "海运提单", "收汇水单"],
            ),
            (
                "REB-2026-002",
                de_store,
                "2026-10",
                Decimal("11240.0000"),
                "complete",
                "approved",
                ["报关单", "增值税专用发票", "空运运单", "收汇水单"],
            ),
            (
                "REB-2026-003",
                us_store,
                "2026-11",
                Decimal("19650.0000"),
                "complete",
                "ready",
                ["报关单", "增值税专用发票", "海运提单", "收汇水单"],
            ),
            (
                "REB-2026-004",
                sh_store,
                "2026-11",
                Decimal("8460.0000"),
                "incomplete",
                "collecting",
                ["报关单", "海运提单"],
            ),
            (
                "REB-2026-005",
                us_store,
                current_period,
                Decimal("12300.0000"),
                "incomplete",
                "collecting",
                ["报关单"],
            ),
        )
    ):
        session.add(
            ExportRebateCase(
                id=demo_uuid(f"rebate.{cno}"),
                case_no=cno,
                store_id=st_obj.id,
                purchase_order_id=po_vals[idx % len(po_vals)].id if po_vals else None,
                sales_order_id=orders[idx % len(orders)].id if orders else None,
                period=period,
                currency="CNY",
                rebate_amount=reb_amt,
                docs_json=[{"name": d, "ready": True} for d in docs],
                completeness=comp,
                status=st,
                validation_summary_json={
                    "invoiceMatched": comp == "complete",
                    "fxSettled": st in {"filed", "approved"},
                },
                filed_by=admin_id if st == "filed" else None,
                filed_at=now - timedelta(days=4) if st == "filed" else None,
                filing_ref=f"TAX-SZ-2026-{idx + 901:04d}" if st == "filed" else None,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=15 - idx * 2),
                updated_at=now - timedelta(hours=6),
                provenance_json={"source": "realistic_seed"},
            )
        )

    session.flush()
    return {"expenseClaims": claims, "budgets": budgets}
