"""P2 跨模块端到端闭环集成测试: 补货需求因子 -> 采购收退评分对账 -> 问题转交与通知."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    CleansingIssue,
    CleansingIssueTransfer,
    IamPermissionOverride,
    ImportBatch,
    InventoryAlert,
    Notification,
    NotifyChannel,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReturn,
    RawRow,
    SalesOrder,
    SalesOrderLine,
    Sku,
    StockBalance,
    StockMovement,
    Store,
    Supplier,
    SupplierScore,
    SupplierStatement,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Voucher,
    Warehouse,
    WorkflowRule,
)
from crosserp.db.session import sqlite_file_url
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import Principal
from crosserp.web.app import create_app

_TEST_PASSWORD = "P2-flow-password-123"


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...],
    permissions: tuple[str, ...] = (),
    store_ids: list[UUID] | None = None,
    warehouse_ids: list[UUID] | None = None,
    granter_id: UUID | None = None,
) -> Principal:
    """创建测试用户并落库角色、显式权限覆写与店铺/仓库数据范围."""
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password=_TEST_PASSWORD)
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for perm in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="p2 end-to-end flow integration test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        if store_ids is not None:
            for store_id in store_ids:
                session.add(
                    UserStoreGrant(
                        user_id=user.id,
                        store_id=store_id,
                        granted_by=granter_id or user.id,
                        granted_at=now,
                    )
                )
        if warehouse_ids is not None:
            for warehouse_id in warehouse_ids:
                session.add(
                    UserWarehouseGrant(
                        user_id=user.id,
                        warehouse_id=warehouse_id,
                        granted_by=granter_id or user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str) -> str:
    """通过真实登录端点建立 Cookie 会话并返回 CSRF Token."""
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": _TEST_PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def test_p2_replenish_procurement_notification_end_to_end_flow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 P2 补货 → 采购 → 收退/评分/对账 → 问题转交/渠道测试/已读闭环端到端协同."""
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path / "files"))
    db_url = sqlite_file_url(tmp_path / "p2_e2e_flow.db")
    app = create_app(db_url)
    engine = app.state.database_engine
    now = datetime.now(UTC)
    today_utc = now.date()
    beijing_period = now.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m")

    try:
        # 1. 初始化基础主数据、在途仓、店铺、SKU、供应商及历史参考单价订单
        with Session(engine, expire_on_commit=False) as session, session.begin():
            wh_transit = session.get(Warehouse, TRANSIT_WAREHOUSE_ID)
            if wh_transit is None:
                wh_transit = Warehouse(
                    id=TRANSIT_WAREHOUSE_ID,
                    name="系统在途仓",
                    kind="transit",
                    country="CN",
                    owner=None,
                    status="active",
                    version=1,
                    created_by=None,
                    created_at=now,
                    updated_at=now,
                )
                session.add(wh_transit)

            wh_a = Warehouse(
                id=uuid4(),
                name="华南闭环主仓",
                kind="domestic",
                country="CN",
                owner=None,
                status="active",
                version=1,
                created_by=None,
                created_at=now,
                updated_at=now,
            )
            store_a = Store(
                id=uuid4(),
                name="北美闭环旗舰店",
                platform="amazon",
                marketplace="US",
                currency="USD",
                legal_entity="CN-01",
            )
            sku_a = Sku(
                id=uuid4(),
                store_id=store_a.id,
                platform_sku="PLT-FLOW-A",
                internal_sku="SKU-FLOW-A",
                title="闭环主测商品A",
                active=True,
                created_at=now,
                updated_at=now,
            )
            sup_cny = Supplier(
                id=uuid4(),
                name="华南优选CNY供应商",
                currency="CNY",
                status="active",
                aliases_json=[],
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add_all([wh_a, store_a, sup_cny])
            session.flush()
            session.add(sku_a)

            # 近 2 日销量 14 件 -> dailyScaled=13933 -> safetyStock=20
            so = SalesOrder(
                id=uuid4(),
                store_id=store_a.id,
                order_no="SO-FLOW-001",
                ordered_at=now - timedelta(days=2),
                status="pending",
                fulfillment="Merchant",
                warehouse_id=wh_a.id,
                refund_amount_minor=Decimal("0.0000"),
                currency="USD",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(so)
            session.flush()
            session.add(
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so.id,
                    line_no=1,
                    internal_sku="SKU-FLOW-A",
                    title="闭环主测商品A",
                    qty=14,
                    currency="USD",
                )
            )

            # 期初可用库存 5 件 (< safetyStock=20), 触发 below_safety 预警且保留 18.5000 历史单价
            post_stock_movement(
                session,
                warehouse_id=wh_a.id,
                internal_sku="SKU-FLOW-A",
                batch_id=None,
                qty_delta=5,
                value_delta_minor=50_000,
                source_type="opening",
                source_id=uuid4(),
                posted_at=now - timedelta(days=5),
                currency="CNY",
                is_sellable=True,
            )

            hist_po = PurchaseOrder(
                id=uuid4(),
                supplier_id=sup_cny.id,
                warehouse_id=wh_a.id,
                currency="CNY",
                fx_rate=None,
                status="received",
                total_amount=Decimal("185.0000"),
                base_total_amount=Decimal("185.0000"),
                origin="human",
                from_plan_line_id=None,
                from_rfq_id=None,
                provenance_json={},
                version=1,
                created_at=now - timedelta(days=10),
                updated_at=now - timedelta(days=8),
            )
            session.add(hist_po)
            session.flush()
            session.add(
                PurchaseOrderLine(
                    id=uuid4(),
                    po_id=hist_po.id,
                    line_no=1,
                    internal_sku="SKU-FLOW-A",
                    qty=10,
                    received_qty=10,
                    returned_qty=0,
                    unit_price="18.5000",
                    expected_at=now - timedelta(days=8),
                    line_amount=Decimal("185.0000"),
                    base_line_amount=Decimal("185.0000"),
                )
            )

        # 2. 创建业务员、审批人、批次上传人并配置审批规则
        buyer_name = f"flow-buyer-{uuid4().hex[:8]}"
        approver_name = f"flow-approver-{uuid4().hex[:8]}"
        uploader_name = f"flow-uploader-{uuid4().hex[:8]}"

        buyer = _make_user(
            engine,
            buyer_name,
            roles=("store_operator", "warehouse_logistics"),
            permissions=(
                "material_request:read",
                "material_request:write",
                "material_request:create",
                "material_request:submit",
                "material_request:approve",
                "purchase_order:read",
                "purchase_order:create",
                "purchase_order:write",
                "purchase_order:submit",
                "purchase_receipt:read",
                "purchase_receipt:submit",
                "supplier:read",
                "supplier:create",
                "supplier:write",
                "supplier_scorecard:read",
                "supplier_scorecard:write",
                "stock_ledger:read",
                "integration:import",
                "notification:read",
                "approval:create",
            ),
            store_ids=[store_a.id],
            warehouse_ids=[wh_a.id],
        )
        approver = _make_user(
            engine,
            approver_name,
            roles=("owner_manager", "finance"),
            permissions=(
                "material_request:approve",
                "approval:approve",
                "approval:read",
                "notification:read",
                "notification:write",
                "notification:create",
            ),
        )
        uploader = _make_user(
            engine,
            uploader_name,
            roles=("owner_manager",),
            permissions=("notification:read",),
        )

        # 为采购单、采购退货单、供应商对账单配置审批人规则, 确保真实走完审批决策链
        with Session(engine, expire_on_commit=False) as session, session.begin():
            for approval_type in ("purchaseorder", "purchasereturn", "supplierstatement"):
                session.add(
                    WorkflowRule(
                        id=uuid4(),
                        approval_type=approval_type,
                        version=1,
                        steps_json=[{"kind": "specific_user", "userId": str(approver.user_id)}],
                        enabled=True,
                        updated_at=now,
                    )
                )

            # 预置一条归属 uploader 上传批次的清洗问题用于后续转交通知闭环
            batch = ImportBatch(
                id=uuid4(),
                connector_id="orders",
                connector_version="v1",
                file_name="flow-escalate.csv",
                file_sha256=uuid4().hex + "c" * 32,
                imported_at=now,
                row_count=1,
                status="cleansed",
                error_count=1,
                kind="order",
                mapping_rule_version="v1",
                created_by=uploader.user_id,
                received_at=now,
                landed_count=1,
                quarantined_count=1,
                counts_json={
                    "landed": 1,
                    "valid": 0,
                    "duplicate": 0,
                    "quarantined": 1,
                    "projected": 0,
                },
            )
            session.add(batch)
            session.flush()
            raw = RawRow(
                batch_id=batch.id,
                row_no=1,
                payload_json={"sku": "UNKNOWN-FLOW", "storeId": str(store_a.id)},
                sha256="c" * 64,
                received_at=now,
            )
            session.add(raw)
            session.flush()
            issue = CleansingIssue(
                id=uuid4(),
                batch_id=batch.id,
                raw_record_id=raw.id,
                row_no=1,
                kind="invalid",
                field="sku",
                message="平台 SKU 未映射",
                suggestion_json={"sku": "UNKNOWN-FLOW"},
                status="open",
                money_impact=False,
                created_at=now,
            )
            session.add(issue)
            batch_id = batch.id
            issue_id = issue.id

        with TestClient(app) as client:
            # --- 阶段 1: 需求因子提议与非本人批准 ---
            csrf_buyer = _login(client, buyer_name)
            df_resp = client.post(
                "/api/v1/inventory/replenishment/demand-factors",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-df-create-1",
                },
                json={
                    "scope": f"warehouse:{wh_a.id}",
                    "multiplier": "2.0",
                    "validFrom": (today_utc - timedelta(days=1)).isoformat(),
                    "validTo": (today_utc + timedelta(days=30)).isoformat(),
                },
            )
            assert df_resp.status_code == 201, df_resp.text
            df_id = df_resp.json()["id"]
            assert df_resp.json()["status"] == "draft"
            assert df_resp.json()["proposedBy"] == str(buyer.user_id)

            # 提议人本人批准 -> 必须拒绝 403 SELF_APPROVAL_FORBIDDEN
            self_approve = client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{df_id}/approve",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-df-self-app-1",
                },
                json={"expectedVersion": 1, "comment": "尝试自批"},
            )
            assert self_approve.status_code == 403, self_approve.text
            assert self_approve.json()["code"] == "SELF_APPROVAL_FORBIDDEN"

            # 另一审批人批准生效
            csrf_approver = _login(client, approver_name)
            df_approve = client.post(
                f"/api/v1/inventory/replenishment/demand-factors/{df_id}/approve",
                headers={
                    "X-CSRF-Token": csrf_approver,
                    "Idempotency-Key": "flow-df-app-1",
                },
                json={"expectedVersion": 1, "reason": "促销活动需求系数核准"},
            )
            assert df_approve.status_code == 200, df_approve.text
            assert df_approve.json()["status"] == "approved"
            assert df_approve.json()["approvedBy"] == str(approver.user_id)

            # --- 阶段 2: 补货试算 Job + 自动预警 + 站内通知 ---
            csrf_buyer = _login(client, buyer_name)
            plan_job = client.post(
                "/api/v1/inventory/replenishment/plans",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-plan-create-1",
                },
                json={"horizonDays": 30, "warehouseIds": [str(wh_a.id)]},
            )
            assert plan_job.status_code == 202, plan_job.text
            plan_job_body = plan_job.json()
            assert plan_job_body["status"] == "succeeded"
            plan_id = plan_job_body["resultRef"]

            plan_detail = client.get(f"/api/v1/inventory/replenishment/plans/{plan_id}")
            assert plan_detail.status_code == 200, plan_detail.text
            plan_json = plan_detail.json()
            assert plan_json["status"] == "ready"
            plan_line = next(
                line for line in plan_json["lines"] if line["internalSku"] == "SKU-FLOW-A"
            )
            assert plan_line["available"] == 5
            assert plan_line["safetyStock"] == 39
            assert plan_line["roundedQty"] == 118

            # 核验站内自动写入 Notification(kind="replenishment")
            buyer_msgs_after_plan = client.get("/api/v1/notify/messages?q=ReplenishmentPlan")
            assert buyer_msgs_after_plan.status_code == 200, buyer_msgs_after_plan.text
            plan_notifs = [
                item
                for item in buyer_msgs_after_plan.json()["items"]
                if item["kind"] == "replenishment" and item["refId"] == plan_id
            ]
            assert len(plan_notifs) == 1
            assert plan_notifs[0]["status"] == "unread"
            assert plan_notifs[0]["refEntity"] == "ReplenishmentPlan"
            plan_notif_id = plan_notifs[0]["messageId"]

            # 核验安全库存联动产生真实库存预警 GET /inventory/alerts
            alerts_resp = client.get("/api/v1/inventory/alerts?pageSize=50")
            assert alerts_resp.status_code == 200, alerts_resp.text
            below_alerts = [
                item
                for item in alerts_resp.json()["items"]
                if item["warehouseId"] == str(wh_a.id)
                and item["internalSku"] == "SKU-FLOW-A"
                and item["kind"] == "below_safety"
            ]
            assert len(below_alerts) == 1
            assert below_alerts[0]["currentQty"] == 5
            assert below_alerts[0]["thresholdQty"] == 39

            with Session(engine) as fresh:
                notif_db = fresh.get(Notification, UUID(plan_notif_id))
                assert notif_db is not None and notif_db.kind == "replenishment"
                assert (
                    fresh.scalar(
                        select(func.count())
                        .select_from(InventoryAlert)
                        .where(
                            InventoryAlert.warehouse_id == wh_a.id,
                            InventoryAlert.internal_sku == "SKU-FLOW-A",
                            InventoryAlert.kind == "below_safety",
                        )
                    )
                    == 1
                )

            # --- 阶段 3: 转 PO → 审批 → 部分收货 → 退货 → 评分 → 对账单 ---
            convert_resp = client.post(
                f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{plan_line['id']}/convert",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-plan-convert-1",
                },
                json={"expectedVersion": 1, "supplierId": str(sup_cny.id)},
            )
            assert convert_resp.status_code == 200, convert_resp.text
            po_id = convert_resp.json()["purchaseOrderId"]

            po_get = client.get(f"/api/v1/procurement/orders/{po_id}")
            assert po_get.status_code == 200, po_get.text
            assert po_get.json()["status"] == "draft"
            assert po_get.json()["supplierId"] == str(sup_cny.id)
            with Session(engine) as fresh:
                po_db = fresh.get(PurchaseOrder, UUID(po_id))
                assert po_db is not None and po_db.warehouse_id == wh_a.id

            po_submit = client.post(
                f"/api/v1/procurement/orders/{po_id}/submit",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-po-submit-1",
                },
                json={"expectedVersion": 1, "comment": "补货转采购提交审批"},
            )
            assert po_submit.status_code == 200, po_submit.text
            assert po_submit.json()["state"] == "pending"
            assert po_submit.json()["applied"] is False
            po_approval_id = po_submit.json()["approvalId"]

            csrf_approver = _login(client, approver_name)
            po_approve = client.post(
                f"/api/v1/approvals/{po_approval_id}/decide",
                headers={"X-CSRF-Token": csrf_approver},
                json={"decision": "approve", "comment": "同意采购"},
            )
            assert po_approve.status_code == 200, po_approve.text
            assert po_approve.json()["status"] == "approved"

            po_approved_detail = client.get(f"/api/v1/procurement/orders/{po_id}").json()
            assert po_approved_detail["status"] == "approved"
            assert po_approved_detail["version"] == 2

            # 部分收货 4 件 (18.5000 * 4 = 74.0000 CNY = 740000 minor) -> 触发 07 A-5.1 库存入账
            csrf_buyer = _login(client, buyer_name)
            rec_resp = client.post(
                "/api/v1/procurement/receipts",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-rec-create-1",
                },
                json={
                    "poId": po_id,
                    "warehouseId": str(wh_a.id),
                    "purchaseOrderExpectedVersion": 2,
                    "occurredAt": now.isoformat(),
                    "lines": [{"internalSku": "SKU-FLOW-A", "qty": 4}],
                },
            )
            assert rec_resp.status_code == 200, rec_resp.text
            rec_body = rec_resp.json()
            rec_id = rec_body["id"]
            assert rec_body["status"] == "confirmed"
            assert rec_body["poStatus"] == "partially_received"
            assert rec_body["poVersion"] == 3
            assert rec_body["baseTotal"] == {"amountMinor": 740000, "currency": "CNY"}

            with Session(engine) as fresh:
                bal_after_rec = fresh.scalar(
                    select(StockBalance).where(
                        StockBalance.warehouse_id == wh_a.id,
                        StockBalance.internal_sku == "SKU-FLOW-A",
                    )
                )
                assert bal_after_rec is not None
                # 期初 5 件(50000 minor) + 收货 4 件(740000 minor) = 9 件 / 790000 minor
                assert bal_after_rec.on_hand == 9
                assert to_amount_minor(bal_after_rec.balance_amount_minor) == 790000
                rec_mv = fresh.scalar(
                    select(StockMovement).where(
                        StockMovement.source_type == "purchase_receipt",
                        StockMovement.source_id == UUID(rec_id),
                    )
                )
                assert rec_mv is not None and rec_mv.qty_delta == 4
                assert to_amount_minor(rec_mv.value_delta_minor) == 740000

            # 采购退货 1 件: 创建草稿 → 提交审批 → 审批生效扣库存 (07 A-5.1 移动加权)
            ret_create = client.post(
                "/api/v1/procurement/returns",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-ret-create-1",
                },
                json={
                    "poId": po_id,
                    "warehouseId": str(wh_a.id),
                    "purchaseOrderExpectedVersion": 3,
                    "lines": [{"internalSku": "SKU-FLOW-A", "qty": 1}],
                },
            )
            assert ret_create.status_code == 201, ret_create.text
            ret_id = ret_create.json()["id"]
            assert ret_create.json()["status"] == "draft"
            assert ret_create.json()["baseTotalAmount"] == {
                "amountMinor": 185000,
                "currency": "CNY",
            }

            ret_confirm = client.post(
                f"/api/v1/procurement/returns/{ret_id}/confirm",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-ret-confirm-1",
                },
                json={"expectedVersion": 1, "comment": "质检不良退货"},
            )
            assert ret_confirm.status_code == 200, ret_confirm.text
            assert ret_confirm.json()["state"] == "pending"
            ret_approval_id = ret_confirm.json()["approvalId"]

            csrf_approver = _login(client, approver_name)
            ret_approve = client.post(
                f"/api/v1/approvals/{ret_approval_id}/decide",
                headers={"X-CSRF-Token": csrf_approver},
                json={"decision": "approve", "comment": "同意退货出库"},
            )
            assert ret_approve.status_code == 200, ret_approve.text
            assert ret_approve.json()["status"] == "approved"

            with Session(engine) as fresh:
                ret_row = fresh.get(PurchaseReturn, UUID(ret_id))
                assert ret_row is not None and ret_row.status == "confirmed"
                bal_after_ret = fresh.scalar(
                    select(StockBalance).where(
                        StockBalance.warehouse_id == wh_a.id,
                        StockBalance.internal_sku == "SKU-FLOW-A",
                    )
                )
                assert bal_after_ret is not None
                # 退货 1 件按 790000 / 9 = 87778 minor 扣减 -> 结存 8 件 / 702222 minor
                assert bal_after_ret.on_hand == 8
                assert to_amount_minor(bal_after_ret.balance_amount_minor) == 702222
                ret_mv = fresh.scalar(
                    select(StockMovement).where(
                        StockMovement.source_type == "purchase_return",
                        StockMovement.source_id == UUID(ret_id),
                    )
                )
                assert ret_mv is not None and ret_mv.qty_delta == -1
                assert to_amount_minor(ret_mv.value_delta_minor) == -87778
                assert fresh.scalar(select(func.count()).select_from(PurchaseReceipt)) == 1

            # 供应商 90 日窗口评分重算与非空校验
            csrf_buyer = _login(client, buyer_name)
            score_recalc = client.post(
                "/api/v1/procurement/supplier-scores/recalculate",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-score-recalc-1",
                },
                json={"asOf": (now + timedelta(minutes=1)).isoformat()},
            )
            assert score_recalc.status_code == 200, score_recalc.text
            assert score_recalc.json()["scoredCount"] >= 1

            scores_list = client.get("/api/v1/procurement/supplier-scores?pageSize=20")
            assert scores_list.status_code == 200, scores_list.text
            sup_score = next(
                item
                for item in scores_list.json()["items"]
                if item["supplierId"] == str(sup_cny.id)
            )
            assert sup_score["status"] == "scored"
            assert sup_score["period"] == "90d"
            assert sup_score["factors"]["windowDays"] == 90
            assert Decimal(sup_score["score"]) > Decimal("0")

            # 按北京自然月创建/提交/争议 SupplierStatement
            stmt_create = client.post(
                "/api/v1/procurement/statements",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-stmt-create-1",
                },
                json={"supplierId": str(sup_cny.id), "period": beijing_period},
            )
            assert stmt_create.status_code == 201, stmt_create.text
            stmt_id = stmt_create.json()["id"]
            assert stmt_create.json()["status"] == "draft"
            # 收货 740000 - 退货 185000 = 555000 minor
            assert stmt_create.json()["balance"] == {"amountMinor": 555000, "currency": "CNY"}

            stmt_submit = client.post(
                f"/api/v1/procurement/statements/{stmt_id}/submit",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-stmt-submit-1",
                },
                json={"expectedVersion": 1, "comment": "月度对账单提交确认"},
            )
            assert stmt_submit.status_code == 200, stmt_submit.text
            stmt_sub_app_id = stmt_submit.json()["approvalId"]

            csrf_approver = _login(client, approver_name)
            stmt_sub_approve = client.post(
                f"/api/v1/approvals/{stmt_sub_app_id}/decide",
                headers={"X-CSRF-Token": csrf_approver},
                json={"decision": "approve", "comment": "对账单核对通过"},
            )
            assert stmt_sub_approve.status_code == 200, stmt_sub_approve.text

            csrf_buyer = _login(client, buyer_name)
            stmt_dispute = client.post(
                f"/api/v1/procurement/statements/{stmt_id}/dispute",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-stmt-dispute-1",
                },
                json={"expectedVersion": 2, "reason": "退货扣款差额核对"},
            )
            assert stmt_dispute.status_code == 200, stmt_dispute.text
            stmt_dis_app_id = stmt_dispute.json()["approvalId"]

            csrf_approver = _login(client, approver_name)
            stmt_dis_approve = client.post(
                f"/api/v1/approvals/{stmt_dis_app_id}/decide",
                headers={"X-CSRF-Token": csrf_approver},
                json={"decision": "approve", "comment": "确认进入争议流程"},
            )
            assert stmt_dis_approve.status_code == 200, stmt_dis_approve.text

            with Session(engine) as fresh:
                stmt_db = fresh.get(SupplierStatement, UUID(stmt_id))
                assert stmt_db is not None
                assert stmt_db.status == "disputed"
                assert stmt_db.dispute_reason == "退货扣款差额核对"
                score_db = fresh.scalar(
                    select(SupplierScore).where(SupplierScore.supplier_id == sup_cny.id)
                )
                assert score_db is not None and score_db.score is not None
                assert fresh.scalar(select(func.count()).select_from(Voucher)) == 0

            # --- 阶段 4: 清洗问题转交通知 + 渠道测试 + 仅作用于本人的已读闭环 ---
            csrf_buyer = _login(client, buyer_name)
            esc_resp = client.post(
                f"/api/v1/ingest/batches/{batch_id}/issues/{issue_id}/escalate",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-issue-escalate-1",
                },
                json={
                    "reason": "请确认未知平台 SKU 归属",
                    "attempts": [{"action": "查重映射表", "result": "未命中"}],
                    "evidence": [{"rowNo": 1}],
                    "suggestion": {"next": "补充 SKU 映射"},
                    "expectedVersion": 0,
                },
            )
            assert esc_resp.status_code == 200, esc_resp.text
            assert esc_resp.json()["status"] == "escalated"
            assert esc_resp.json()["assigneeUserId"] == str(uploader.user_id)
            transfer_id = esc_resp.json()["transferId"]

            # buyer 不得看见他人的转交通知
            buyer_esc_check = client.get("/api/v1/notify/messages?q=CleansingIssue")
            assert buyer_esc_check.status_code == 200
            assert buyer_esc_check.json()["total"] == 0

            # 目标接收人 uploader 收到 kind="approval", refEntity="CleansingIssue" 真实站内通知
            csrf_uploader = _login(client, uploader_name)
            up_msgs = client.get("/api/v1/notify/messages")
            assert up_msgs.status_code == 200, up_msgs.text
            assert up_msgs.json()["total"] == 1
            up_item = up_msgs.json()["items"][0]
            assert up_item["kind"] == "approval"
            assert up_item["refEntity"] == "CleansingIssue"
            assert up_item["refId"] == str(issue_id)
            assert up_item["status"] == "unread"
            escalate_msg_id = up_item["messageId"]

            with Session(engine) as fresh:
                assert fresh.get(CleansingIssueTransfer, UUID(transfer_id)) is not None

            # buyer 试图标记他人通知为已读 -> 404 且不影响 uploader 未读状态
            csrf_buyer = _login(client, buyer_name)
            cross_read = client.post(
                f"/api/v1/notify/messages/{escalate_msg_id}/read",
                headers={"X-CSRF-Token": csrf_buyer},
            )
            assert cross_read.status_code == 404

            # approver 创建通知渠道并测试 -> delivery="not_sent" 与 kind="channel_test" 通知
            csrf_approver = _login(client, approver_name)
            ch_create = client.post(
                "/api/v1/notify/channels",
                headers={
                    "X-CSRF-Token": csrf_approver,
                    "Idempotency-Key": "flow-ch-create-1",
                },
                json={
                    "plugin": "feishu",
                    "name": "闭环飞书测试群",
                    "endpointUrl": "https://open.feishu.cn/open-apis/bot/v2/hook/demo-token",
                    "secret": "feishu-flow-secret-xyz",
                },
            )
            assert ch_create.status_code == 201, ch_create.text
            channel_id = ch_create.json()["id"]
            assert "feishu-flow-secret-xyz" not in ch_create.text

            ch_test = client.post(
                f"/api/v1/notify/channels/{channel_id}/test",
                headers={
                    "X-CSRF-Token": csrf_approver,
                    "Idempotency-Key": "flow-ch-test-1",
                },
                json={"reason": "联调连通性检查", "expectedVersion": 1},
            )
            assert ch_test.status_code == 200, ch_test.text
            assert ch_test.json()["delivery"] == "not_sent"
            assert ch_test.json()["reason"] == "EXTERNAL_CHANNEL_NOT_IN_P2"
            assert "feishu-flow-secret-xyz" not in ch_test.text
            ch_test_msg_id = ch_test.json()["messageId"]

            approver_msgs = client.get("/api/v1/notify/messages")
            assert approver_msgs.status_code == 200
            assert approver_msgs.json()["total"] == 1
            assert approver_msgs.json()["items"][0]["messageId"] == ch_test_msg_id
            assert approver_msgs.json()["items"][0]["kind"] == "channel_test"
            assert approver_msgs.json()["items"][0]["status"] == "unread"

            # uploader 单条 read 本人转交通知
            csrf_uploader = _login(client, uploader_name)
            up_read = client.post(
                f"/api/v1/notify/messages/{escalate_msg_id}/read",
                headers={
                    "X-CSRF-Token": csrf_uploader,
                    "Idempotency-Key": "flow-msg-read-1",
                },
            )
            assert up_read.status_code == 200, up_read.text
            assert up_read.json()["status"] == "read"

            # buyer read-all 仅清零本人未读, approver 的 channel_test 通知仍为 unread
            csrf_buyer = _login(client, buyer_name)
            buyer_read_all = client.post(
                "/api/v1/notify/messages/read-all",
                headers={
                    "X-CSRF-Token": csrf_buyer,
                    "Idempotency-Key": "flow-msg-read-all-buyer",
                },
            )
            assert buyer_read_all.status_code == 200, buyer_read_all.text
            assert buyer_read_all.json()["updatedCount"] == 1

            buyer_after_read_all = client.get("/api/v1/notify/messages")
            assert buyer_after_read_all.status_code == 200
            assert all(item["status"] == "read" for item in buyer_after_read_all.json()["items"])

            with Session(engine) as fresh:
                ch_db = fresh.get(NotifyChannel, UUID(channel_id))
                assert ch_db is not None and ch_db.last_test_delivery == "not_sent"
                approver_notif = fresh.get(Notification, UUID(ch_test_msg_id))
                assert approver_notif is not None and approver_notif.status == "unread"

            # approver read-all 仅清零 approver 本人未读
            csrf_approver = _login(client, approver_name)
            approver_read_all = client.post(
                "/api/v1/notify/messages/read-all",
                headers={
                    "X-CSRF-Token": csrf_approver,
                    "Idempotency-Key": "flow-msg-read-all-approver",
                },
            )
            assert approver_read_all.status_code == 200, approver_read_all.text
            assert approver_read_all.json()["updatedCount"] == 1

            with Session(engine) as fresh:
                unread_total = fresh.scalar(
                    select(func.count())
                    .select_from(Notification)
                    .where(Notification.status == "unread")
                )
                assert unread_total == 0
    finally:
        engine.dispose()
