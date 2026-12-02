"""采购与补货、头程物流、CRM 客户与销售售后领域规模化播种。"""

# 中文演示业务文本与说明使用全角标点。
# ruff: noqa: RUF001

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.db.schema import (
    Carrier,
    CrmActivity,
    CrmContact,
    CrmCustomer,
    CrmCustomerReview,
    CrmLead,
    CrmOpportunity,
    CrmTicket,
    DemandFactor,
    FreightCheck,
    Listing,
    OrderException,
    PurchaseContract,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    PurchaseReturn,
    PurchaseReturnLine,
    RateCard,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    Rfq,
    RfqLine,
    RfqQuote,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    SalesReturnLine,
    Shipment,
    ShipmentCharge,
    ShipmentLine,
    Sku,
    Store,
    Supplier,
    SupplierScore,
    SupplierStatement,
    TrackingEvent,
    Warehouse,
)
from crosserp.demo.seed_helpers import demo_uuid, ensure_demo_file


def seed_procurement_and_replenishment(
    session: Session,
    *,
    admin_id: UUID,
    warehouses: dict[str, Warehouse],
    sku_by_code: dict[str, Sku],
    now: datetime,
    current_period: str,
) -> dict[str, Any]:
    """播种 12 家供应商、绩效评分、需求因子、补货计划、RFQ、合同、18 张采购单、收退货及对账单."""
    supplier_specs = (
        (
            "xingyao",
            "永康市星耀不锈钢制品厂",
            "CNY",
            "active",
            "91330784MA2DEMO01",
            "6222021202000112233",
        ),
        (
            "acoustics",
            "东莞市声学智造科技有限公司",
            "CNY",
            "active",
            "91441900MA5DEMO02",
            "6228480402000556677",
        ),
        (
            "youpin",
            "义乌市优品箱包供应链有限公司",
            "CNY",
            "active",
            "91330782MA2DEMO03",
            "6217001502000889900",
        ),
        (
            "ganpower",
            "深圳瑞能半导体电源有限公司",
            "CNY",
            "active",
            "91440300MA5DEMO04",
            "6225880102000991122",
        ),
        (
            "lumitech",
            "佛山市光影光电精密制造厂",
            "CNY",
            "active",
            "91440600MA5DEMO05",
            "6222022002000445566",
        ),
        (
            "peakgear",
            "宁波山野户外装备股份有限公司",
            "CNY",
            "active",
            "91330200MA2DEMO06",
            "6226090102000778899",
        ),
        (
            "nordicwood",
            "苏州简木家居木艺有限公司",
            "CNY",
            "active",
            "91320500MA1DEMO07",
            "6214830202000665544",
        ),
        (
            "brewpro",
            "厦门精萃咖啡器具实业有限公司",
            "CNY",
            "active",
            "91350200MA3DEMO08",
            "6228480802000332211",
        ),
        (
            "petjoy",
            "杭州萌宠智能电器科技有限公司",
            "CNY",
            "active",
            "91330100MA2DEMO09",
            "6227001302000119988",
        ),
        (
            "texhome",
            "南通云棉家用纺织品有限公司",
            "CNY",
            "active",
            "91320600MA1DEMO10",
            "6222620402000227733",
        ),
        (
            "pacsteel",
            "Pacific Precision Metals Co., Ltd.",
            "USD",
            "active",
            "US-EIN-94-331088",
            "US880012340098",
        ),
        (
            "oldpack",
            "清远旧版纸塑包材厂（待整改）",
            "CNY",
            "blocked",
            "91441800MA5DEMO12",
            "6217002202000001122",
        ),
    )
    suppliers: dict[str, Supplier] = {}
    for idx, (key, name, currency, status, tax_id, bank) in enumerate(supplier_specs):
        sup_row = Supplier(
            id=demo_uuid(f"supplier.{key}"),
            name=name,
            currency=currency,
            status=status,
            tax_id=tax_id,
            bank_account=bank,
            aliases_json=[name[:6], key.upper()],
            provenance_json={"source": "realistic_seed"},
            version=1,
            created_at=now - timedelta(days=90 - idx),
            updated_at=now - timedelta(days=1),
        )
        session.add(sup_row)
        suppliers[key] = sup_row
    session.flush()

    # 12 条供应商评分
    score_vals = (
        "96.5",
        "94.2",
        "91.8",
        "95.0",
        "93.4",
        "92.0",
        "90.6",
        "94.8",
        "92.9",
        "88.5",
        "91.2",
        None,
    )
    for idx, (key, *_rest) in enumerate(supplier_specs):
        sc_val = score_vals[idx]
        session.add(
            SupplierScore(
                id=demo_uuid(f"supscore.{key}"),
                supplier_id=suppliers[key].id,
                as_of=now - timedelta(days=2),
                period=current_period,
                status="scored" if sc_val is not None else "insufficient_data",
                score=sc_val,
                factors_json={
                    "onTimeRate": "0.96" if sc_val is not None else "0.00",
                    "defectRate": "0.008" if sc_val is not None else "0.000",
                    "leadTimeDays": 12 + (idx % 6),
                },
                version=1,
                created_at=now - timedelta(days=2),
                updated_at=now - timedelta(days=1),
            )
        )

    # 10 条需求修正因子(scope_kind: sku / warehouse / store; status: draft / approved)
    today_date = now.date()
    df_specs = (
        ("sku:INT-CUP-500", "sku", "INT-CUP-500", "1.3500", "approved"),
        ("sku:INT-EAR-PRO", "sku", "INT-EAR-PRO", "1.5000", "approved"),
        ("sku:INT-LAMP-02", "sku", "INT-LAMP-02", "1.2500", "approved"),
        ("sku:INT-KETTLE-600", "sku", "INT-KETTLE-600", "1.4000", "draft"),
        ("sku:INT-GAN-100W", "sku", "INT-GAN-100W", "1.3000", "approved"),
        ("sku:INT-TENT-2P", "sku", "INT-TENT-2P", "0.8500", "approved"),
        ("sku:INT-PET-FEED4L", "sku", "INT-PET-FEED4L", "1.4500", "draft"),
        ("sku:INT-HUB-7IN1", "sku", "INT-HUB-7IN1", "1.2000", "approved"),
        ("warehouse:fba_ont8", "warehouse", str(warehouses["fba_ont8"].id), "1.1800", "approved"),
        ("warehouse:fba_fra3", "warehouse", str(warehouses["fba_fra3"].id), "1.1200", "draft"),
    )
    df_ids: list[UUID] = []
    for idx, (scope_str, skind, starget, mult, st) in enumerate(df_specs):
        df_id = demo_uuid(f"df.{idx}.{scope_str}")
        df_ids.append(df_id)
        session.add(
            DemandFactor(
                id=df_id,
                scope=scope_str,
                scope_kind=skind,
                scope_target=starget,
                multiplier=mult,
                valid_from=today_date - timedelta(days=7),
                valid_to=today_date + timedelta(days=45),
                status=st,
                proposed_by=admin_id,
                approved_by=admin_id if st == "approved" else None,
                approved_at=(now - timedelta(days=2)) if st == "approved" else None,
                provenance_json={"source": "realistic_seed", "reason": "黑五与圣诞旺季备货预测"},
                version=1,
                created_at=now - timedelta(days=5),
                updated_at=now - timedelta(days=1),
            )
        )
    session.flush()

    # 8 份年度采购框架合同(关联演示附件)
    contract_specs = (
        ("ctr_xingyao", "xingyao", "永康星耀 2026 年度保温杯具框架采购合同", "active", 180),
        ("ctr_acoustics", "acoustics", "东莞声学主动降噪耳机 OEM 供货协议", "active", 240),
        ("ctr_youpin", "youpin", "义乌优品箱包收纳系列年度协议", "active", 150),
        ("ctr_ganpower", "ganpower", "瑞能 65W/100W 氮化镓快充框架合同", "active", 210),
        ("ctr_lumitech", "lumitech", "光影桌面护眼灯具贴牌制造协议", "active", 190),
        ("ctr_peakgear", "peakgear", "山野户外露营装备 2026 备货合同", "active", 160),
        ("ctr_brewpro", "brewpro", "厦门精萃咖啡手冲器具年度协议", "draft", 365),
        ("ctr_oldpack", "oldpack", "2025 年度旧版包材供应协议", "expired", -15),
    )
    for c_key, sup_k, title, st, valid_days in contract_specs:
        contract_file = ensure_demo_file(
            session,
            key=f"contract.{c_key}",
            filename=f"{c_key}_agreement.txt",
            content_type="text/plain",
            content_bytes=f"CrossERP 框架采购合同档案\n合同名称：{title}\n状态：{st}\n".encode(),
            uploaded_by=admin_id,
            now=now,
        )
        session.add(
            PurchaseContract(
                id=demo_uuid(f"pcontract.{c_key}"),
                supplier_id=suppliers[sup_k].id,
                title=title,
                status=st,
                valid_from=today_date - timedelta(days=120),
                valid_to=today_date + timedelta(days=valid_days),
                file_id=contract_file.id,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=60),
                updated_at=now - timedelta(days=2),
            )
        )

    # 18 张采购单 PurchaseOrder + 42 条明细
    po_specs: tuple[tuple[str, str, str, str, str, list[tuple[str, int, int, str]]], ...] = (
        ("po1", "xingyao", "sz", "CNY", "approved", [("INT-CUP-500", 1200, 0, "45.0000")]),
        (
            "po2",
            "acoustics",
            "sz",
            "CNY",
            "partially_received",
            [("INT-EAR-PRO", 600, 320, "132.0000"), ("INT-WEBCAM-4K", 200, 120, "168.0000")],
        ),
        (
            "po3",
            "youpin",
            "nb",
            "CNY",
            "draft",
            [("INT-BAG-01", 500, 0, "44.0000"), ("INT-SLING-6L", 300, 0, "66.0000")],
        ),
        (
            "po4",
            "xingyao",
            "nb",
            "CNY",
            "received",
            [("INT-THERM-1L", 600, 600, "60.0000"), ("INT-CUP-750", 400, 400, "44.0000")],
        ),
        (
            "po5",
            "ganpower",
            "dg",
            "CNY",
            "received",
            [
                ("INT-GAN-100W", 800, 800, "86.0000"),
                ("INT-GAN-65W", 600, 600, "58.0000"),
                ("INT-PB-20K", 350, 350, "118.0000"),
            ],
        ),
        (
            "po6",
            "lumitech",
            "sz",
            "CNY",
            "approved",
            [("INT-LAMP-02", 500, 0, "92.0000"), ("INT-LAMP-CLIP", 300, 0, "74.0000")],
        ),
        (
            "po7",
            "peakgear",
            "nb",
            "CNY",
            "partially_received",
            [
                ("INT-TENT-2P", 240, 150, "245.0000"),
                ("INT-CHAIR-FLD", 400, 260, "76.0000"),
                ("INT-POLE-CF", 300, 200, "92.0000"),
            ],
        ),
        (
            "po8",
            "brewpro",
            "sz",
            "CNY",
            "pending",
            [
                ("INT-KETTLE-600", 350, 0, "112.0000"),
                ("INT-GRIND-PRO", 280, 0, "94.0000"),
                ("INT-SCALE-CF", 400, 0, "46.0000"),
            ],
        ),
        (
            "po9",
            "petjoy",
            "nb",
            "CNY",
            "approved",
            [("INT-PET-FEED4L", 400, 0, "158.0000"), ("INT-PET-FTN3L", 500, 0, "74.0000")],
        ),
        (
            "po10",
            "nordicwood",
            "sz",
            "CNY",
            "received",
            [
                ("INT-RISER-WAL", 250, 250, "128.0000"),
                ("INT-DESK-MAT", 600, 600, "32.0000"),
                ("INT-STAND-AL", 400, 400, "66.0000"),
            ],
        ),
        (
            "po11",
            "acoustics",
            "dg",
            "CNY",
            "received",
            [
                ("INT-HUB-7IN1", 900, 900, "57.0000"),
                ("INT-DOCK-TB4", 120, 120, "365.0000"),
                ("INT-SSD-ENC", 500, 500, "44.0000"),
            ],
        ),
        (
            "po12",
            "texhome",
            "nb",
            "CNY",
            "partially_received",
            [
                ("INT-BOX-LINEN", 700, 400, "39.0000"),
                ("INT-TEE-M", 600, 350, "42.0000"),
                ("INT-HOODIE-GRY", 300, 180, "84.0000"),
            ],
        ),
        (
            "po13",
            "youpin",
            "nb",
            "CNY",
            "received",
            [
                ("INT-BACKPACK-22L", 350, 350, "135.0000"),
                ("INT-CUBE-SET6", 500, 500, "36.0000"),
                ("INT-WASH-BAG", 450, 450, "29.0000"),
            ],
        ),
        (
            "po14",
            "xingyao",
            "sz",
            "CNY",
            "pending",
            [("INT-MUG-300", 900, 0, "31.0000"), ("INT-TEA-P400", 400, 0, "34.0000")],
        ),
        (
            "po15",
            "ganpower",
            "dg",
            "CNY",
            "draft",
            [("INT-MAG-PAD", 600, 0, "78.0000"), ("INT-CABLE-2M", 1500, 0, "16.0000")],
        ),
        (
            "po16",
            "lumitech",
            "sz",
            "CNY",
            "received",
            [
                ("INT-KB-MECH75", 300, 300, "185.0000"),
                ("INT-MOUSE-ERG", 500, 500, "52.0000"),
                ("INT-ARM-MON", 200, 200, "82.0000"),
            ],
        ),
        (
            "po17",
            "petjoy",
            "nb",
            "CNY",
            "received",
            [("INT-PET-BRUSH", 220, 220, "172.0000"), ("INT-PET-SEAT", 350, 350, "58.0000")],
        ),
        ("po18", "pacsteel", "la_os", "USD", "cancelled", [("INT-CUP-500", 300, 0, "6.5000")]),
    )
    po_rows: dict[str, PurchaseOrder] = {}
    po_lines_map: dict[str, list[PurchaseOrderLine]] = {}
    for idx, (po_key, sup_k, wh_k, ccy, st, line_defs) in enumerate(po_specs):
        po_id = demo_uuid(f"po.{po_key}")
        fx = Decimal("7.18000000") if ccy == "USD" else Decimal("1.00000000")
        total_amt = Decimal("0.0000")
        for _sku_c, qty, _rec, unit_p in line_defs:
            total_amt += (Decimal(qty) * Decimal(unit_p)).quantize(Decimal("0.0001"))
        base_total = (total_amt * fx).quantize(Decimal("0.0001"))

        po_row = PurchaseOrder(
            id=po_id,
            supplier_id=suppliers[sup_k].id,
            warehouse_id=warehouses[wh_k].id,
            currency=ccy,
            fx_rate=fx,
            status=st,
            total_amount=total_amt,
            base_total_amount=base_total,
            origin="ai" if idx in (5, 8) else "human",
            from_plan_line_id=None,
            from_rfq_id=None,
            provenance_json={"source": "realistic_seed", "poNo": f"PO-2026-{idx + 101:03d}"},
            version=1,
            created_at=now - timedelta(days=25 - (idx % 20)),
            updated_at=now - timedelta(hours=4),
        )
        session.add(po_row)
        po_rows[po_key] = po_row
        po_lines_map[po_key] = []
    session.flush()

    for idx, (po_key, _sup_k, _wh_k, ccy, _st, line_defs) in enumerate(po_specs):
        fx = Decimal("7.18000000") if ccy == "USD" else Decimal("1.00000000")
        for line_no, (sku_c, qty, rec_qty, unit_p) in enumerate(line_defs, start=1):
            line_amt = (Decimal(qty) * Decimal(unit_p)).quantize(Decimal("0.0001"))
            base_line_amt = (line_amt * fx).quantize(Decimal("0.0001"))
            pl_row = PurchaseOrderLine(
                id=demo_uuid(f"poline.{po_key}.{line_no}"),
                po_id=po_rows[po_key].id,
                line_no=line_no,
                internal_sku=sku_c,
                qty=qty,
                received_qty=rec_qty,
                returned_qty=10 if po_key == "po4" and line_no == 1 else 0,
                unit_price=unit_p,
                expected_at=now + timedelta(days=4 + (idx % 10)),
                line_amount=line_amt,
                base_line_amount=base_line_amt,
            )
            session.add(pl_row)
            po_lines_map[po_key].append(pl_row)
    session.flush()

    # 10 张采购收货单 PurchaseReceipt
    rcpt_po_keys = ("po2", "po4", "po5", "po7", "po10", "po11", "po12", "po13", "po16", "po17")
    for idx, pk in enumerate(rcpt_po_keys):
        po_row = po_rows[pk]
        plines = po_lines_map[pk]
        rec_total = Decimal("0.0000")
        for pl in plines:
            if pl.received_qty > 0:
                rec_total += (Decimal(pl.received_qty) * Decimal(pl.unit_price)).quantize(
                    Decimal("0.0001")
                )
        rc_id = demo_uuid(f"receipt.{pk}")
        session.add(
            PurchaseReceipt(
                id=rc_id,
                po_id=po_row.id,
                supplier_id=po_row.supplier_id,
                warehouse_id=po_row.warehouse_id
                if po_row.warehouse_id is not None
                else warehouses["sz"].id,
                status="confirmed" if idx < 9 else "draft",
                occurred_at=now - timedelta(days=12 - idx),
                currency=po_row.currency,
                total_amount=rec_total,
                base_total_amount=rec_total,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=12 - idx),
                updated_at=now - timedelta(days=1),
            )
        )
        for line_no, pl in enumerate(plines, start=1):
            if pl.received_qty <= 0:
                continue
            l_amt = (Decimal(pl.received_qty) * Decimal(pl.unit_price)).quantize(Decimal("0.0001"))
            session.add(
                PurchaseReceiptLine(
                    id=demo_uuid(f"receiptline.{pk}.{line_no}"),
                    receipt_id=rc_id,
                    po_line_id=pl.id,
                    line_no=line_no,
                    internal_sku=pl.internal_sku,
                    qty=pl.received_qty,
                    line_amount=l_amt,
                    base_line_amount=l_amt,
                )
            )

    # 5 张采购退货单 PurchaseReturn
    ret_specs = (
        ("po4", 10, "confirmed"),
        ("po5", 15, "confirmed"),
        ("po10", 8, "confirmed"),
        ("po12", 12, "draft"),
        ("po13", 6, "draft"),
    )
    for idx, (pk, r_qty, r_st) in enumerate(ret_specs):
        po_row = po_rows[pk]
        pl = po_lines_map[pk][0]
        r_amt = (Decimal(r_qty) * Decimal(pl.unit_price)).quantize(Decimal("0.0001"))
        pr_id = demo_uuid(f"preturn.{pk}.{idx}")
        session.add(
            PurchaseReturn(
                id=pr_id,
                po_id=po_row.id,
                supplier_id=po_row.supplier_id,
                warehouse_id=po_row.warehouse_id
                if po_row.warehouse_id is not None
                else warehouses["sz"].id,
                status=r_st,
                confirmed_at=(now - timedelta(days=4 - idx)) if r_st == "confirmed" else None,
                currency=po_row.currency,
                total_amount=r_amt,
                base_total_amount=r_amt,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=5),
                updated_at=now - timedelta(days=1),
            )
        )
        session.add(
            PurchaseReturnLine(
                id=demo_uuid(f"preturnline.{pk}.{idx}.1"),
                return_id=pr_id,
                po_line_id=pl.id,
                line_no=1,
                internal_sku=pl.internal_sku,
                qty=r_qty,
                line_amount=r_amt,
                base_line_amount=r_amt,
            )
        )

    # 8 张供应商对账单 SupplierStatement
    stmt_specs = (
        ("xingyao", Decimal("90000.0000"), "confirmed", None),
        ("acoustics", Decimal("142800.0000"), "confirmed", None),
        ("ganpower", Decimal("144900.0000"), "confirmed", None),
        ("peakgear", Decimal("89500.0000"), "disputed", "第 2 批帐篷防风绳配件短缺 6 套金额待核减"),
        ("nordicwood", Decimal("77600.0000"), "confirmed", None),
        ("youpin", Decimal("73300.0000"), "draft", None),
        ("texhome", Decimal("67700.0000"), "draft", None),
        ("lumitech", Decimal("98000.0000"), "confirmed", None),
    )
    for sup_k, bal_amt, st_val, dispute in stmt_specs:
        session.add(
            SupplierStatement(
                id=demo_uuid(f"supstmt.{sup_k}.{current_period}"),
                supplier_id=suppliers[sup_k].id,
                period=current_period,
                balance_amount=bal_amt,
                currency=suppliers[sup_k].currency,
                status=st_val,
                dispute_reason=dispute,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=4),
                updated_at=now - timedelta(hours=8),
            )
        )

    # 6 份询价单 Rfq + RfqQuote
    rfq_specs = (
        (
            "rfq1",
            "awarded",
            "not_applicable",
            ["xingyao", "pacsteel"],
            "xingyao",
            po_rows["po1"].id,
            [("INT-CUP-500", 1200)],
        ),
        (
            "rfq2",
            "quoted",
            "not_applicable",
            ["acoustics", "lumitech"],
            None,
            None,
            [("INT-EAR-PRO", 600), ("INT-WEBCAM-4K", 200)],
        ),
        (
            "rfq3",
            "quoted",
            "not_applicable",
            ["ganpower", "acoustics"],
            None,
            None,
            [("INT-GAN-100W", 800)],
        ),
        (
            "rfq4",
            "sent",
            "not_applicable",
            ["brewpro", "xingyao"],
            None,
            None,
            [("INT-KETTLE-600", 350)],
        ),
        ("rfq5", "draft", "not_sent", ["youpin", "texhome"], None, None, [("INT-SLING-6L", 400)]),
        (
            "rfq6",
            "awarded",
            "not_applicable",
            ["nordicwood", "lumitech"],
            "nordicwood",
            po_rows["po10"].id,
            [("INT-RISER-WAL", 250)],
        ),
    )
    for idx, (r_key, r_st, r_deliv, sup_keys, win_k, win_po, r_lines) in enumerate(rfq_specs):
        rfq_id = demo_uuid(f"rfq.{r_key}")
        session.add(
            Rfq(
                id=rfq_id,
                status=r_st,
                delivery=r_deliv,
                due_at=today_date + timedelta(days=5 + idx * 2),
                supplier_ids_json=[str(suppliers[sk].id) for sk in sup_keys],
                awarded_supplier_id=suppliers[win_k].id if win_k is not None else None,
                awarded_po_id=win_po,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=10 - idx),
                updated_at=now - timedelta(days=1),
            )
        )
        for line_no, (sku_c, qty) in enumerate(r_lines, start=1):
            session.add(
                RfqLine(
                    id=demo_uuid(f"rfqline.{r_key}.{line_no}"),
                    rfq_id=rfq_id,
                    line_no=line_no,
                    internal_sku=sku_c,
                    qty=qty,
                )
            )
        if r_st in ("quoted", "awarded"):
            for s_pos, sk in enumerate(sup_keys):
                q_lines = [
                    {
                        "internalSku": sku_c,
                        "qty": qty,
                        "unitPrice": str(45 + s_pos * 3),
                    }
                    for sku_c, qty in r_lines
                ]
                session.add(
                    RfqQuote(
                        id=demo_uuid(f"rfqquote.{r_key}.{sk}"),
                        rfq_id=rfq_id,
                        supplier_id=suppliers[sk].id,
                        currency=suppliers[sk].currency,
                        lines_json=q_lines,
                        updated_at=now - timedelta(days=2),
                    )
                )

    # 4 份智能补货计划 ReplenishmentPlan + 28 条计划明细
    plan_skus = (
        ("INT-CUP-500", "fba_ont8", 480, 145, 500, 0),
        ("INT-EAR-PRO", "fba_ont8", 260, 580, 200, 280),
        ("INT-LAMP-02", "fba_ont8", 220, 340, 180, 0),
        ("INT-GAN-100W", "fba_abe8", 350, 96, 300, 0),
        ("INT-PET-FEED4L", "fba_ont8", 280, 65, 250, 0),
        ("INT-THERM-1L", "fba_fra3", 190, 275, 160, 300),
        ("INT-BOT-750", "fba_fra3", 210, 380, 150, 0),
    )
    wh_ids_list = [str(warehouses[k].id) for k in ("fba_ont8", "fba_abe8", "fba_fra3", "la_os")]
    for p_idx in range(4):
        p_status = "ready" if p_idx == 0 else "superseded"
        p_id = demo_uuid(f"replplan.{p_idx + 1}")
        session.add(
            ReplenishmentPlan(
                id=p_id,
                horizon_days=30 if p_idx % 2 == 0 else 45,
                warehouse_ids_json=wh_ids_list,
                status=p_status,
                input_hash=f"seed-plan-hash-{p_idx + 1:02d}",
                job_id=None,
                created_by=admin_id,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=p_idx * 7),
                updated_at=now - timedelta(days=p_idx * 7),
            )
        )
        for l_idx, (sku_c, wh_k, sug_qty, avail, in_tr, open_po) in enumerate(plan_skus):
            session.add(
                ReplenishmentPlanLine(
                    id=demo_uuid(f"replline.{p_idx + 1}.{l_idx + 1}"),
                    plan_id=p_id,
                    warehouse_id=warehouses[wh_k].id,
                    internal_sku=sku_c,
                    daily_scaled=(12 + l_idx * 3) * 100,
                    safety_days=15,
                    lead_time_days=22,
                    available=avail,
                    in_transit_qty=in_tr,
                    open_po_qty=open_po,
                    safety_stock=220,
                    demand_factor_id=df_ids[l_idx % len(df_ids)],
                    multiplier="1.3500",
                    suggested_qty=sug_qty,
                    rounded_qty=((sug_qty + 49) // 50) * 50,
                    frozen=(l_idx == 1),
                    converted_po_id=po_rows["po1"].id if (p_idx == 0 and l_idx == 0) else None,
                    version=1,
                    created_at=now - timedelta(days=p_idx * 7),
                    updated_at=now - timedelta(days=p_idx * 7),
                )
            )

    _ = sku_by_code
    session.flush()
    return {"suppliers": suppliers, "purchaseOrders": po_rows}


def seed_carriers_and_shipments(
    session: Session,
    *,
    warehouses: dict[str, Warehouse],
    now: datetime,
) -> dict[str, Any]:
    """播种 6 家承运商、12 张阶梯运价卡、12 票跨国头程运单、轨迹、费用与运费核对单."""
    carrier_specs = (
        ("matson", "美森快船物流 (CLX)", "active"),
        ("sinotrans", "中外运中欧空派专线", "active"),
        ("zim", "以星快船跨境专线 (ZEX)", "active"),
        ("dhl", "DHL Global Express 空运专递", "active"),
        ("crexpress", "渝新欧中欧铁路班列", "active"),
        ("4px", "递四方欧美海外仓联运", "inactive"),
    )
    carriers: dict[str, Carrier] = {}
    for c_key, c_name, c_st in carrier_specs:
        c_row = Carrier(
            id=demo_uuid(f"carrier.{c_key}"),
            name=c_name,
            status=c_st,
            provenance_json={"source": "realistic_seed"},
            version=1,
            created_at=now - timedelta(days=60),
            updated_at=now - timedelta(days=1),
        )
        session.add(c_row)
        carriers[c_key] = c_row
    session.flush()

    rate_specs = (
        (
            "matson",
            "volume",
            "CNY",
            "US-WEST-FBA",
            [
                {"minInclusive": 1, "maxExclusive": 15, "unitPrice": "1650.00"},
                {"minInclusive": 15, "maxExclusive": 999, "unitPrice": "1480.00"},
            ],
        ),
        (
            "matson",
            "chargeable_weight",
            "CNY",
            "US-EAST-FBA",
            [{"minInclusive": 100, "maxExclusive": 99999, "unitPrice": "14.50"}],
        ),
        (
            "sinotrans",
            "chargeable_weight",
            "CNY",
            "EU-DE-AIR",
            [
                {"minInclusive": 50, "maxExclusive": 500, "unitPrice": "42.00"},
                {"minInclusive": 500, "maxExclusive": 99999, "unitPrice": "37.50"},
            ],
        ),
        (
            "sinotrans",
            "actual_weight",
            "EUR",
            "EU-DE-EXPRESS",
            [{"minInclusive": 10, "maxExclusive": 9999, "unitPrice": "5.20"}],
        ),
        (
            "zim",
            "volume",
            "CNY",
            "US-LA-PORT",
            [{"minInclusive": 1, "maxExclusive": 999, "unitPrice": "1350.00"}],
        ),
        (
            "zim",
            "qty",
            "USD",
            "US-WEST-BOX",
            [{"minInclusive": 1, "maxExclusive": 500, "unitPrice": "18.00"}],
        ),
        (
            "dhl",
            "chargeable_weight",
            "USD",
            "US-AIR-PRIORITY",
            [{"minInclusive": 20, "maxExclusive": 9999, "unitPrice": "7.80"}],
        ),
        (
            "dhl",
            "chargeable_weight",
            "EUR",
            "DE-AIR-PRIORITY",
            [{"minInclusive": 20, "maxExclusive": 9999, "unitPrice": "7.20"}],
        ),
        (
            "crexpress",
            "volume",
            "CNY",
            "EU-DE-RAIL",
            [{"minInclusive": 1, "maxExclusive": 999, "unitPrice": "1120.00"}],
        ),
        (
            "crexpress",
            "actual_weight",
            "CNY",
            "EU-DE-RAIL-KG",
            [{"minInclusive": 100, "maxExclusive": 99999, "unitPrice": "11.50"}],
        ),
        (
            "matson",
            "chargeable_weight",
            "CNY",
            "US-LA-OVERSEAS",
            [{"minInclusive": 100, "maxExclusive": 99999, "unitPrice": "12.80"}],
        ),
        (
            "4px",
            "qty",
            "CNY",
            "GLOBAL-PARCEL",
            [{"minInclusive": 1, "maxExclusive": 999, "unitPrice": "55.00"}],
        ),
    )
    for idx, (c_key, basis, ccy, zone, bands) in enumerate(rate_specs):
        session.add(
            RateCard(
                id=demo_uuid(f"ratecard.{c_key}.{idx}"),
                carrier_id=carriers[c_key].id,
                charge_basis=basis,
                currency=ccy,
                zone=zone,
                bands_json=bands,
                provenance_json={"source": "realistic_seed"},
                version=1,
                created_at=now - timedelta(days=40),
                updated_at=now - timedelta(days=2),
            )
        )

    ship_specs: tuple[
        tuple[str, str, str, str, str, int, list[tuple[str, int, Decimal]], Decimal, Decimal, str],
        ...,
    ] = (
        (
            "ship1",
            "matson",
            "sz",
            "fba_ont8",
            "in_transit",
            5,
            [
                ("INT-CUP-500", 500, Decimal("19000.0000")),
                ("INT-MUG-300", 300, Decimal("9300.0000")),
            ],
            Decimal("11200.0000"),
            Decimal("11200.0000"),
            "matched",
        ),
        (
            "ship2",
            "sinotrans",
            "nb",
            "fba_fra3",
            "in_transit",
            3,
            [
                ("INT-THERM-1L", 300, Decimal("18000.0000")),
                ("INT-BOT-750", 240, Decimal("8160.0000")),
            ],
            Decimal("16400.0000"),
            Decimal("16950.0000"),
            "disputed",
        ),
        (
            "ship3",
            "dhl",
            "dg",
            "fba_ont8",
            "in_transit",
            2,
            [
                ("INT-EAR-PRO", 320, Decimal("42240.0000")),
                ("INT-WEBCAM-4K", 120, Decimal("20160.0000")),
            ],
            Decimal("18500.0000"),
            Decimal("18500.0000"),
            "matched",
        ),
        (
            "ship4",
            "zim",
            "sz",
            "la_os",
            "in_transit",
            9,
            [
                ("INT-LAMP-02", 400, Decimal("36800.0000")),
                ("INT-STAND-AL", 250, Decimal("16500.0000")),
            ],
            Decimal("13800.0000"),
            Decimal("13800.0000"),
            "open",
        ),
        (
            "ship5",
            "matson",
            "dg",
            "fba_abe8",
            "arrived",
            -3,
            [
                ("INT-GAN-100W", 600, Decimal("51600.0000")),
                ("INT-PB-20K", 300, Decimal("35400.0000")),
            ],
            Decimal("19600.0000"),
            Decimal("19600.0000"),
            "matched",
        ),
        (
            "ship6",
            "crexpress",
            "nb",
            "fba_fra3",
            "arrived",
            -6,
            [
                ("INT-GAN-65W", 500, Decimal("29000.0000")),
                ("INT-CABLE-2M", 1000, Decimal("16000.0000")),
            ],
            Decimal("14200.0000"),
            Decimal("14200.0000"),
            "matched",
        ),
        (
            "ship7",
            "matson",
            "sz",
            "fba_ont8",
            "closed",
            -18,
            [
                ("INT-HUB-7IN1", 650, Decimal("37050.0000")),
                ("INT-BAG-01", 400, Decimal("17600.0000")),
            ],
            Decimal("12900.0000"),
            Decimal("12900.0000"),
            "matched",
        ),
        (
            "ship8",
            "zim",
            "nb",
            "la_os",
            "closed",
            -22,
            [
                ("INT-TENT-2P", 150, Decimal("36750.0000")),
                ("INT-CHAIR-FLD", 260, Decimal("19760.0000")),
            ],
            Decimal("15800.0000"),
            Decimal("16400.0000"),
            "disputed",
        ),
        (
            "ship9",
            "sinotrans",
            "nb",
            "fba_fra3",
            "closed",
            -15,
            [
                ("INT-PAD-A5", 600, Decimal("13200.0000")),
                ("INT-PEN-PACK4", 400, Decimal("7200.0000")),
            ],
            Decimal("9400.0000"),
            Decimal("9400.0000"),
            "matched",
        ),
        (
            "ship10",
            "dhl",
            "sz",
            "fba_ont8",
            "planned",
            14,
            [
                ("INT-KETTLE-600", 250, Decimal("28000.0000")),
                ("INT-GRIND-PRO", 200, Decimal("18800.0000")),
            ],
            Decimal("17200.0000"),
            Decimal("17200.0000"),
            "open",
        ),
        (
            "ship11",
            "matson",
            "nb",
            "fba_ont8",
            "planned",
            16,
            [
                ("INT-PET-FEED4L", 350, Decimal("55300.0000")),
                ("INT-PET-FTN3L", 400, Decimal("29600.0000")),
            ],
            Decimal("21400.0000"),
            Decimal("21400.0000"),
            "open",
        ),
        (
            "ship12",
            "crexpress",
            "sz",
            "fba_fra3",
            "arrived",
            -2,
            [
                ("INT-PACK-35L", 280, Decimal("32200.0000")),
                ("INT-CUBE-SET6", 450, Decimal("16200.0000")),
            ],
            Decimal("13600.0000"),
            Decimal("13600.0000"),
            "matched",
        ),
    )
    shipments: dict[str, Shipment] = {}
    for idx, (
        sh_k,
        car_k,
        orig_k,
        dest_k,
        sh_st,
        eta_offset,
        _sh_lines,
        _exp_amt,
        _bill_amt,
        _chk_st,
    ) in enumerate(ship_specs):
        sh_id = demo_uuid(f"shipment.{sh_k}")
        sh_row = Shipment(
            id=sh_id,
            carrier_id=carriers[car_k].id,
            origin_warehouse_id=warehouses[orig_k].id,
            destination_warehouse_id=warehouses[dest_k].id,
            status=sh_st,
            eta=(now + timedelta(days=eta_offset)).date(),
            last_tracking_at=now - timedelta(hours=3 + idx),
            provenance_json={"source": "realistic_seed", "shipmentNo": f"SHP-2026-{idx + 101:03d}"},
            version=1,
            created_at=now - timedelta(days=20 - (idx % 12)),
            updated_at=now - timedelta(hours=2),
        )
        session.add(sh_row)
        shipments[sh_k] = sh_row
    session.flush()

    for (
        sh_k,
        _car_k,
        _orig_k,
        _dest_k,
        sh_st,
        _eta,
        sh_lines,
        exp_amt,
        bill_amt,
        chk_st,
    ) in ship_specs:
        sh_id = shipments[sh_k].id
        for l_no, (sku_c, qty, move_amt) in enumerate(sh_lines, start=1):
            session.add(
                ShipmentLine(
                    id=demo_uuid(f"shipmentline.{sh_k}.{l_no}"),
                    shipment_id=sh_id,
                    line_no=l_no,
                    internal_sku=sku_c,
                    qty=qty,
                    batch_id=None,
                    move_amount_minor=move_amt,
                )
            )
        freight_amt = (exp_amt * Decimal("0.72")).quantize(Decimal("0.0001"))
        duty_amt = (exp_amt * Decimal("0.18")).quantize(Decimal("0.0001"))
        customs_amt = (exp_amt - freight_amt - duty_amt).quantize(Decimal("0.0001"))
        for c_type, c_amt in (
            ("freight", freight_amt),
            ("duty", duty_amt),
            ("customs", customs_amt),
        ):
            session.add(
                ShipmentCharge(
                    id=demo_uuid(f"shipcharge.{sh_k}.{c_type}"),
                    shipment_id=sh_id,
                    charge_type=c_type,
                    amount_minor=c_amt,
                    currency="CNY",
                    fx_rate=Decimal("1.00000000"),
                    base_amount_minor=c_amt,
                    created_at=now - timedelta(days=4),
                )
            )
        # 追踪节点
        events = (
            ("departed", "深圳盐田港 / 宁波北仑港已完成装柜报关放行", 7),
            ("in_transit", "干线运输中（太平洋海运 / 欧亚航空干线正常推进）", 3),
            (
                "arrived" if sh_st in ("arrived", "closed") else "customs_clearance",
                "目的国港口清关查验中"
                if sh_st not in ("arrived", "closed")
                else "目的仓预约拆柜签收完毕",
                1,
            ),
        )
        for ev_idx, (ev_st, ev_loc, days_ago) in enumerate(events, start=1):
            session.add(
                TrackingEvent(
                    id=demo_uuid(f"track.{sh_k}.{ev_idx}"),
                    shipment_id=sh_id,
                    occurred_at=now - timedelta(days=days_ago, hours=ev_idx),
                    status=ev_st,
                    location=ev_loc,
                    tags_json=["准点"] if chk_st != "disputed" else ["费用待核"],
                    provenance_json={"source": "realistic_seed"},
                    version=1,
                    created_at=now - timedelta(days=days_ago),
                    updated_at=now - timedelta(days=days_ago),
                )
            )
        if sh_k in ("ship1", "ship2", "ship3", "ship4", "ship5", "ship6", "ship7", "ship8"):
            session.add(
                FreightCheck(
                    id=demo_uuid(f"fcheck.{sh_k}"),
                    shipment_id=sh_id,
                    expected_amount=exp_amt,
                    expected_currency="CNY",
                    billed_amount=bill_amt,
                    billed_currency="CNY",
                    status=chk_st,
                    resolution_note=(
                        "承运商账单含目的港额外超重操作费 550 元待核对凭证"
                        if chk_st == "disputed"
                        else "账单明细与报价卡核对一致"
                    ),
                    provenance_json={"source": "realistic_seed"},
                    version=1,
                    created_at=now - timedelta(days=2),
                    updated_at=now - timedelta(hours=6),
                )
            )

    session.flush()
    return {"carriers": carriers, "shipments": shipments}


def seed_crm_and_sales(
    session: Session,
    *,
    admin_id: UUID,
    stores_by_name: dict[str, Store],
    warehouses: dict[str, Warehouse],
    shipments: dict[str, Shipment],
    sku_by_code: dict[str, Sku],
    now: datetime,
) -> dict[str, Any]:
    """播种 15 家 CRM 客户全套漏斗工单评价 + 60+ 张销售订单、异常与退货单."""
    store_us = stores_by_name["amazon-us"]
    store_de = stores_by_name["amazon-de"]
    store_sh = stores_by_name["shopify-main"]
    store_amz2 = stores_by_name["Amazon.com"]
    store_de2 = stores_by_name["Amazon.de"]

    crm_specs = (
        (
            "pacific",
            "Pacific Outdoor Retail LLC",
            "enterprise",
            "US",
            "USD",
            "Emma Watson",
            "emma@pacific-outdoor.example.com",
        ),
        (
            "nordic_b2b",
            "Nordic Concept Store GmbH",
            "wholesale",
            "DE",
            "EUR",
            "Felix Brandt",
            "felix@nordic-concept.example.de",
        ),
        (
            "apex_gift",
            "Apex Corporate Gifting Co.",
            "enterprise",
            "US",
            "USD",
            "Daniel Park",
            "dpark@apexgifting.example.com",
        ),
        (
            "berlin_coffee",
            "Berlin Artisanal Coffee House",
            "wholesale",
            "DE",
            "EUR",
            "Clara Richter",
            "clara@berlincoffee.example.de",
        ),
        (
            "westcoast_tech",
            "WestCoast Tech Distributors",
            "distributor",
            "US",
            "USD",
            "Ryan Miller",
            "ryan@wctech.example.com",
        ),
        (
            "alps_camp",
            "Alps Trail Outfitters AG",
            "wholesale",
            "DE",
            "EUR",
            "Stefan Meier",
            "s.meier@alpscamp.example.de",
        ),
        (
            "paws_club",
            "Happy Paws Pet Supply Inc.",
            "enterprise",
            "US",
            "USD",
            "Rachel Green",
            "rachel@happypaws.example.com",
        ),
        (
            "studio_nord",
            "Studio Nord Interior Design",
            "retail",
            "DE",
            "EUR",
            "Johanna Wolf",
            "j.wolf@studionord.example.de",
        ),
        (
            "bayarea_gift",
            "BayArea Startup Swag Studio",
            "enterprise",
            "US",
            "USD",
            "Kevin Zhao",
            "kevin@bayareaswag.example.com",
        ),
        (
            "munich_gear",
            "Munich Urban Mobility GmbH",
            "distributor",
            "DE",
            "EUR",
            "Tobias Bauer",
            "tobias@munichgear.example.de",
        ),
        (
            "summit_camp",
            "Summit Peak Sporting Goods",
            "wholesale",
            "US",
            "USD",
            "Hannah Scott",
            "hscott@summitpeak.example.com",
        ),
        (
            "roast_lab",
            "RoastLab Specialty Imports",
            "distributor",
            "US",
            "USD",
            "Lucas Bennett",
            "lucas@roastlab.example.com",
        ),
        (
            "hamburg_living",
            "Hamburg Smart Living GmbH",
            "retail",
            "DE",
            "EUR",
            "Miriam Hoffmann",
            "miriam@hamburgliving.example.de",
        ),
        (
            "k9_supply",
            "K9 Wellness Distribution LLC",
            "wholesale",
            "US",
            "USD",
            "Derek Carter",
            "derek@k9wellness.example.com",
        ),
        (
            "legacy_partner",
            "旧渠道暂缓合作贸易商",
            "retail",
            "US",
            "USD",
            "Mark Hall",
            "mark@legacytrade.example.com",
        ),
    )
    customers: dict[str, CrmCustomer] = {}
    for idx, (key, cname, ckind, country, curr, _ct_name, email) in enumerate(crm_specs):
        c_row = CrmCustomer(
            id=demo_uuid(f"crm.{key}"),
            name=cname,
            kind=ckind,
            country=country,
            currency=curr,
            owner_user_id=admin_id,
            website=f"https://{key.replace('_', '-')}.example.com",
            email=email,
            phone=f"+1-415-555-{190 + idx:04d}"
            if country == "US"
            else f"+49-30-555-{210 + idx:04d}",
            note="核心出海 B2B 渠道合作伙伴",
            tags_json=["重点客户", country] if idx < 6 else [country],
            status="inactive" if key == "legacy_partner" else "active",
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=45 - idx),
            updated_at=now - timedelta(days=1),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(c_row)
        customers[key] = c_row
    session.flush()

    # 20 位联系人
    for idx, (key, _cname, _ckind, country, _curr, ct_name, email) in enumerate(crm_specs):
        session.add(
            CrmContact(
                id=demo_uuid(f"crm_contact.{key}"),
                customer_id=customers[key].id,
                name=ct_name,
                title="采购总监" if idx % 2 == 0 else "供应链经理",
                phone=f"+1-415-555-{190 + idx:04d}"
                if country == "US"
                else f"+49-30-555-{210 + idx:04d}",
                email=email,
                is_primary=True,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=30),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )
    extra_contacts = (
        ("pacific", "Olivia Vance", "财务结算专员", "olivia@pacific-outdoor.example.com"),
        ("nordic_b2b", "Lukas Weber", "仓配协调主管", "l.weber@nordic-concept.example.de"),
        ("apex_gift", "Grace Kim", "品牌礼品选品总监", "gkim@apexgifting.example.com"),
        ("paws_club", "Tyler Reed", "质检专员", "treed@happypaws.example.com"),
        ("westcoast_tech", "Megan Ross", "区域采购经理", "mross@wctech.example.com"),
    )
    for idx, (ck, name, title, email) in enumerate(extra_contacts):
        session.add(
            CrmContact(
                id=demo_uuid(f"crm_contact.extra.{ck}.{idx}"),
                customer_id=customers[ck].id,
                name=name,
                title=title,
                phone=f"+1-415-555-88{idx:02d}",
                email=email,
                is_primary=False,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=20),
                updated_at=now - timedelta(days=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    # 12 条线索 CrmLead
    lead_specs = (
        ("李思远", "星辰北美分销集团", "qualified", "exhibition", "pacific"),
        ("Andreas Schulz", "Frankfurt Gear Haus", "qualified", "linkedin", "nordic_b2b"),
        ("Samantha Cole", "Seattle Gift Box Co.", "new", "website", None),
        ("Matteo Rossi", "Milano Lifestyle Lab", "new", "referral", None),
        ("Jason Brooks", "Denver Trail Mart", "converted", "exhibition", "summit_camp"),
        ("Sophie Dubois", "Lyon Home Studio", "qualified", "website", None),
        ("Victor Lin", "Bay Tech Co.", "lost", "cold_email", None),
        ("Nora Weber", "Stuttgart Pet Boutique", "new", "website", None),
        ("Ethan Brooks", "Austin Workspace Labs", "qualified", "exhibition", None),
        ("Chloe Adams", "Portland Coffee Collective", "converted", "referral", "roast_lab"),
        ("David Becker", "Cologne Outdoor Supply", "new", "linkedin", None),
        ("Laura White", "Chicago Promo Group", "qualified", "website", None),
    )
    lead_ids: list[UUID] = []
    for idx, (l_name, company, stage, src, cust_k) in enumerate(lead_specs):
        l_id = demo_uuid(f"crm_lead.{idx + 1}")
        lead_ids.append(l_id)
        session.add(
            CrmLead(
                id=l_id,
                name=l_name,
                company=company,
                email=f"lead{idx + 1}@example.com",
                phone=f"+1-650-555-{300 + idx:04d}",
                source=src,
                owner_user_id=admin_id,
                stage=stage,
                customer_id=customers[cust_k].id if cust_k is not None else None,
                contact_id=None,
                opportunity_id=None,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=18 - idx),
                updated_at=now - timedelta(hours=6),
                provenance_json={"source": "realistic_seed"},
            )
        )

    # 12 个商机 CrmOpportunity(先创建以便订单引用)
    opp_specs = (
        (
            "pacific",
            store_us,
            "2026 Q4 保温杯联名企业定制批次",
            Decimal("18500.0000"),
            "USD",
            "INT-CUP-500",
            600,
            "won",
        ),
        (
            "nordic_b2b",
            store_de,
            "德国北欧家居陈列桌灯与笔记本支架季单",
            Decimal("14200.0000"),
            "EUR",
            "INT-STAND-AL",
            350,
            "negotiating",
        ),
        (
            "apex_gift",
            store_sh,
            "科技峰会 VIP 降噪耳机伴手礼团购",
            Decimal("24000.0000"),
            "USD",
            "INT-EAR-PRO",
            300,
            "proposal",
        ),
        (
            "berlin_coffee",
            store_de,
            "柏林精品咖啡连锁门店温控壶供货",
            Decimal("9800.0000"),
            "EUR",
            "INT-KETTLE-600",
            160,
            "won",
        ),
        (
            "westcoast_tech",
            store_us,
            "美西企业 IT 采购雷电四扩展坞试单",
            Decimal("15600.0000"),
            "USD",
            "INT-HUB-7IN1",
            400,
            "open",
        ),
        (
            "alps_camp",
            store_de,
            "阿尔卑斯山野俱乐部双人帐篷冬令营单",
            Decimal("22800.0000"),
            "EUR",
            "INT-TENT-2P",
            180,
            "negotiating",
        ),
        (
            "paws_club",
            store_us,
            "北美萌宠连锁店智能喂水器季度补货",
            Decimal("19400.0000"),
            "USD",
            "INT-PET-FEED4L",
            220,
            "proposal",
        ),
        (
            "bayarea_gift",
            store_sh,
            "湾区初创团队迎新办公礼盒采购",
            Decimal("8400.0000"),
            "USD",
            "INT-LAMP-02",
            150,
            "won",
        ),
        (
            "munich_gear",
            store_de2,
            "慕尼黑都市骑行防水胸包首批铺货",
            Decimal("7600.0000"),
            "EUR",
            "INT-SLING-6L",
            180,
            "open",
        ),
        (
            "summit_camp",
            store_amz2,
            "登山杖与折叠月亮椅联合推广单",
            Decimal("12400.0000"),
            "USD",
            "INT-POLE-CF",
            240,
            "won",
        ),
        (
            "roast_lab",
            store_us,
            "手摇磨豆机渠道试用包",
            Decimal("6500.0000"),
            "USD",
            "INT-GRIND-PRO",
            110,
            "negotiating",
        ),
        (
            "legacy_partner",
            store_us,
            "低价促销尾货清仓试探",
            Decimal("4200.0000"),
            "USD",
            "INT-BAG-01",
            120,
            "lost",
        ),
    )
    opportunities: list[CrmOpportunity] = []
    for idx, (ck, st_row, o_name, amt, ccy, sku_c, qty, stage) in enumerate(opp_specs):
        opp_row = CrmOpportunity(
            id=demo_uuid(f"crm_opp.{idx + 1}"),
            customer_id=customers[ck].id,
            lead_id=lead_ids[idx % len(lead_ids)],
            store_id=st_row.id,
            name=o_name,
            expected_amount=amt,
            currency=ccy,
            internal_sku=sku_c,
            qty=qty,
            stage=stage,
            lose_reason="客户目标账期超出风控 60 天上限" if stage == "lost" else None,
            sales_order_id=None,
            owner_user_id=admin_id,
            version=1,
            created_by=admin_id,
            created_at=now - timedelta(days=20 - idx),
            updated_at=now - timedelta(hours=5),
            provenance_json={"source": "realistic_seed"},
        )
        session.add(opp_row)
        opportunities.append(opp_row)
    session.flush()

    # 4 个核心锚点订单 + 60 个新企业级跨 5 店铺销售订单
    anchor_orders: tuple[tuple[Any, ...], ...] = (
        (
            "SO-US-2026-9901",
            store_us,
            "fba_ont8",
            "pending",
            "FBA",
            "USD",
            Decimal("0.0000"),
            "Liam Carter",
            "liam.carter@example.com",
            1,
            "INT-CUP-500",
            4,
            Decimal("29.9000"),
            "ADDRESS_INVALID",
            ["需人工核对街道门牌"],
            "收件人美国加州地址缺少公寓单元号，承运商暂挂起派送",
            None,
            None,
            None,
        ),
        (
            "SO-US-2026-9902",
            store_us,
            "fba_ont8",
            "partially_refunded",
            "FBA",
            "USD",
            Decimal("20.0000"),
            "Sophia Bennett",
            "sophia.b@example.com",
            2,
            "INT-EAR-PRO",
            1,
            Decimal("79.9000"),
            "HIGH_REFUND_RISK",
            ["部分赔付", "高客单待复核"],
            "买家反馈充电盒指示灯异常申请部分补偿，需运营复核",
            None,
            None,
            None,
        ),
        (
            "SO-DE-2026-8801",
            store_de,
            "fba_fra3",
            "shipped",
            "FBA",
            "EUR",
            Decimal("0.0000"),
            "Lukas Weber",
            "lukas.weber@example.de",
            3,
            "INT-BOT-750",
            3,
            Decimal("22.9000"),
            "CARRIER_DELAY",
            ["清关延迟"],
            "法兰克福海关例行查验滞留超 72 小时，尚未更新妥投",
            None,
            None,
            shipments["ship2"].id,
        ),
        (
            "SO-SH-2026-7701",
            store_sh,
            "la_os",
            "pending",
            "Merchant",
            "USD",
            Decimal("0.0000"),
            "Noah Brooks",
            "noah.brooks@example.com",
            4,
            "INT-TEE-M",
            5,
            Decimal("28.0000"),
            "STOCK_SHORTAGE",
            ["指定仓待调拨"],
            "独立站急单需从洛杉矶仓优先锁定 5 件库存发运",
            customers["pacific"].id,
            opportunities[0].id,
            None,
        ),
    )

    store_cycle = (
        (store_us, "fba_ont8", "FBA", "USD"),
        (store_de, "fba_fra3", "FBA", "EUR"),
        (store_sh, "la_os", "Merchant", "USD"),
        (store_amz2, "fba_abe8", "FBA", "USD"),
        (store_de2, "fba_fra3", "FBA", "EUR"),
    )
    status_cycle = (
        "shipped",
        "shipped",
        "shipped",
        "paid",
        "pending",
        "shipped",
        "partially_refunded",
        "refunded",
        "cancelled",
    )
    buyer_names = (
        "Olivia Reed",
        "Ethan Ward",
        "Ava Foster",
        "Mason Hayes",
        "Chloe Myers",
        "Hannah Klein",
        "Jonas Becker",
        "Grace Collins",
        "Benjamin Gray",
        "Mia Jenkins",
        "Alexander Hughes",
        "Charlotte Price",
        "Sebastian Neumann",
        "Amelia Brooks",
        "Julian Ross",
    )
    sku_keys = [k for k in sorted(sku_by_code.keys()) if k != "INT-COST-GAP"]
    exc_templates = (
        ("ADDRESS_INVALID", ["地址待校验"], "美国邮政系统返回邮政编码与街道不匹配，待人工确认"),
        ("CARRIER_DELAY", ["清关查验"], "目的国清关查验超过 48 小时，已联系货代跟进"),
        ("HIGH_REFUND_RISK", ["高客单风控"], "同买家近期退货率偏高，发货前需客服二次核实"),
        ("STOCK_SHORTAGE", ["缺货待补"], "指定 FBA 分区仓库存不足，建议跨仓就近调拨发运"),
        ("CUSTOMS_HOLD", ["税号缺失"], "欧洲商业发票缺少收件人 VAT 编号等待补充"),
        ("PAYMENT_PENDING", ["平台风控"], "Shopify Pay 资金风控复核中暂缓打单发货"),
        ("TRACKING_MISSING", ["回传失败"], "承运商揽收后 24 小时未回传有效追踪单号"),
        ("ADDRESS_INVALID", ["门牌补充"], "买家来信变更收件地址，已重新校验通过并解锁"),
    )

    generated_orders: list[tuple[Any, ...]] = list(anchor_orders)
    for i in range(60):
        st_row, wh_k, fulf, ccy = store_cycle[i % len(store_cycle)]
        prefix = (
            "SO-US"
            if ccy == "USD" and st_row.platform == "amazon"
            else ("SO-DE" if ccy == "EUR" else "SO-SH")
        )
        o_no = f"{prefix}-2026-{9910 + i:04d}"
        o_status = status_cycle[i % len(status_cycle)]
        b_name = buyer_names[i % len(buyer_names)]
        b_email = f"{b_name.lower().replace(' ', '.')}{i + 1}@example.com"
        sku_c = sku_keys[i % len(sku_keys)]
        qty = 1 + (i % 5)
        u_price = Decimal(str(24 + ((i * 7) % 75))) + Decimal(".9000")
        ref_amt = (
            (u_price * Decimal("0.5")).quantize(Decimal("0.0001"))
            if o_status == "partially_refunded"
            else (u_price if o_status == "refunded" else Decimal("0.0000"))
        )

        exc_kind = ""
        exc_tags: list[str] = []
        exc_note = ""
        if 4 <= i < 12:
            exc_kind, exc_tags, exc_note = exc_templates[i - 4]

        cust_id = customers[crm_specs[i % 10][0]].id if i % 4 == 0 else None
        opp_id = opportunities[i % len(opportunities)].id if i % 6 == 0 else None
        ship_id = (
            shipments["ship1"].id if i % 5 == 0 else (shipments["ship2"].id if i % 5 == 1 else None)
        )

        generated_orders.append(
            (
                o_no,
                st_row,
                wh_k,
                o_status,
                fulf,
                ccy,
                ref_amt,
                b_name,
                b_email,
                1 + (i % 25),
                sku_c,
                qty,
                u_price,
                exc_kind,
                exc_tags,
                exc_note,
                cust_id,
                opp_id,
                ship_id,
            )
        )

    order_rows: dict[str, SalesOrder] = {}
    for spec in generated_orders:
        (
            order_no,
            store_row,
            wh_key,
            status,
            fulfillment,
            currency,
            refund_amt,
            buyer_name,
            buyer_email,
            days_ago,
            internal_sku,
            qty,
            unit_price,
            _exc_kind,
            _exc_tags,
            _exc_note,
            cust_id,
            opp_id,
            ship_id,
        ) = spec
        ordered_at = now - timedelta(days=days_ago, hours=3)
        shipped_at = (
            (ordered_at + timedelta(hours=14))
            if status in ("shipped", "partially_refunded", "refunded")
            else None
        )
        order_id = demo_uuid(f"order.{order_no}")
        o_row = SalesOrder(
            id=order_id,
            store_id=store_row.id,
            order_no=order_no,
            ordered_at=ordered_at,
            status=status,
            fulfillment=fulfillment,
            warehouse_id=warehouses[wh_key].id,
            tracking_no=f"TRK-{order_no[-6:]}" if shipped_at is not None else None,
            shipped_at=shipped_at,
            refund_amount_minor=refund_amt,
            currency=currency,
            customer_id=cust_id,
            opportunity_id=opp_id,
            shipment_id=ship_id,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            provenance_json={"source": "realistic_seed"},
            version=1,
            created_at=ordered_at,
            updated_at=now - timedelta(hours=1),
        )
        session.add(o_row)
        order_rows[order_no] = o_row
    session.flush()

    exc_counter = 0
    for spec in generated_orders:
        (
            order_no,
            store_row,
            wh_key,
            _status,
            _fulfillment,
            currency,
            _refund_amt,
            _buyer_name,
            _buyer_email,
            days_ago,
            internal_sku,
            qty,
            unit_price,
            exc_kind,
            exc_tags,
            exc_note,
            _cust_id,
            _opp_id,
            _ship_id,
        ) = spec
        ordered_at = now - timedelta(days=days_ago, hours=3)
        o_row = order_rows[order_no]
        sku_title = (
            sku_by_code[internal_sku].title
            if internal_sku in sku_by_code and sku_by_code[internal_sku].title
            else internal_sku
        )
        session.add(
            SalesOrderLine(
                id=demo_uuid(f"orderline.{order_no}.1"),
                order_id=o_row.id,
                line_no=1,
                internal_sku=internal_sku,
                title=sku_title or internal_sku,
                qty=qty,
                unit_price_amount=unit_price,
                currency=currency,
            )
        )
        if exc_kind:
            exc_status = "resolved" if exc_counter >= 9 else "open"
            exc_counter += 1
            session.add(
                OrderException(
                    id=demo_uuid(f"order_exc.{order_no}"),
                    order_id=o_row.id,
                    store_id=store_row.id,
                    warehouse_id=warehouses[wh_key].id,
                    kind=exc_kind,
                    status=exc_status,
                    tags_json=list(exc_tags),
                    resolution_note=exc_note,
                    version=1,
                    created_at=ordered_at + timedelta(hours=6),
                    updated_at=now - timedelta(hours=2),
                )
            )
    session.flush()

    # 10 张销售退货单 SalesReturn + 明细
    all_order_list = list(order_rows.values())
    return_specs: tuple[tuple[int, str, str | None, str, str, int], ...] = (
        (-1, "disposed", "restock", "fba_ont8", "INT-EAR-PRO", 1),
        (5, "received", None, "la_os", "INT-CUP-500", 1),
        (10, "disposed", "restock", "de_ret", "INT-THERM-1L", 1),
        (15, "disposed", "scrap", "la_os", "INT-MUG-300", 1),
        (20, "received", None, "fba_ont8", "INT-BAG-01", 1),
        (25, "disposed", "restock", "de_ret", "INT-BOT-750", 2),
        (30, "disposed", "vendor", "la_os", "INT-KETTLE-600", 1),
        (35, "received", None, "fba_abe8", "INT-GAN-100W", 1),
        (40, "disposed", "restock", "de_ret", "INT-PAD-A5", 2),
        (45, "received", None, "la_os", "INT-STAND-AL", 1),
    )
    for idx, (ord_idx, sr_st, disp, wh_k, sku_c, r_qty) in enumerate(return_specs):
        o_row = order_rows["SO-US-2026-9902"] if ord_idx < 0 else all_order_list[ord_idx]
        sr_id = demo_uuid(f"sales_return.{o_row.order_no}")
        session.add(
            SalesReturn(
                id=sr_id,
                order_id=o_row.id,
                store_id=o_row.store_id,
                warehouse_id=warehouses[wh_k].id,
                status=sr_st,
                disposition=disp,
                disposed_at=(now - timedelta(days=idx)) if disp is not None else None,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=idx + 1),
                updated_at=now - timedelta(hours=3),
            )
        )
        session.add(
            SalesReturnLine(
                id=demo_uuid(f"sales_return_line.{o_row.order_no}.1"),
                return_id=sr_id,
                line_no=1,
                internal_sku=sku_c,
                qty=r_qty,
            )
        )

    # 18 条跟进记录 CrmActivity、10 张工单 CrmTicket、12 条评价 CrmCustomerReview
    act_kinds = ("call", "email", "meeting")
    for idx in range(18):
        ck = crm_specs[idx % len(crm_specs)][0]
        session.add(
            CrmActivity(
                id=demo_uuid(f"crm_act.{idx + 1}"),
                customer_id=customers[ck].id,
                lead_id=lead_ids[idx % len(lead_ids)],
                opportunity_id=opportunities[idx % len(opportunities)].id,
                kind=act_kinds[idx % 3],
                subject=f"跟进 {customers[ck].name} 季节备货报价与交付周期确认 #{idx + 1}",
                scheduled_at=now + timedelta(days=(idx % 7) - 3),
                owner_user_id=admin_id,
                status="completed" if idx < 10 else "planned",
                note="已同步最新阶梯报价及交期承诺，客户预计本周末确认订单。",
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=10),
                updated_at=now - timedelta(hours=2),
                provenance_json={"source": "realistic_seed"},
            )
        )

    ticket_specs: tuple[tuple[str, str | None, str, str, str, str], ...] = (
        (
            "pacific",
            "SO-US-2026-9901",
            "美西批量订单地址补正与重新派送",
            "shipping",
            "high",
            "open",
        ),
        (
            "nordic_b2b",
            "SO-DE-2026-8801",
            "德国站清关延误商业发票核补",
            "customs",
            "urgent",
            "in_progress",
        ),
        (
            "apex_gift",
            "SO-US-2026-9902",
            "降噪耳机充电盒指示灯异常赔付处理",
            "after_sales",
            "high",
            "open",
        ),
        (
            "berlin_coffee",
            None,
            "手冲咖啡壶欧规插头合规认证资料",
            "compliance",
            "medium",
            "resolved",
        ),
        (
            "westcoast_tech",
            None,
            "雷电四扩展坞 100W PD 供电协议测试报告",
            "technical",
            "low",
            "closed",
        ),
        (
            "paws_club",
            None,
            "智能喂食器手机 App 配网指南多语言包",
            "after_sales",
            "medium",
            "in_progress",
        ),
        ("alps_camp", None, "露营帐篷备用铝杆售后配件补发", "after_sales", "medium", "resolved"),
        (
            "bayarea_gift",
            "SO-SH-2026-7701",
            "洛杉矶海外仓优先锁库发货申请",
            "shipping",
            "high",
            "open",
        ),
        ("munich_gear", None, "防水胸包水洗标德文成分标识复核", "compliance", "low", "closed"),
        ("summit_camp", None, "户外炉头运输危险品合规鉴定单提供", "shipping", "medium", "resolved"),
    )
    for idx, (ck, t_o_no, subj, cat, prio, t_st) in enumerate(ticket_specs):
        session.add(
            CrmTicket(
                id=demo_uuid(f"crm_ticket.{idx + 1}"),
                customer_id=customers[ck].id,
                sales_order_id=order_rows[t_o_no].id if t_o_no is not None else None,
                subject=subj,
                category=cat,
                priority=prio,
                status=t_st,
                replies_json=[
                    {
                        "authorUserId": str(admin_id),
                        "body": "已接单并指派对应海外仓与品控专员核查处理。",
                        "at": (now - timedelta(hours=5)).isoformat(),
                    }
                ],
                assignee_user_id=admin_id,
                version=1,
                created_by=admin_id,
                created_at=now - timedelta(days=6 - (idx % 5)),
                updated_at=now - timedelta(hours=1),
                provenance_json={"source": "realistic_seed"},
            )
        )

    all_listings = list(session.scalars(select(Listing)))
    review_titles = (
        (
            5,
            "保温效果极佳，极简磨砂质感超出预期",
            "连续装冰水 18 小时依然冰凉，密封圈严密完全不漏水，办公室和车载杯架都能放。",
        ),
        (
            5,
            "降噪深度出色，通勤地铁几乎静音",
            "佩戴轻盈不胀耳，连接 Mac 和手机双设备切换非常顺滑。",
        ),
        (4, "桌面屏幕挂灯不反光，旋钮很顺手", "光线柔和不刺眼，如果充电线再长半米就更完美了。"),
        (
            5,
            "七合一扩展坞散热好且 4K60Hz 很稳",
            "铝合金外壳质感高级，接双屏和千兆网线长时间工作不断联。",
        ),
        (3, "户外焖烧壶保温可以，但物流比预计慢两天", "产品做工扎实，希望德国站清关派送能更准时。"),
        (5, "智能喂食器远程投喂太实用了", "出差三天猫咪按时吃饭，摄像头夜视清晰，粮桶密封防潮。"),
    )
    for idx in range(12):
        l_row = all_listings[idx % len(all_listings)]
        rating, r_title, r_body = review_titles[idx % len(review_titles)]
        session.add(
            CrmCustomerReview(
                id=demo_uuid(f"crm_review.{idx + 1}"),
                store_id=l_row.store_id,
                listing_id=l_row.id,
                internal_sku=sku_keys[idx % len(sku_keys)],
                source="amazon" if idx % 3 != 2 else "shopify",
                author=buyer_names[idx % len(buyer_names)],
                rating=rating,
                title=r_title,
                content=r_body,
                status="published" if idx != 9 else "hidden",
                reviewed_at=now - timedelta(days=idx + 1),
                version=1,
                created_at=now - timedelta(days=idx + 1),
                updated_at=now - timedelta(hours=4),
                provenance_json={"source": "realistic_seed"},
            )
        )

    session.flush()
    return {"customers": customers, "orders": order_rows, "opportunities": opportunities}


__all__ = [
    "seed_carriers_and_shipments",
    "seed_crm_and_sales",
    "seed_procurement_and_replenishment",
]
