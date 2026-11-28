"""P3-01-cost 到岸成本分摊、COGS 结转、GRNI 与库存总账核对 (8 接口) 全流程测试."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.gl_cost_accounting import (
    get_accounting_cogs_runs,
    get_accounting_grni,
    get_accounting_inventory_reconciliation,
    get_accounting_landed_cost_vouchers,
    get_accounting_landed_cost_vouchers_by_id,
    post_accounting_cogs_runs,
    post_accounting_landed_cost_vouchers,
    post_accounting_landed_cost_vouchers_by_id_submit,
)
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    AuditLog,
    Batch,
    Carrier,
    CogsRun,
    FxRateDaily,
    IamPermissionOverride,
    LandedCostVoucher,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    SalesOrder,
    Shipment,
    ShipmentLine,
    Sku,
    StockBalance,
    StockMovement,
    Store,
    Supplier,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Voucher,
    VoucherLine,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.vouchers.model import VoucherLineDraft
from crosserp.web.app import create_app

_ALL_COST_PERMS = (
    "landed_cost_voucher:read",
    "landed_cost_voucher:create",
    "landed_cost_voucher:submit",
    "landed_cost_voucher:approve",
    "stock_ledger:read",
    "stock_ledger:report",
    "journal_entry:create",
    "purchase_receipt:read",
    "approval:read",
    "approval:approve",
    "approval:create",
)


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    warehouse_ids: tuple[UUID, ...] = (),
    store_ids: tuple[UUID, ...] = (),
) -> Principal:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Cost-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="p3 cost test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        for wh_id in warehouse_ids:
            session.add(
                UserWarehouseGrant(
                    user_id=user.id,
                    warehouse_id=wh_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
        for store_id in store_ids:
            session.add(
                UserStoreGrant(
                    user_id=user.id,
                    store_id=store_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Cost-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_cost_env(engine: Any) -> dict[str, Any]:
    now = datetime(2026, 11, 15, 10, 0, tzinfo=UTC)
    store_a = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name="北美成本测试店A",
        currency="USD",
    )
    store_b = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="UK",
        name="欧洲成本测试店B",
        currency="GBP",
    )
    wh_origin = Warehouse(
        id=uuid4(),
        name="深圳头程发出仓",
        kind="domestic",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_dest = Warehouse(
        id=uuid4(),
        name="美西FBA目的仓",
        kind="FBA",
        country="US",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_other = Warehouse(
        id=uuid4(),
        name="欧洲海外仓C",
        kind="overseas",
        country="DE",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    carrier = Carrier(
        id=uuid4(),
        name=f"泛亚物流-{uuid4().hex[:6]}",
        status="active",
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    batch_a = Batch(
        id=uuid4(),
        batch_no="B-COST-A",
        internal_sku="SKU-COST-A",
        expires_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    batch_b = Batch(
        id=uuid4(),
        batch_no="B-COST-B",
        internal_sku="SKU-COST-B",
        expires_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    sku_a = Sku(
        id=uuid4(),
        store_id=store_a.id,
        platform_sku="AMZ-COST-A",
        internal_sku="SKU-COST-A",
        weight_kg=Decimal("2.000000"),
        active=True,
    )
    sku_b = Sku(
        id=uuid4(),
        store_id=store_a.id,
        platform_sku="AMZ-COST-B",
        internal_sku="SKU-COST-B",
        weight_kg=Decimal("2.000000"),
        active=True,
    )
    sku_noweight = Sku(
        id=uuid4(),
        store_id=store_b.id,
        platform_sku="AMZ-COST-NW",
        internal_sku="SKU-COST-NW",
        weight_kg=None,
        active=True,
    )
    shipment = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_origin.id,
        destination_warehouse_id=wh_dest.id,
        status="arrived",
        eta=date(2026, 11, 18),
        last_tracking_at=now,
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    sl_a = ShipmentLine(
        id=uuid4(),
        shipment_id=shipment.id,
        line_no=1,
        internal_sku="SKU-COST-A",
        qty=10,
        batch_id=batch_a.id,
        move_amount_minor=Decimal("720.0000"),
    )
    sl_b = ShipmentLine(
        id=uuid4(),
        shipment_id=shipment.id,
        line_no=2,
        internal_sku="SKU-COST-B",
        qty=10,
        batch_id=batch_b.id,
        move_amount_minor=Decimal("500.0000"),
    )
    supplier = Supplier(
        id=uuid4(),
        name="宁波远途供应链",
        currency="CNY",
        status="active",
        tax_id=None,
        bank_account=None,
        aliases_json=[],
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )

    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all(
            [
                store_a,
                store_b,
                wh_origin,
                wh_dest,
                wh_other,
                carrier,
                batch_a,
                batch_b,
                supplier,
            ]
        )
        session.flush()
        session.add_all([sku_a, sku_b, sku_noweight, shipment])
        session.flush()
        session.add_all([sl_a, sl_b])
        session.flush()
        # 目的仓写入 SKU-COST-A 与 SKU-COST-B 结存 (A 在库6件/已售4件; B 全在库10件)
        post_stock_movement(
            session,
            warehouse_id=wh_dest.id,
            internal_sku="SKU-COST-A",
            batch_id=batch_a.id,
            qty_delta=10,
            value_delta_minor=7200000,
            source_type="shipment_arrive",
            source_id=shipment.id,
            posted_at=now,
        )
        post_stock_movement(
            session,
            warehouse_id=wh_dest.id,
            internal_sku="SKU-COST-A",
            batch_id=batch_a.id,
            qty_delta=-4,
            value_delta_minor=None,
            source_type="sales_order_ship",
            source_id=uuid4(),
            posted_at=now,
        )
        post_stock_movement(
            session,
            warehouse_id=wh_dest.id,
            internal_sku="SKU-COST-B",
            batch_id=batch_b.id,
            qty_delta=10,
            value_delta_minor=5000000,
            source_type="shipment_arrive",
            source_id=shipment.id,
            posted_at=now,
        )

    return {
        "store_a": store_a.id,
        "store_b": store_b.id,
        "wh_origin": wh_origin.id,
        "wh_dest": wh_dest.id,
        "wh_other": wh_other.id,
        "carrier": carrier.id,
        "batch_a": batch_a.id,
        "batch_b": batch_b.id,
        "shipment": shipment.id,
        "supplier": supplier.id,
    }


def test_p3_gl_cost_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/accounting/landed-cost-vouchers",
            "get",
            get_accounting_landed_cost_vouchers,
            "LandedCostVoucher",
            "LandedCostVoucher.list",
            "landed_cost_voucher:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/accounting/landed-cost-vouchers",
            "post",
            post_accounting_landed_cost_vouchers,
            "LandedCostVoucher",
            "LandedCostVoucher.create",
            "landed_cost_voucher:create",
            "high",
            "dispatcher",
            "201",
        ),
        (
            "/api/v1/accounting/landed-cost-vouchers/{id}",
            "get",
            get_accounting_landed_cost_vouchers_by_id,
            "LandedCostVoucher",
            "LandedCostVoucher.get",
            "landed_cost_voucher:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/accounting/landed-cost-vouchers/{id}/submit",
            "post",
            post_accounting_landed_cost_vouchers_by_id_submit,
            "LandedCostVoucher",
            "LandedCostVoucher.submit",
            "landed_cost_voucher:submit",
            "high",
            "dispatcher",
            "200",
        ),
        (
            "/api/v1/accounting/cogs-runs",
            "get",
            get_accounting_cogs_runs,
            "CogsRun",
            "CogsRun.list",
            "stock_ledger:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/accounting/cogs-runs",
            "post",
            post_accounting_cogs_runs,
            "CogsRun",
            "CogsRun.create",
            "journal_entry:create",
            "high",
            "dispatcher",
            "200",
        ),
        (
            "/api/v1/accounting/grni",
            "get",
            get_accounting_grni,
            "LedgerView",
            "LedgerView.list",
            "purchase_receipt:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/accounting/inventory-reconciliation",
            "get",
            get_accounting_inventory_reconciliation,
            "LedgerView",
            "LedgerView.list",
            "stock_ledger:report",
            "none",
            "none",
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


def test_p3_gl_cost_auth_csrf_permissions_and_dual_scopes(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_cost_env(engine)

    admin = _make_user(
        engine,
        f"cost-admin-{uuid4().hex[:6]}",
        roles=("owner_manager",),
        permissions=_ALL_COST_PERMS,
    )
    viewer = _make_user(engine, f"cost-view-{uuid4().hex[:6]}", roles=("external_viewer",))
    origin_only_name = f"cost-orig-{uuid4().hex[:6]}"
    origin_only = _make_user(
        engine,
        origin_only_name,
        roles=("warehouse_logistics",),
        permissions=_ALL_COST_PERMS,
        warehouse_ids=(seeded["wh_origin"],),
        store_ids=(seeded["store_a"],),
    )
    purchaser_scope_user = _make_user(
        engine,
        f"cost-pur-{uuid4().hex[:6]}",
        roles=("purchaser",),
        permissions=_ALL_COST_PERMS,
    )

    with TestClient(app) as client:
        # 1. 未登录全部 401
        for method, path in [
            ("GET", "/api/v1/accounting/landed-cost-vouchers"),
            ("POST", "/api/v1/accounting/landed-cost-vouchers"),
            ("GET", f"/api/v1/accounting/landed-cost-vouchers/{uuid4()}"),
            ("POST", f"/api/v1/accounting/landed-cost-vouchers/{uuid4()}/submit"),
            ("GET", "/api/v1/accounting/cogs-runs"),
            ("POST", "/api/v1/accounting/cogs-runs"),
            ("GET", "/api/v1/accounting/grni"),
            ("GET", "/api/v1/accounting/inventory-reconciliation"),
        ]:
            resp = client.request(method, path)
            assert resp.status_code == 401

        # 2. Cookie 会话缺少 CSRF 403
        csrf = _login(client, origin_only_name)
        resp_no_csrf = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={"shipmentId": str(seeded["shipment"])},
        )
        assert resp_no_csrf.status_code == 403
        assert resp_no_csrf.json()["code"] == "CSRF_INVALID"
        client.cookies.clear()

        # 3. 无权限 404
        app.dependency_overrides[get_principal] = lambda: viewer
        for method, path, body in [
            ("GET", "/api/v1/accounting/landed-cost-vouchers", None),
            (
                "POST",
                "/api/v1/accounting/landed-cost-vouchers",
                {"shipmentId": str(seeded["shipment"])},
            ),
            ("GET", f"/api/v1/accounting/landed-cost-vouchers/{uuid4()}", None),
            ("POST", f"/api/v1/accounting/landed-cost-vouchers/{uuid4()}/submit", {}),
            ("GET", "/api/v1/accounting/cogs-runs", None),
            ("POST", "/api/v1/accounting/cogs-runs", {"period": "2026-11"}),
            ("GET", "/api/v1/accounting/grni", None),
            ("GET", "/api/v1/accounting/inventory-reconciliation", None),
        ]:
            resp = client.request(method, path, json=body)
            assert resp.status_code == 404

        # 4. 未实现数据范围维度 (purchaser) 全 8 接口立即 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: purchaser_scope_user
        for method, path, body in [
            ("GET", "/api/v1/accounting/landed-cost-vouchers", None),
            (
                "POST",
                "/api/v1/accounting/landed-cost-vouchers",
                {"shipmentId": str(seeded["shipment"])},
            ),
            ("GET", f"/api/v1/accounting/landed-cost-vouchers/{uuid4()}", None),
            ("POST", f"/api/v1/accounting/landed-cost-vouchers/{uuid4()}/submit", {}),
            ("GET", "/api/v1/accounting/cogs-runs", None),
            ("POST", "/api/v1/accounting/cogs-runs", {"period": "2026-11"}),
            ("GET", "/api/v1/accounting/grni", None),
            ("GET", "/api/v1/accounting/inventory-reconciliation", None),
        ]:
            resp = client.request(method, path, json=body)
            assert resp.status_code == 403, f"{method} {path}: {resp.text}"
            assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 5. Admin 创建 LCV 后校验双仓范围 (仅有发出仓无目的仓 -> list过滤, get 404, write 403)
        app.dependency_overrides[get_principal] = lambda: admin
        created = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(seeded["shipment"]),
                "period": "2026-11",
                "basis": "chargeable_weight",
                "charges": [
                    {
                        "chargeType": "freight",
                        "amount": {"amountMinor": 1000000, "currency": "CNY"},
                    }
                ],
            },
        )
        assert created.status_code == 201, created.text
        lcv_id = created.json()["id"]

        app.dependency_overrides[get_principal] = lambda: origin_only
        listed = client.get("/api/v1/accounting/landed-cost-vouchers")
        assert listed.status_code == 200
        assert listed.json()["total"] == 0

        get_denied = client.get(f"/api/v1/accounting/landed-cost-vouchers/{lcv_id}")
        assert get_denied.status_code == 404

        create_denied = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(seeded["shipment"]),
                "period": "2026-11",
                "basis": "qty",
                "charges": [
                    {"chargeType": "freight", "amount": {"amountMinor": 10000, "currency": "CNY"}}
                ],
            },
        )
        assert create_denied.status_code == 403
        assert create_denied.json()["code"] == "DATA_SCOPE_DENIED"

        submit_denied = client.post(
            f"/api/v1/accounting/landed-cost-vouchers/{lcv_id}/submit",
            json={"expectedVersion": 1},
        )
        assert submit_denied.status_code == 403
        assert submit_denied.json()["code"] == "DATA_SCOPE_DENIED"

        # 店铺范围外创建 CogsRun -> 403 DATA_SCOPE_DENIED
        cogs_denied = client.post(
            "/api/v1/accounting/cogs-runs",
            json={"period": "2026-11", "storeId": str(seeded["store_b"])},
        )
        assert cogs_denied.status_code == 403
        assert cogs_denied.json()["code"] == "DATA_SCOPE_DENIED"
        assert csrf != ""
    app.state.database_engine.dispose()


def test_landed_cost_allocation_tail_split_and_validation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_cost_env(engine)
    admin = _make_user(
        engine,
        f"alloc-admin-{uuid4().hex[:6]}",
        roles=("owner_manager",),
        permissions=_ALL_COST_PERMS,
    )
    approver = _make_user(
        engine,
        f"alloc-appr-{uuid4().hex[:6]}",
        roles=("owner_manager",),
        permissions=_ALL_COST_PERMS,
    )

    # 创建一个包含缺重 SKU 的运单用于 A-ACC-05 测试
    now = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
    nw_shipment_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Shipment(
                id=nw_shipment_id,
                carrier_id=seeded["carrier"],
                origin_warehouse_id=seeded["wh_origin"],
                destination_warehouse_id=seeded["wh_dest"],
                status="arrived",
                eta=date(2026, 11, 18),
                last_tracking_at=now,
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            ShipmentLine(
                id=uuid4(),
                shipment_id=nw_shipment_id,
                line_no=1,
                internal_sku="SKU-COST-NW",
                qty=5,
                batch_id=None,
                move_amount_minor=None,
            )
        )
        # 一条未审批的手工日汇率 (不应被采纳)
        session.add(
            FxRateDaily(
                id=uuid4(),
                rate_date=date(2026, 11, 15),
                from_ccy="EUR",
                to_ccy="CNY",
                rate_num=78000,
                rate_den=10000,
                source="manual",
                status="pending",
                requested_by=admin.user_id,
                approved_by=None,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin

        # A-ACC-03 + A-ACC-04: 等权 (20000g vs 20000g) 分摊 1,200,001 -> 600,001 / 600,000
        # 第一行 10 件已售 4 件 -> toCogs=round_half_up(600001*4/10)=240000, toStock=360001
        res_tail = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(seeded["shipment"]),
                "period": "2026-11",
                "basis": "chargeable_weight",
                "charges": [
                    {"chargeType": "freight", "amount": {"amountMinor": 1200001, "currency": "CNY"}}
                ],
            },
        )
        assert res_tail.status_code == 201, res_tail.text
        tail_body = res_tail.json()
        assert tail_body["status"] == "draft"
        assert tail_body["totalCost"] == {"amountMinor": 1200001, "currency": "CNY"}
        assert tail_body["tailDifference"] == {"amountMinor": -1, "currency": "CNY"}
        assert len(tail_body["lines"]) == 2
        line0, line1 = tail_body["lines"]
        assert line0["allocated"] == {"amountMinor": 600001, "currency": "CNY"}
        assert line0["toCogs"] == {"amountMinor": 240000, "currency": "CNY"}
        assert line0["toStock"] == {"amountMinor": 360001, "currency": "CNY"}
        assert line0["tailFlag"] is False
        assert line1["allocated"] == {"amountMinor": 600000, "currency": "CNY"}
        assert line1["toCogs"] == {"amountMinor": 0, "currency": "CNY"}
        assert line1["toStock"] == {"amountMinor": 600000, "currency": "CNY"}
        assert line1["tailFlag"] is True

        # 单行 A-ACC-04 精确拆分: 10 件已售 4 件分摊 1,000,000 -> toCogs=400,000, toStock=600,000
        res_split = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(seeded["shipment"]),
                "period": "2026-11",
                "basis": "chargeable_weight",
                "charges": [
                    {"chargeType": "duty", "amount": {"amountMinor": 1000000, "currency": "CNY"}}
                ],
                "lines": [
                    {
                        "internalSku": "SKU-COST-A",
                        "batchId": str(seeded["batch_a"]),
                        "qtyTotal": 10,
                        "qtySold": 4,
                    }
                ],
            },
        )
        assert res_split.status_code == 201, res_split.text
        split_line = res_split.json()["lines"][0]
        assert split_line["toCogs"] == {"amountMinor": 400000, "currency": "CNY"}
        assert split_line["toStock"] == {"amountMinor": 600000, "currency": "CNY"}

        # uuid_text_match 列表搜索 (不带连字符片段也能命中)
        compact_q = tail_body["id"].replace("-", "")[:12]
        search_res = client.get(f"/api/v1/accounting/landed-cost-vouchers?q={compact_q}")
        assert search_res.status_code == 200
        assert search_res.json()["total"] == 1
        assert search_res.json()["items"][0]["id"] == tail_body["id"]

        # A-ACC-05: 缺重 SKU 整单拒绝 422, 不留半张单据
        before_count = 0
        with Session(engine) as session:
            before_count = int(session.scalar(select(func.count(LandedCostVoucher.id))) or 0)
        res_nw = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(nw_shipment_id),
                "period": "2026-11",
                "basis": "chargeable_weight",
                "charges": [
                    {"chargeType": "freight", "amount": {"amountMinor": 500000, "currency": "CNY"}}
                ],
            },
        )
        assert res_nw.status_code == 422
        assert res_nw.json()["details"]["rule"] == "ALLOCATION_WEIGHT_INVALID"
        with Session(engine) as session:
            after_count = int(session.scalar(select(func.count(LandedCostVoucher.id))) or 0)
            assert after_count == before_count

        # A-ACC-06: 外币缺少已审批日汇率拒绝 422; 补入已审批日汇率后成功折算
        res_nofx = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(seeded["shipment"]),
                "period": "2026-11",
                "basis": "qty",
                "charges": [
                    {"chargeType": "freight", "amount": {"amountMinor": 1000000, "currency": "EUR"}}
                ],
            },
        )
        assert res_nofx.status_code == 422
        assert res_nofx.json()["details"]["rule"] == "FX_RATE_REQUIRED"

        with Session(engine) as session, session.begin():
            session.add(
                FxRateDaily(
                    id=uuid4(),
                    rate_date=date(2026, 11, 16),
                    from_ccy="EUR",
                    to_ccy="CNY",
                    rate_num=78500,
                    rate_den=10000,
                    source="manual",
                    status="approved",
                    requested_by=admin.user_id,
                    approved_by=approver.user_id,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        res_fx = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(seeded["shipment"]),
                "period": "2026-11",
                "basis": "qty",
                "charges": [
                    {
                        "chargeType": "freight",
                        "amount": {"amountMinor": 1000000, "currency": "EUR"},
                        "rateDate": "2026-11-16",
                    }
                ],
            },
        )
        assert res_fx.status_code == 201, res_fx.text
        assert res_fx.json()["totalCost"] == {"amountMinor": 7850000, "currency": "CNY"}

    app.state.database_engine.dispose()


def test_landed_cost_submit_approval_voucher_and_stock_posting(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_cost_env(engine)
    submitter = _make_user(
        engine,
        f"lcv-sub-{uuid4().hex[:6]}",
        roles=("warehouse_logistics",),
        permissions=_ALL_COST_PERMS,
        warehouse_ids=(seeded["wh_origin"], seeded["wh_dest"]),
    )
    approver = _make_user(
        engine, f"lcv-app-{uuid4().hex[:6]}", roles=("finance",), permissions=_ALL_COST_PERMS
    )

    now = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="landedcostvoucher",
                version=1,
                steps_json=[{"kind": "role", "role": "finance"}],
                enabled=True,
                updated_by=approver.user_id,
                updated_at=now,
            )
        )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: submitter
        created = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(seeded["shipment"]),
                "period": "2026-11",
                "basis": "chargeable_weight",
                "charges": [
                    {"chargeType": "freight", "amount": {"amountMinor": 1200001, "currency": "CNY"}}
                ],
            },
        )
        assert created.status_code == 201, created.text
        lcv_id = created.json()["id"]

        # 记录审批前的库存余额
        with Session(engine) as session:
            bal_a_before = session.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_dest"],
                    StockBalance.internal_sku == "SKU-COST-A",
                    StockBalance.batch_key == str(seeded["batch_a"]),
                )
            )
            assert bal_a_before is not None
            amt_a_before = to_amount_minor(bal_a_before.balance_amount_minor)
            qty_a_before = bal_a_before.on_hand
            bal_b_before = session.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_dest"],
                    StockBalance.internal_sku == "SKU-COST-B",
                    StockBalance.batch_key == str(seeded["batch_b"]),
                )
            )
            assert bal_b_before is not None
            amt_b_before = to_amount_minor(bal_b_before.balance_amount_minor)

        # 乐观锁版本冲突 409
        conflict_res = client.post(
            f"/api/v1/accounting/landed-cost-vouchers/{lcv_id}/submit",
            json={"expectedVersion": 99},
        )
        assert conflict_res.status_code == 409

        # 提交审批 -> 进入 pending, 审批前零凭证、零库存改动
        sub_res = client.post(
            f"/api/v1/accounting/landed-cost-vouchers/{lcv_id}/submit",
            json={"expectedVersion": 1},
        )
        assert sub_res.status_code == 200, sub_res.text
        sub_body = sub_res.json()
        assert sub_body["applied"] is False
        assert sub_body["status"] == "pending"
        approval_id = sub_body["approvalId"]

        detail_pending = client.get(f"/api/v1/accounting/landed-cost-vouchers/{lcv_id}")
        assert detail_pending.status_code == 200
        assert detail_pending.json()["status"] == "pending"

        with Session(engine) as session:
            assert session.scalar(select(func.count(Voucher.id))) == 0
            assert (
                session.scalar(
                    select(func.count(StockMovement.id)).where(
                        StockMovement.source_type == "landed_cost_voucher"
                    )
                )
                == 0
            )

        # 职责分离: 提交人不能自审
        self_approve = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "comment": "self"},
        )
        assert self_approve.status_code == 404
        assert self_approve.json()["code"] == "FORBIDDEN"

        # 财务主管批准 -> 触发 write_service 建凭证并过账 + 追加 StockBalance/StockMovement
        app.dependency_overrides[get_principal] = lambda: approver
        approve_res = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "comment": "ok"},
        )
        assert approve_res.status_code == 200, approve_res.text
        assert approve_res.json()["status"] == "approved"

        # 全新 Session 核实持久化状态、凭证分录与台账流水
        with Session(engine) as session:
            lcv_row = session.get(LandedCostVoucher, UUID(lcv_id))
            assert lcv_row is not None
            assert lcv_row.status == "posted"
            assert lcv_row.docstatus == 1
            assert lcv_row.version == 2
            assert lcv_row.voucher_id is not None

            voucher = session.get(Voucher, lcv_row.voucher_id)
            assert voucher is not None
            assert voucher.state == "posted"
            assert voucher.docstatus == 1
            assert voucher.source_type == "landed_cost_voucher"
            v_lines = list(
                session.scalars(
                    select(VoucherLine)
                    .where(VoucherLine.voucher_id == voucher.id)
                    .order_by(VoucherLine.line_no)
                )
            )
            by_acc = {line.account_key: line for line in v_lines}
            # to_stock = 360001 + 600000 = 960001, to_cogs = 240000, total = 1200001
            assert to_amount_minor(by_acc["inventory"].debit) == 960001
            assert to_amount_minor(by_acc["cogs"].debit) == 240000
            assert to_amount_minor(by_acc["landed_cost_clearing"].credit) == 1200001

            bal_a_after = session.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_dest"],
                    StockBalance.internal_sku == "SKU-COST-A",
                    StockBalance.batch_key == str(seeded["batch_a"]),
                )
            )
            assert bal_a_after is not None
            assert bal_a_after.on_hand == qty_a_before
            assert to_amount_minor(bal_a_after.balance_amount_minor) == amt_a_before + 360001

            bal_b_after = session.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_dest"],
                    StockBalance.internal_sku == "SKU-COST-B",
                    StockBalance.batch_key == str(seeded["batch_b"]),
                )
            )
            assert bal_b_after is not None
            assert to_amount_minor(bal_b_after.balance_amount_minor) == amt_b_before + 600000

            lcv_movements = list(
                session.scalars(
                    select(StockMovement).where(
                        StockMovement.source_type == "landed_cost_voucher",
                        StockMovement.source_id == lcv_row.id,
                    )
                )
            )
            assert len(lcv_movements) == 2
            assert all(mv.qty_delta == 0 for mv in lcv_movements)
            assert sum(to_amount_minor(mv.value_delta_minor) for mv in lcv_movements) == 960001

        # 已过账不可重复提交
        app.dependency_overrides[get_principal] = lambda: submitter
        resubmit = client.post(
            f"/api/v1/accounting/landed-cost-vouchers/{lcv_id}/submit",
            json={"expectedVersion": 2},
        )
        assert resubmit.status_code == 409

        # 智能体调用新建只进入 awaiting_initiator 且不落表
        agent = Principal(
            user_id=submitter.user_id,
            roles=submitter.roles,
            actor_type=ActorType.AGENT,
            agent_id="cost-agent",
            on_behalf_of=submitter.user_id,
            channel="mcp",
        )
        app.dependency_overrides[get_principal] = lambda: agent
        agent_create = client.post(
            "/api/v1/accounting/landed-cost-vouchers",
            json={
                "shipmentId": str(seeded["shipment"]),
                "period": "2026-11",
                "basis": "qty",
                "charges": [
                    {"chargeType": "freight", "amount": {"amountMinor": 10000, "currency": "CNY"}}
                ],
            },
        )
        assert agent_create.status_code == 201
        assert agent_create.json()["applied"] is False
        with Session(engine) as session:
            assert session.scalar(select(func.count(LandedCostVoucher.id))) == 1

    app.state.database_engine.dispose()


def test_cogs_run_create_list_approval_and_idempotency(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_cost_env(engine)
    accountant = _make_user(
        engine,
        f"cogs-acct-{uuid4().hex[:6]}",
        roles=("owner_manager",),
        permissions=_ALL_COST_PERMS,
    )
    other_user = _make_user(
        engine,
        f"cogs-other-{uuid4().hex[:6]}",
        roles=("owner_manager",),
        permissions=_ALL_COST_PERMS,
    )
    agent = Principal(
        user_id=accountant.user_id,
        roles=accountant.roles,
        actor_type=ActorType.AGENT,
        agent_id="cogs-agent",
        on_behalf_of=accountant.user_id,
        channel="mcp",
    )

    now = datetime(2026, 11, 16, 8, 0, tzinfo=UTC)
    so_b_id = uuid4()
    with Session(engine) as session, session.begin():
        # 给 store_b 准备出库流水 + 调拨出库流水 (调拨不应计入 COGS)
        session.add(
            SalesOrder(
                id=so_b_id,
                store_id=seeded["store_b"],
                warehouse_id=seeded["wh_dest"],
                order_no="ORD-B-001",
                status="shipped",
                ordered_at=now,
                shipped_at=now,
                currency="GBP",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_dest"],
            internal_sku="SKU-COST-NW",
            batch_id=None,
            qty_delta=5,
            value_delta_minor=1500000,
            source_type="inventory_doc_in",
            source_id=uuid4(),
            posted_at=now,
        )
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_dest"],
            internal_sku="SKU-COST-NW",
            batch_id=None,
            qty_delta=-2,
            value_delta_minor=None,
            source_type="sales_order_ship",
            source_id=so_b_id,
            posted_at=now,
        )
        # 一条非 COGS 调拨出库 (不应计入 COGS)
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_dest"],
            internal_sku="SKU-COST-B",
            batch_id=seeded["batch_b"],
            qty_delta=-2,
            value_delta_minor=None,
            source_type="shipment_depart",
            source_id=uuid4(),
            posted_at=now,
        )
        # 2026-10 已结账期间
        session.add(
            AccountingPeriod(
                id=uuid4(),
                period="2026-10",
                status="closed",
                checklist_json=[],
                closed_by=accountant.user_id,
                closed_at=now,
                closing_voucher_id=None,
                reopen_request_id=None,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )

    with TestClient(app) as client:
        # 1. 真人运行 store_a 的 2026-11 结转 (seed 中 SKU-COST-A 10件 7,200,000 出 4件 = 2,880,000)
        app.dependency_overrides[get_principal] = lambda: accountant
        idem_key = f"cogs-idem-{uuid4().hex[:8]}"
        res_a = client.post(
            "/api/v1/accounting/cogs-runs",
            headers={"Idempotency-Key": idem_key},
            json={"period": "2026-11", "storeId": str(seeded["store_a"])},
        )
        assert res_a.status_code == 200, res_a.text
        body_a = res_a.json()
        assert body_a["status"] == "vouchered"
        assert body_a["totalCost"] == {"amountMinor": 2880000, "currency": "CNY"}
        assert body_a["voucherId"] is not None

        # 幂等重放: 同人同键同体 -> 返回相同结果
        replay_a = client.post(
            "/api/v1/accounting/cogs-runs",
            headers={"Idempotency-Key": idem_key},
            json={"period": "2026-11", "storeId": str(seeded["store_a"])},
        )
        assert replay_a.status_code == 200
        assert replay_a.json()["id"] == body_a["id"]

        # 同键不同体 -> 409
        conflict_idem = client.post(
            "/api/v1/accounting/cogs-runs",
            headers={"Idempotency-Key": idem_key},
            json={"period": "2026-11", "storeId": str(seeded["store_b"])},
        )
        assert conflict_idem.status_code == 409

        # 他人使用同一 Idempotency-Key 独立执行 (不回放首次结果, 也不返回 404)
        app.dependency_overrides[get_principal] = lambda: other_user
        other_same_key = client.post(
            "/api/v1/accounting/cogs-runs",
            headers={"Idempotency-Key": idem_key},
            json={"period": "2026-11", "storeId": str(seeded["store_a"])},
        )
        # 独立执行并命中 "期间 2026-11 已存在成本结转运行" -> 409 ILLEGAL_TRANSITION (非回放 200)
        assert other_same_key.status_code == 409
        assert other_same_key.json()["code"] == "ILLEGAL_TRANSITION"

        # 2. 已结账期间拒绝 409
        app.dependency_overrides[get_principal] = lambda: accountant
        closed_res = client.post(
            "/api/v1/accounting/cogs-runs",
            json={"period": "2026-10", "storeId": str(seeded["store_a"])},
        )
        assert closed_res.status_code == 409
        assert closed_res.json()["code"] == "PERIOD_CLOSED"

        # 3. 无出库流水期间拒绝 422
        empty_res = client.post(
            "/api/v1/accounting/cogs-runs",
            json={"period": "2026-09", "storeId": str(seeded["store_a"])},
        )
        assert empty_res.status_code == 422

        # 4. Agent 运行 store_b -> awaiting_initiator, 确认前零落库
        app.dependency_overrides[get_principal] = lambda: agent
        agent_res = client.post(
            "/api/v1/accounting/cogs-runs",
            json={"period": "2026-11", "storeId": str(seeded["store_b"])},
        )
        assert agent_res.status_code == 200, agent_res.text
        assert agent_res.json()["applied"] is False
        assert agent_res.json()["status"] == "awaiting_initiator"
        approval_id = agent_res.json()["approvalId"]

        with Session(engine) as session:
            assert session.scalar(select(func.count(CogsRun.id))) == 1

        # 发起人本人确认 -> 生成 store_b COGS 运行 (2/5 * 1,500,000 = 600,000, 排除 shipment_depart)
        app.dependency_overrides[get_principal] = lambda: accountant
        confirm_res = client.post(
            f"/api/v1/approvals/{approval_id}/initiator-confirm",
            json={"confirmed": True},
        )
        assert confirm_res.status_code == 200, confirm_res.text

        listed = client.get("/api/v1/accounting/cogs-runs?sort=createdAt")
        assert listed.status_code == 200
        assert listed.json()["total"] == 2
        totals = {
            item["storeId"]: item["totalCost"]["amountMinor"] for item in listed.json()["items"]
        }
        assert totals[str(seeded["store_a"])] == 2880000
        assert totals[str(seeded["store_b"])] == 600000

        with Session(engine) as session:
            # 校验凭证分录 Dr cogs / Cr inventory
            runs = list(session.scalars(select(CogsRun)))
            for run in runs:
                assert run.voucher_id is not None
                voucher = session.get(Voucher, run.voucher_id)
                assert voucher is not None
                assert voucher.state == "draft"
                lines = list(
                    session.scalars(
                        select(VoucherLine)
                        .where(VoucherLine.voucher_id == voucher.id)
                        .order_by(VoucherLine.line_no)
                    )
                )
                assert len(lines) == 2
                assert lines[0].account_key == "cogs"
                assert lines[0].debit == run.total_cost
                assert lines[1].account_key == "inventory"
                assert lines[1].credit == run.total_cost
            # 审计记录含 agent 与 on_behalf_of
            audits = list(
                session.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "CogsRun.create",
                        AuditLog.actor_type == "agent",
                    )
                )
            )
            assert any(item.on_behalf_of == str(accountant.user_id) for item in audits)

    app.state.database_engine.dispose()


def test_grni_and_inventory_reconciliation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_cost_env(engine)
    admin = _make_user(
        engine,
        f"rec-admin-{uuid4().hex[:6]}",
        roles=("owner_manager",),
        permissions=_ALL_COST_PERMS,
    )
    approver = _make_user(
        engine, f"rec-appr-{uuid4().hex[:6]}", roles=("owner_manager",), permissions=_ALL_COST_PERMS
    )
    wh_a_only = _make_user(
        engine,
        f"rec-wha-{uuid4().hex[:6]}",
        roles=("warehouse_logistics",),
        permissions=_ALL_COST_PERMS,
        warehouse_ids=(seeded["wh_dest"],),
        store_ids=(seeded["store_a"],),
    )

    now = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)
    rec_partial_id = uuid4()
    rec_open_id = uuid4()
    rec_cleared_id = uuid4()

    with Session(engine) as session, session.begin():
        po_id = uuid4()
        po_line_id = uuid4()
        session.add(
            PurchaseOrder(
                id=po_id,
                supplier_id=seeded["supplier"],
                warehouse_id=seeded["wh_dest"],
                currency="CNY",
                fx_rate=None,
                status="partially_received",
                total_amount=Decimal("2000.0000"),
                base_total_amount=Decimal("2000.0000"),
                origin="human",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        session.add(
            PurchaseOrderLine(
                id=po_line_id,
                po_id=po_id,
                line_no=1,
                internal_sku="SKU-COST-A",
                qty=20,
                received_qty=12,
                returned_qty=0,
                unit_price="100.0000",
                expected_at=now,
                line_amount=Decimal("2000.0000"),
                base_line_amount=Decimal("2000.0000"),
            )
        )
        session.flush()
        session.add_all(
            [
                PurchaseReceipt(
                    id=rec_partial_id,
                    po_id=po_id,
                    supplier_id=seeded["supplier"],
                    warehouse_id=seeded["wh_dest"],
                    status="confirmed",
                    occurred_at=now,
                    currency="CNY",
                    total_amount=Decimal("720.0000"),
                    base_total_amount=Decimal("720.0000"),
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                PurchaseReceipt(
                    id=rec_open_id,
                    po_id=po_id,
                    supplier_id=seeded["supplier"],
                    warehouse_id=seeded["wh_other"],
                    status="confirmed",
                    occurred_at=now,
                    currency="CNY",
                    total_amount=Decimal("500.0000"),
                    base_total_amount=Decimal("500.0000"),
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                PurchaseReceipt(
                    id=rec_cleared_id,
                    po_id=po_id,
                    supplier_id=seeded["supplier"],
                    warehouse_id=seeded["wh_dest"],
                    status="confirmed",
                    occurred_at=now,
                    currency="CNY",
                    total_amount=Decimal("300.0000"),
                    base_total_amount=Decimal("300.0000"),
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        session.flush()
        session.add(
            PurchaseReceiptLine(
                id=uuid4(),
                receipt_id=rec_partial_id,
                po_line_id=po_line_id,
                line_no=1,
                internal_sku="SKU-COST-A",
                qty=7,
                line_amount=Decimal("720.0000"),
                base_line_amount=Decimal("720.0000"),
            )
        )
        session.flush()

        # 生成已过账 GRNI 冲销凭证 (冲 rec_partial 200.0000 元, 全冲 rec_cleared 300.0000 元)
        accounts = resolve_posting_accounts(allow_placeholder=False)
        grni_acc = accounts["grni"]
        ap_acc = accounts["ap"]
        v_grni = create_balanced_voucher_draft(
            session,
            store_id=None,
            period="2026-11",
            source_type="purchase_invoice",
            source_id=str(po_id),
            currency="CNY",
            origin="human",
            created_by=str(admin.user_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=(
                VoucherLineDraft(
                    1,
                    grni_acc.key,
                    grni_acc.code,
                    grni_acc.name,
                    Decimal("200.0000"),
                    Decimal("0"),
                    "部分票到冲暂估",
                    str(rec_partial_id),
                ),
                VoucherLineDraft(
                    2,
                    grni_acc.key,
                    grni_acc.code,
                    grni_acc.name,
                    Decimal("300.0000"),
                    Decimal("0"),
                    "全额票到冲暂估",
                    str(rec_cleared_id),
                ),
                VoucherLineDraft(
                    3,
                    ap_acc.key,
                    ap_acc.code,
                    ap_acc.name,
                    Decimal("0"),
                    Decimal("500.0000"),
                    "应付账款",
                    str(po_id),
                ),
            ),
            allow_closed_period=False,
            provenance_json=None,
        )
        # 模拟一个已批准审批用于过账
        from crosserp.db.schema import Approval

        appr_row = Approval(
            id=uuid4(),
            target_type="Voucher",
            target_id=str(v_grni.id),
            state="approved",
            payload_hash="test",
            requested_by=str(admin.user_id),
            requested_at=now,
            approver=str(approver.user_id),
            decided_at=now,
            version=1,
            approval_type="voucher",
            risk_tier="high",
            actor_type="human",
        )
        session.add(appr_row)
        session.flush()
        post_approved_voucher(
            session, voucher_id=v_grni.id, approval=appr_row, allow_closed_period=False
        )

        # 未过账草稿凭证不得计入 GRNI 冲销和库存总账核对
        create_balanced_voucher_draft(
            session,
            store_id=None,
            period="2026-11",
            source_type="purchase_invoice_draft",
            source_id=str(rec_open_id),
            currency="CNY",
            origin="human",
            created_by=str(admin.user_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=(
                VoucherLineDraft(
                    1,
                    grni_acc.key,
                    grni_acc.code,
                    grni_acc.name,
                    Decimal("500.0000"),
                    Decimal("0"),
                    "未过账冲暂估",
                    str(rec_open_id),
                ),
                VoucherLineDraft(
                    2,
                    ap_acc.key,
                    ap_acc.code,
                    ap_acc.name,
                    Decimal("0"),
                    Decimal("500.0000"),
                    "未过账应付",
                    str(rec_open_id),
                ),
            ),
            allow_closed_period=False,
            provenance_json=None,
        )

        # 库存台账总余额 = 4,320,000 + 5,000,000 = 9,320,000; 在途仓放入 100,000 -> 共 9,420,000
        post_stock_movement(
            session,
            warehouse_id=TRANSIT_WAREHOUSE_ID,
            internal_sku="SKU-COST-B",
            batch_id=seeded["batch_b"],
            qty_delta=1,
            value_delta_minor=100000,
            source_type="shipment_depart_in_transit",
            source_id=uuid4(),
            posted_at=now,
        )
        # 写入已过账库存科目凭证: 1405 = 9,320,000, 1402 = 100,000 (完全匹配)
        inv_acc = accounts["inventory"]
        transit_acc = accounts["inventory_in_transit"]
        v_inv = create_balanced_voucher_draft(
            session,
            store_id=None,
            period="2026-11",
            source_type="stock_init",
            source_id="recon-match",
            currency="CNY",
            origin="human",
            created_by=str(admin.user_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=(
                VoucherLineDraft(
                    1,
                    inv_acc.key,
                    inv_acc.code,
                    inv_acc.name,
                    Decimal("932.0000"),
                    Decimal("0"),
                    "库存商品入账",
                    "recon-match",
                ),
                VoucherLineDraft(
                    2,
                    transit_acc.key,
                    transit_acc.code,
                    transit_acc.name,
                    Decimal("10.0000"),
                    Decimal("0"),
                    "在途物资入账",
                    "recon-match",
                ),
                VoucherLineDraft(
                    3,
                    ap_acc.key,
                    ap_acc.code,
                    ap_acc.name,
                    Decimal("0"),
                    Decimal("942.0000"),
                    "应付",
                    "recon-match",
                ),
            ),
            allow_closed_period=False,
            provenance_json=None,
        )
        appr_inv = Approval(
            id=uuid4(),
            target_type="Voucher",
            target_id=str(v_inv.id),
            state="approved",
            payload_hash="test",
            requested_by=str(admin.user_id),
            requested_at=now,
            approver=str(approver.user_id),
            decided_at=now,
            version=1,
            approval_type="voucher",
            risk_tier="high",
            actor_type="human",
        )
        session.add(appr_inv)
        session.flush()
        post_approved_voucher(
            session, voucher_id=v_inv.id, approval=appr_inv, allow_closed_period=False
        )

        # 未过账草稿凭证在 1405 上再加 50.0000, 不得影响 glBalance
        create_balanced_voucher_draft(
            session,
            store_id=None,
            period="2026-11",
            source_type="stock_init_draft",
            source_id="recon-draft",
            currency="CNY",
            origin="human",
            created_by=str(admin.user_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=(
                VoucherLineDraft(
                    1,
                    inv_acc.key,
                    inv_acc.code,
                    inv_acc.name,
                    Decimal("50.0000"),
                    Decimal("0"),
                    "草稿不计入总账核对",
                    "recon-draft",
                ),
                VoucherLineDraft(
                    2,
                    ap_acc.key,
                    ap_acc.code,
                    ap_acc.name,
                    Decimal("0"),
                    Decimal("50.0000"),
                    "草稿应付",
                    "recon-draft",
                ),
            ),
            allow_closed_period=False,
            provenance_json=None,
        )

    with TestClient(app) as client:
        # 1. GRNI 汇总 (含仓库过滤验证)
        app.dependency_overrides[get_principal] = lambda: admin
        grni_all = client.get("/api/v1/accounting/grni")
        assert grni_all.status_code == 200, grni_all.text
        assert grni_all.json()["total"] == 2
        by_id = {item["id"]: item for item in grni_all.json()["items"]}
        assert str(rec_cleared_id) not in by_id
        assert by_id[str(rec_partial_id)]["estimatedAmount"]["amountMinor"] == 7200000
        assert by_id[str(rec_partial_id)]["invoicedAmount"]["amountMinor"] == 2000000
        assert by_id[str(rec_partial_id)]["balanceAmount"]["amountMinor"] == 5200000
        assert by_id[str(rec_partial_id)]["status"] == "partial"
        assert by_id[str(rec_open_id)]["balanceAmount"]["amountMinor"] == 5000000
        assert by_id[str(rec_open_id)]["status"] == "open"

        app.dependency_overrides[get_principal] = lambda: wh_a_only
        grni_scoped = client.get("/api/v1/accounting/grni")
        assert grni_scoped.status_code == 200
        assert grni_scoped.json()["total"] == 1
        assert grni_scoped.json()["items"][0]["id"] == str(rec_partial_id)

        # 2. 库存总账核对 (先完全一致, 再制造 1 万分位差异验证 A-ACC-11)
        app.dependency_overrides[get_principal] = lambda: admin
        recon_ok = client.get("/api/v1/accounting/inventory-reconciliation")
        assert recon_ok.status_code == 200, recon_ok.text
        ok_body = recon_ok.json()
        assert ok_body["summary"]["ledgerBalance"] == {"amountMinor": 9420000, "currency": "CNY"}
        assert ok_body["summary"]["glBalance"] == {"amountMinor": 9420000, "currency": "CNY"}
        assert ok_body["summary"]["difference"] == {"amountMinor": 0, "currency": "CNY"}
        assert ok_body["summary"]["balanced"] is True

        # A-ACC-11: 制造台账与科目差 1
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_dest"],
                internal_sku="SKU-COST-B",
                batch_id=seeded["batch_b"],
                qty_delta=1,
                value_delta_minor=1,
                source_type="inventory_doc_in",
                source_id=uuid4(),
                posted_at=now,
            )

        recon_diff = client.get("/api/v1/accounting/inventory-reconciliation")
        assert recon_diff.status_code == 200, recon_diff.text
        diff_body = recon_diff.json()
        assert diff_body["summary"]["ledgerBalance"]["amountMinor"] == 9420001
        assert diff_body["summary"]["glBalance"]["amountMinor"] == 9420000
        assert diff_body["summary"]["difference"] == {"amountMinor": 1, "currency": "CNY"}
        assert diff_body["summary"]["balanced"] is False
        inv_row = next(item for item in diff_body["items"] if item["accountKey"] == "inventory")
        assert inv_row["difference"] == {"amountMinor": 1, "currency": "CNY"}
        assert inv_row["balanced"] is False

    app.state.database_engine.dispose()
