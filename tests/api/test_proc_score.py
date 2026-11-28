"""P2-02-score 供应商评分 2 接口、90 日窗口公式、未实现维度拦截、Low 风险 AI 与幂等审计测试。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.proc_scores import (
    get_procurement_supplier_scores,
    post_procurement_supplier_scores_recalculate,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    PurchaseReturn,
    PurchaseReturnLine,
    Supplier,
    SupplierScore,
    UserRole,
    Warehouse,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

_SCORE_PERMISSIONS = (
    "supplier_scorecard:read",
    "supplier_scorecard:write",
    "supplier:create",
    "supplier:read",
)


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Score-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="score api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Score-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_warehouse(session: Session, *, name: str) -> Warehouse:
    now = datetime.now(UTC)
    wh = Warehouse(
        id=uuid4(),
        name=name,
        kind="domestic",
        country="CN",
        owner="ops",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(wh)
    session.flush()
    return wh


def _seed_supplier(session: Session, *, name: str, status: str = "active") -> Supplier:
    now = datetime.now(UTC)
    sup = Supplier(
        id=uuid4(),
        name=name,
        currency="CNY",
        status=status,
        tax_id=None,
        bank_account=None,
        aliases_json=[],
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(sup)
    session.flush()
    return sup


def _seed_po_with_receipt(
    session: Session,
    *,
    supplier_id: UUID,
    warehouse_id: UUID,
    receipt_status: str,
    occurred_at: datetime,
    created_at: datetime,
    lines: list[tuple[str, int, Decimal, datetime]],
) -> tuple[PurchaseOrder, PurchaseReceipt]:
    """创建已审核 PO 与采购收货单及对应明细行."""
    total_base = sum((qty_base for _sku, _qty, qty_base, _exp in lines), Decimal("0.0000"))
    po = PurchaseOrder(
        id=uuid4(),
        supplier_id=supplier_id,
        warehouse_id=warehouse_id,
        currency="CNY",
        fx_rate=None,
        status="received" if receipt_status == "confirmed" else "approved",
        total_amount=total_base,
        base_total_amount=total_base,
        origin="human",
        from_plan_line_id=None,
        from_rfq_id=None,
        provenance_json={},
        version=1,
        created_at=created_at,
        updated_at=created_at,
    )
    session.add(po)
    session.flush()

    receipt = PurchaseReceipt(
        id=uuid4(),
        po_id=po.id,
        supplier_id=supplier_id,
        warehouse_id=warehouse_id,
        status=receipt_status,
        occurred_at=occurred_at,
        currency="CNY",
        total_amount=total_base,
        base_total_amount=total_base,
        provenance_json={},
        version=1,
        created_at=created_at,
        updated_at=created_at,
    )
    session.add(receipt)
    session.flush()

    for idx, (sku, qty, base_line_amount, expected_at) in enumerate(lines, start=1):
        unit_price_dec = (base_line_amount / Decimal(qty)).quantize(Decimal("0.0001"))
        po_line = PurchaseOrderLine(
            id=uuid4(),
            po_id=po.id,
            line_no=idx,
            internal_sku=sku,
            qty=qty,
            received_qty=qty if receipt_status == "confirmed" else 0,
            returned_qty=0,
            unit_price=str(unit_price_dec),
            expected_at=expected_at,
            line_amount=base_line_amount,
            base_line_amount=base_line_amount,
        )
        session.add(po_line)
        session.flush()

        rcpt_line = PurchaseReceiptLine(
            id=uuid4(),
            receipt_id=receipt.id,
            po_line_id=po_line.id,
            line_no=idx,
            internal_sku=sku,
            qty=qty,
            line_amount=base_line_amount,
            base_line_amount=base_line_amount,
        )
        session.add(rcpt_line)
    session.flush()
    return po, receipt


def _seed_return(
    session: Session,
    *,
    po_id: UUID,
    supplier_id: UUID,
    warehouse_id: UUID,
    status: str,
    confirmed_at: datetime | None,
    sku: str,
    qty: int,
) -> None:
    now = datetime.now(UTC)
    po_line = session.scalar(
        select(PurchaseOrderLine).where(
            PurchaseOrderLine.po_id == po_id,
            PurchaseOrderLine.internal_sku == sku,
        )
    )
    assert po_line is not None
    ret = PurchaseReturn(
        id=uuid4(),
        po_id=po_id,
        supplier_id=supplier_id,
        warehouse_id=warehouse_id,
        status=status,
        confirmed_at=confirmed_at,
        currency="CNY",
        total_amount=Decimal("10.0000"),
        base_total_amount=Decimal("10.0000"),
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(ret)
    session.flush()
    session.add(
        PurchaseReturnLine(
            id=uuid4(),
            return_id=ret.id,
            po_line_id=po_line.id,
            line_no=1,
            internal_sku=sku,
            qty=qty,
            line_amount=Decimal("10.0000"),
            base_line_amount=Decimal("10.0000"),
        )
    )
    session.flush()


def test_proc_score_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/procurement/supplier-scores",
            "get",
            get_procurement_supplier_scores,
            "SupplierScore",
            "SupplierScore.list",
            "supplier_scorecard:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/procurement/supplier-scores/recalculate",
            "post",
            post_procurement_supplier_scores_recalculate,
            "SupplierScore",
            "SupplierScore.recalculate",
            "supplier_scorecard:write",
            "low",
            "dispatcher",
            "200",
        ),
    ]
    for path, method, endpoint, entity, action, permission, risk_tier, idem, status_key in expected:
        actual_x = generated[path][method]["x-crosserp"]
        draft_x = draft_paths[path][method]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert actual_x["entity"] == entity == draft_x["entity"] == meta.entity
        assert actual_x["action"] == action == draft_x["action"] == meta.action
        assert actual_x["permission"] == permission == draft_x["permission"] == meta.permission
        assert actual_x["riskTier"] == risk_tier == draft_x["riskTier"] == meta.risk_tier
        assert meta.idempotency == idem
        assert status_key in generated[path][method]["responses"]
        assert status_key in draft_paths[path][method]["responses"]
    app.state.database_engine.dispose()


def test_proc_score_auth_csrf_permissions_validation_and_unimplemented_scope(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin_name = f"score-admin-{uuid4().hex[:8]}"
    viewer_name = f"score-view-{uuid4().hex[:8]}"
    _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, viewer_name, roles=("external_viewer",))

    purchaser = _make_user(
        engine,
        f"score-purchaser-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=_SCORE_PERMISSIONS,
    )
    dept_user = _make_user(
        engine,
        f"score-dept-{uuid4().hex[:8]}",
        roles=("operations_manager",),
        permissions=_SCORE_PERMISSIONS,
    )

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/procurement/supplier-scores").status_code == 401
        assert (
            client.post("/api/v1/procurement/supplier-scores/recalculate", json={}).status_code
            == 401
        )

        # 2. 无权用户 404
        csrf_viewer = _login(client, viewer_name)
        assert client.get("/api/v1/procurement/supplier-scores").status_code == 404
        assert (
            client.post(
                "/api/v1/procurement/supplier-scores/recalculate",
                headers={"X-CSRF-Token": csrf_viewer},
                json={},
            ).status_code
            == 404
        )

        # 3. Cookie 登录缺 CSRF -> 403 CSRF_INVALID
        csrf_admin = _login(client, admin_name)
        no_csrf = client.post("/api/v1/procurement/supplier-scores/recalculate", json={})
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "CSRF_INVALID"

        # 4. extra="forbid" / 非法 asOf / 不支持 sort -> 422
        for bad_body in (
            {"unexpected": 1},
            {"asOf": 1700000000},
            {"asOf": "1700000000"},
            {"asOf": True},
            {"asOf": "2026-11-28T08:00:00"},
            {"asOf": "not-a-datetime"},
        ):
            bad_resp = client.post(
                "/api/v1/procurement/supplier-scores/recalculate",
                headers={"X-CSRF-Token": csrf_admin},
                json=bad_body,
            )
            assert bad_resp.status_code == 422, bad_resp.text

        bad_sort = client.get("/api/v1/procurement/supplier-scores?sort=unknownField")
        assert bad_sort.status_code == 422

        # 5. 兼容无请求体 / 空 body / {} / ActionInput+asOf -> 200
        no_body_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"X-CSRF-Token": csrf_admin},
        )
        assert no_body_resp.status_code == 200, no_body_resp.text
        assert no_body_resp.json()["status"] == "recalculated"

        empty_bytes_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"X-CSRF-Token": csrf_admin, "Content-Type": "application/json"},
            content=b"",
        )
        assert empty_bytes_resp.status_code == 200, empty_bytes_resp.text

        empty_json_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"X-CSRF-Token": csrf_admin},
            json={},
        )
        assert empty_json_resp.status_code == 200, empty_json_resp.text

        action_input_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"X-CSRF-Token": csrf_admin},
            json={
                "comment": "月度重算",
                "reason": "定期评估",
                "expectedVersion": 0,
                "asOf": "2026-11-28T16:00:00+08:00",
            },
        )
        assert action_input_resp.status_code == 200, action_input_resp.text
        assert action_input_resp.json()["asOf"] == "2026-11-28T08:00:00+00:00"

        # 6. 未实现维度拦截 -> 2 个接口一律 403 SCOPE_DIMENSION_UNIMPLEMENTED
        client.cookies.clear()
        for bad_principal in (purchaser, dept_user):
            app.dependency_overrides[get_principal] = lambda p=bad_principal: p
            get_denied = client.get("/api/v1/procurement/supplier-scores")
            assert get_denied.status_code == 403, get_denied.text
            assert get_denied.json()["code"] == "DATA_SCOPE_DENIED"
            assert get_denied.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

            post_denied = client.post(
                "/api/v1/procurement/supplier-scores/recalculate",
                json={},
            )
            assert post_denied.status_code == 403, post_denied.text
            assert post_denied.json()["code"] == "DATA_SCOPE_DENIED"
            assert post_denied.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        app.dependency_overrides.clear()

    engine.dispose()


def test_proc_score_formula_window_draft_exclusion_and_upsert(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin = _make_user(engine, f"score-calc-admin-{uuid4().hex[:8]}", roles=("owner_manager",))

    as_of = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    window_start = as_of - timedelta(days=90)

    with Session(engine, expire_on_commit=False) as session, session.begin():
        wh = _seed_warehouse(session, name="评分测试主仓")
        sup_no_data = _seed_supplier(session, name="A-无数据供应商")
        sup_draft_docs = _seed_supplier(session, name="B-仅草稿单据供应商")
        sup_outside_win = _seed_supplier(session, name="C-窗口外单据供应商")
        sup_two_factors = _seed_supplier(session, name="D-双分项归一供应商")
        sup_three_factors = _seed_supplier(session, name="E-三分项齐全供应商")
        sup_round_up = _seed_supplier(session, name="F-高精度进位供应商", status="blocked")
        sup_draft_status = _seed_supplier(session, name="Z-表内草稿供应商", status="draft")

        # 草稿供应商即使有单据也不应进入评分统计
        _seed_po_with_receipt(
            session,
            supplier_id=sup_draft_status.id,
            warehouse_id=wh.id,
            receipt_status="confirmed",
            occurred_at=as_of - timedelta(days=1),
            created_at=as_of - timedelta(days=1),
            lines=[("SKU-DRAFT", 5, Decimal("500.0000"), as_of)],
        )

        # B: 仅有草稿收货和草稿退货
        po_b, _ = _seed_po_with_receipt(
            session,
            supplier_id=sup_draft_docs.id,
            warehouse_id=wh.id,
            receipt_status="draft",
            occurred_at=as_of - timedelta(days=2),
            created_at=as_of - timedelta(days=2),
            lines=[("SKU-B1", 5, Decimal("100.0000"), as_of)],
        )
        _seed_return(
            session,
            po_id=po_b.id,
            supplier_id=sup_draft_docs.id,
            warehouse_id=wh.id,
            status="draft",
            confirmed_at=None,
            sku="SKU-B1",
            qty=2,
        )

        # C: 仅 90 天窗口之外 (早 1 秒 或 晚于 asOf 1 秒) 的已确认单据
        po_c1, _ = _seed_po_with_receipt(
            session,
            supplier_id=sup_outside_win.id,
            warehouse_id=wh.id,
            receipt_status="confirmed",
            occurred_at=window_start - timedelta(seconds=1),
            created_at=window_start - timedelta(seconds=1),
            lines=[("SKU-C1", 4, Decimal("200.0000"), window_start)],
        )
        _seed_po_with_receipt(
            session,
            supplier_id=sup_outside_win.id,
            warehouse_id=wh.id,
            receipt_status="confirmed",
            occurred_at=as_of + timedelta(seconds=1),
            created_at=as_of + timedelta(seconds=1),
            lines=[("SKU-C1", 4, Decimal("200.0000"), as_of + timedelta(days=2))],
        )
        _seed_return(
            session,
            po_id=po_c1.id,
            supplier_id=sup_outside_win.id,
            warehouse_id=wh.id,
            status="confirmed",
            confirmed_at=window_start - timedelta(seconds=1),
            sku="SKU-C1",
            qty=1,
        )

        # D: 只有 onTime + quality (单 SKU 单笔无双笔比价), 权重 40/(40+40) 归一
        # 收货 2 行: 1 按时 + 1 迟到 => onTime = 0.5000
        # 收货总件数 = 10, 窗口内确认退货 = 2, 草稿退货 = 5 (忽略) => quality = 0.8000
        # score = (0.5*40 + 0.8*40) * 100 / 80 = 65.0000
        po_d, _ = _seed_po_with_receipt(
            session,
            supplier_id=sup_two_factors.id,
            warehouse_id=wh.id,
            receipt_status="confirmed",
            occurred_at=as_of - timedelta(days=10),
            created_at=as_of - timedelta(days=10),
            lines=[
                ("SKU-D1", 4, Decimal("400.0000"), as_of - timedelta(days=10)),
                ("SKU-D2", 6, Decimal("600.0000"), as_of - timedelta(days=11)),
            ],
        )
        _seed_return(
            session,
            po_id=po_d.id,
            supplier_id=sup_two_factors.id,
            warehouse_id=wh.id,
            status="confirmed",
            confirmed_at=as_of - timedelta(days=5),
            sku="SKU-D1",
            qty=2,
        )
        _seed_return(
            session,
            po_id=po_d.id,
            supplier_id=sup_two_factors.id,
            warehouse_id=wh.id,
            status="draft",
            confirmed_at=None,
            sku="SKU-D2",
            qty=5,
        )

        # E: 三分项齐全 + 价格涨跌 + 退货超收货 (quality 下限 0) + 精确边界 (window_start 与 as_of)
        # SKU-E1 第 1 笔 (window_start 边界, 按时): qty=2, amount=200 => 单价 100
        # SKU-E1 第 2 笔 (晚到): qty=2, amount=250 => 单价 125 => 涨价比 100/125 = 0.8
        # SKU-E2 第 1 笔 (按时): qty=1, amount=80 => 单价 80
        # SKU-E2 第 2 笔 (as_of 边界, 按时): qty=1, amount=70 => 单价 70 => 降价记 1
        # onTime = 3/4 = 0.7500; quality = max(0, 1 - 8/6) = 0.0000; price = (0.8 + 1) / 2 = 0.9000
        # score = (0.75*40 + 0*40 + 0.9*20) * 100 / 100 = 48.0000
        po_e1, _ = _seed_po_with_receipt(
            session,
            supplier_id=sup_three_factors.id,
            warehouse_id=wh.id,
            receipt_status="confirmed",
            occurred_at=window_start,
            created_at=window_start,
            lines=[
                ("SKU-E1", 2, Decimal("200.0000"), window_start),
                ("SKU-E2", 1, Decimal("80.0000"), window_start + timedelta(days=1)),
            ],
        )
        _seed_po_with_receipt(
            session,
            supplier_id=sup_three_factors.id,
            warehouse_id=wh.id,
            receipt_status="confirmed",
            occurred_at=as_of - timedelta(days=20),
            created_at=as_of - timedelta(days=20),
            lines=[
                ("SKU-E1", 2, Decimal("250.0000"), as_of - timedelta(days=21)),
            ],
        )
        _seed_po_with_receipt(
            session,
            supplier_id=sup_three_factors.id,
            warehouse_id=wh.id,
            receipt_status="confirmed",
            occurred_at=as_of,
            created_at=as_of,
            lines=[
                ("SKU-E2", 1, Decimal("70.0000"), as_of),
            ],
        )
        _seed_return(
            session,
            po_id=po_e1.id,
            supplier_id=sup_three_factors.id,
            warehouse_id=wh.id,
            status="confirmed",
            confirmed_at=as_of - timedelta(days=1),
            sku="SKU-E1",
            qty=8,
        )

        # F (blocked 已生效历史供应商): 核验 Fraction 全程不提前舍入与 ROUND_HALF_UP
        # 收货 4000 件迟到, 退货 3999 件 => quality = 1/4000 = 0.00025 => 0.0003
        # total score = (0*40 + (1/4000)*40) * 100 / 80 = 50/4000 = 0.0125
        po_f, _ = _seed_po_with_receipt(
            session,
            supplier_id=sup_round_up.id,
            warehouse_id=wh.id,
            receipt_status="confirmed",
            occurred_at=as_of - timedelta(days=3),
            created_at=as_of - timedelta(days=3),
            lines=[("SKU-F1", 4000, Decimal("40000.0000"), as_of - timedelta(days=5))],
        )
        _seed_return(
            session,
            po_id=po_f.id,
            supplier_id=sup_round_up.id,
            warehouse_id=wh.id,
            status="confirmed",
            confirmed_at=as_of - timedelta(days=2),
            sku="SKU-F1",
            qty=3999,
        )

    with TestClient(app) as client:
        # 另通过 Agent 调用 POST /suppliers 创建待审草稿供应商 (零落库, 不得出现在评分结果)
        agent_admin = Principal(
            user_id=admin.user_id,
            roles=admin.roles,
            actor_type=ActorType.AGENT,
            agent_id="score-draft-sup-agent",
            on_behalf_of=admin.user_id,
        )
        app.dependency_overrides[get_principal] = lambda: agent_admin
        pending_sup = client.post(
            "/api/v1/procurement/suppliers",
            json={"name": "待审草稿供应商", "currency": "CNY"},
        )
        assert pending_sup.status_code == 201, pending_sup.text
        assert pending_sup.json()["state"] == "awaiting_initiator"
        sup_list = client.get("/api/v1/procurement/suppliers")
        assert sup_list.status_code == 200
        draft_sup_ids = [
            item["id"] for item in sup_list.json()["items"] if item["status"] == "draft"
        ]
        assert len(draft_sup_ids) >= 1

        app.dependency_overrides[get_principal] = lambda: admin

        recalc = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            json={"asOf": as_of.isoformat()},
        )
        assert recalc.status_code == 200, recalc.text
        recalc_body = recalc.json()
        assert recalc_body["supplierCount"] == 6
        assert recalc_body["scoredCount"] == 3
        assert recalc_body["insufficientDataCount"] == 3

        listed = client.get("/api/v1/procurement/supplier-scores?page=1&pageSize=50&sort=-score")
        assert listed.status_code == 200, listed.text
        listed_body = listed.json()
        assert listed_body["total"] == 6
        by_supplier = {item["supplierId"]: item for item in listed_body["items"]}

        assert str(sup_draft_status.id) not in by_supplier
        for draft_id in draft_sup_ids:
            assert draft_id not in by_supplier

        for no_score_sup in (sup_no_data, sup_draft_docs, sup_outside_win):
            item = by_supplier[str(no_score_sup.id)]
            assert item["status"] == "insufficient_data"
            assert item["period"] == "90d"
            assert item["version"] == 1
            assert item["factors"] == {"windowDays": 90}
            assert "score" not in item

        item_d = by_supplier[str(sup_two_factors.id)]
        assert item_d["status"] == "scored"
        assert item_d["score"] == "65.0000"
        assert item_d["factors"] == {
            "windowDays": 90,
            "onTime": "0.5000",
            "quality": "0.8000",
        }
        assert "price" not in item_d["factors"]

        item_e = by_supplier[str(sup_three_factors.id)]
        assert item_e["status"] == "scored"
        assert item_e["score"] == "48.0000"
        assert item_e["factors"] == {
            "windowDays": 90,
            "onTime": "0.7500",
            "quality": "0.0000",
            "price": "0.9000",
        }

        item_f = by_supplier[str(sup_round_up.id)]
        assert item_f["status"] == "scored"
        assert item_f["factors"] == {
            "windowDays": 90,
            "onTime": "0.0000",
            "quality": "0.0003",
        }
        assert item_f["score"] == "0.0125"

        # q 搜索与分页验证
        filtered = client.get("/api/v1/procurement/supplier-scores?q=三分项齐全")
        assert filtered.status_code == 200
        assert filtered.json()["total"] == 1
        assert filtered.json()["items"][0]["supplierId"] == str(sup_three_factors.id)

        # 再次重算 -> Upsert, supplier_score 数量不变, version 递增为 2
        recalc2 = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            json={"asOf": as_of.isoformat()},
        )
        assert recalc2.status_code == 200, recalc2.text
        listed2 = client.get("/api/v1/procurement/supplier-scores?page=1&pageSize=50")
        assert listed2.status_code == 200
        assert listed2.json()["total"] == 6
        assert all(item["version"] == 2 for item in listed2.json()["items"])

        with Session(engine) as fresh:
            assert fresh.scalar(select(func.count()).select_from(SupplierScore)) == 6

    engine.dispose()


def test_proc_score_low_risk_ai_idempotency_revocation_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    user_a = _make_user(
        engine,
        f"score-user-a-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("supplier_scorecard:read", "supplier_scorecard:write"),
    )
    user_b = _make_user(
        engine,
        f"score-user-b-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("supplier_scorecard:read", "supplier_scorecard:write"),
    )
    agent_a = Principal(
        user_id=user_a.user_id,
        roles=user_a.roles,
        actor_type=ActorType.AGENT,
        agent_id="proc-score-agent-1",
        on_behalf_of=user_a.user_id,
    )

    with Session(engine, expire_on_commit=False) as session, session.begin():
        sup = _seed_supplier(session, name="AI 幂等测试供应商")

    with TestClient(app) as client:
        # 1. low 风险 AI (Agent) 直接可执行, 不进审批
        app.dependency_overrides[get_principal] = lambda: agent_a
        ai_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"Idempotency-Key": "score-idem-1", "X-Request-ID": "req-score-ai-1"},
            json={"comment": "AI 重算"},
        )
        assert ai_resp.status_code == 200, ai_resp.text
        ai_data = ai_resp.json()
        assert ai_data["status"] == "recalculated"
        assert ai_data["approvalId"] is None
        assert ai_data["supplierCount"] == 1

        # 2. 同身份同键同体回放 -> 返回完全一致结果, version 不二次递增
        replay_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"Idempotency-Key": "score-idem-1"},
            json={"comment": "AI 重算"},
        )
        assert replay_resp.status_code == 200, replay_resp.text
        assert replay_resp.json() == ai_data

        with Session(engine) as fresh:
            row = fresh.scalar(select(SupplierScore).where(SupplierScore.supplier_id == sup.id))
            assert row is not None
            assert row.version == 1

        # 3. 同键不同体 -> 409 IDEMPOTENCY_CONFLICT
        conflict_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"Idempotency-Key": "score-idem-1"},
            json={"comment": "另一条注释"},
        )
        assert conflict_resp.status_code == 409
        assert conflict_resp.json()["code"] == "IDEMPOTENCY_CONFLICT"

        # 4. 他人(以及同一被代表人的人类本体)同键各自独立执行, 看不到 Agent 结果
        app.dependency_overrides[get_principal] = lambda: user_a
        human_a_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"Idempotency-Key": "score-idem-1", "X-Request-ID": "req-score-hum-1"},
        )
        assert human_a_resp.status_code == 200, human_a_resp.text
        assert human_a_resp.json()["auditLogId"] != ai_data["auditLogId"]

        app.dependency_overrides[get_principal] = lambda: user_b
        human_b_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"Idempotency-Key": "score-idem-1"},
            json={"comment": "AI 重算"},
        )
        assert human_b_resp.status_code == 200, human_b_resp.text
        assert human_b_resp.json()["auditLogId"] != ai_data["auditLogId"]

        # 5. 撤回 user_a 权限后, 同键回放返回 404
        with Session(engine, expire_on_commit=False) as session, session.begin():
            for ov in session.scalars(
                select(IamPermissionOverride).where(IamPermissionOverride.user_id == user_a.user_id)
            ):
                session.delete(ov)
            for ur in session.scalars(select(UserRole).where(UserRole.user_id == user_a.user_id)):
                session.delete(ur)
        user_a_no_role = Principal(user_id=user_a.user_id, roles=frozenset())
        app.dependency_overrides[get_principal] = lambda: user_a_no_role
        revoked_resp = client.post(
            "/api/v1/procurement/supplier-scores/recalculate",
            headers={"Idempotency-Key": "score-idem-1"},
        )
        assert revoked_resp.status_code == 404

    # 6. 全新 Session 审计、版本与事件核验
    with Session(engine) as fresh:
        ai_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "SupplierScore",
                AuditLog.action == "SupplierScore.recalculate",
                AuditLog.request_id == "req-score-ai-1",
            )
        )
        assert ai_audit is not None
        assert ai_audit.actor_type == "agent"
        assert ai_audit.on_behalf_of == str(user_a.user_id)

        hum_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "SupplierScore",
                AuditLog.action == "SupplierScore.recalculate",
                AuditLog.request_id == "req-score-hum-1",
            )
        )
        assert hum_audit is not None
        assert hum_audit.actor_type == "human"
        assert hum_audit.actor_user_id == user_a.user_id

        events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(EntityEvent.entity_type == "SupplierScore")
            )
        )
        assert events.count("supplier_score.recalculated") == 3

        score_row = fresh.scalar(select(SupplierScore).where(SupplierScore.supplier_id == sup.id))
        assert score_row is not None
        assert score_row.version == 3
        max_ver = fresh.scalar(
            select(func.max(EntityVersion.version)).where(
                EntityVersion.entity_type == "SupplierScore",
                EntityVersion.entity_id == str(score_row.id),
            )
        )
        assert max_ver == 3

    engine.dispose()
