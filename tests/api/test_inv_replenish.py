"""P2-02-plan 补货计划 6 接口、inputHash 算法、组合装展开、预警联调与 24h 撤销测试."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.inv_replenishment import (
    get_inventory_replenishment_plans,
    get_inventory_replenishment_plans_by_id,
    get_inventory_replenishment_plans_latest,
    patch_inventory_replenishment_plans_by_id_lines_by_line_id,
    post_inventory_replenishment_plans,
    post_inventory_replenishment_plans_by_id_lines_by_line_id_convert,
)
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    Bundle,
    Carrier,
    DemandFactor,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    InventoryDoc,
    InventoryDocLine,
    Job,
    Notification,
    PurchaseOrder,
    PurchaseOrderLine,
    ReplenishmentPlanLine,
    SalesOrder,
    SalesOrderLine,
    Shipment,
    ShipmentLine,
    Sku,
    Store,
    Supplier,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.platform.permissions import DefaultPermissionService
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[tuple[str, str], ...] = (),
    store_ids: list[UUID] | None = None,
    warehouse_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime(2026, 11, 28, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Replenish-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect=effect,
                    reason="replenishment api test",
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
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        if warehouse_ids is not None:
            for wh_id in warehouse_ids:
                session.add(
                    UserWarehouseGrant(
                        user_id=user.id,
                        warehouse_id=wh_id,
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Replenish-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_fixtures(engine: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    wh_a = Warehouse(
        id=uuid4(),
        name="华南补货A仓",
        kind="domestic",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_b = Warehouse(
        id=uuid4(),
        name="美西补货B仓",
        kind="overseas",
        country="US",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_transit = Warehouse(
        id=uuid4(),
        name="补货在途测试仓",
        kind="transit",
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
        name="美区店铺A",
        platform="amazon",
        marketplace="US",
        currency="USD",
        legal_entity="CN-01",
    )
    sku_a = Sku(
        id=uuid4(),
        store_id=store_a.id,
        platform_sku="PLT-RP-A",
        internal_sku="SKU-RP-A",
        title="补货主子件A",
        active=True,
        created_at=now,
        updated_at=now,
    )
    sku_b = Sku(
        id=uuid4(),
        store_id=store_a.id,
        platform_sku="PLT-RP-B",
        internal_sku="SKU-RP-B",
        title="补货超储件B",
        active=True,
        created_at=now,
        updated_at=now,
    )
    sku_parent = Sku(
        id=uuid4(),
        store_id=store_a.id,
        platform_sku="PLT-RP-PARENT",
        internal_sku="SKU-RP-PARENT",
        title="组合装父件",
        active=True,
        created_at=now,
        updated_at=now,
    )
    bundle = Bundle(
        id=uuid4(),
        bundle_sku="SKU-RP-PARENT",
        components_json=[{"internalSku": "SKU-RP-A", "qty": 2}],
        active=True,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    sup_cny = Supplier(
        id=uuid4(),
        name="深圳优质CNY供应商",
        currency="CNY",
        status="active",
        aliases_json=[],
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    sup_usd = Supplier(
        id=uuid4(),
        name="海外USD供应商",
        currency="USD",
        status="active",
        aliases_json=[],
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    sup_draft = Supplier(
        id=uuid4(),
        name="草稿供应商",
        currency="CNY",
        status="draft",
        aliases_json=[],
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([wh_a, wh_b, wh_transit, store_a, bundle, sup_cny, sup_usd, sup_draft])
        session.flush()
        session.add_all([sku_a, sku_b, sku_parent])
    return {
        "wh_a": wh_a.id,
        "wh_b": wh_b.id,
        "wh_transit": wh_transit.id,
        "store_a": store_a.id,
        "sku_a": "SKU-RP-A",
        "sku_b": "SKU-RP-B",
        "sku_parent": "SKU-RP-PARENT",
        "sup_cny": sup_cny.id,
        "sup_usd": sup_usd.id,
        "sup_draft": sup_draft.id,
    }


def test_inv_replenish_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/inventory/replenishment/plans",
            "get",
            get_inventory_replenishment_plans,
            "ReplenishmentPlan",
            "ReplenishmentPlan.list",
            "material_request:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/replenishment/plans",
            "post",
            post_inventory_replenishment_plans,
            "ReplenishmentPlan",
            "ReplenishmentPlan.create",
            "material_request:create",
            "low",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/replenishment/plans/latest",
            "get",
            get_inventory_replenishment_plans_latest,
            "ReplenishmentPlan",
            "ReplenishmentPlan.read_latest",
            "material_request:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/replenishment/plans/{id}",
            "get",
            get_inventory_replenishment_plans_by_id,
            "ReplenishmentPlan",
            "ReplenishmentPlan.get",
            "material_request:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/replenishment/plans/{id}/lines/{lineId}",
            "patch",
            patch_inventory_replenishment_plans_by_id_lines_by_line_id,
            "ReplenishmentPlan",
            "ReplenishmentPlan.set_lines",
            "material_request:write",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/replenishment/plans/{id}/lines/{lineId}/convert",
            "post",
            post_inventory_replenishment_plans_by_id_lines_by_line_id_convert,
            "ReplenishmentPlan",
            "ReplenishmentPlan.lines_convert",
            "material_request:submit",
            "medium",
            "dispatcher",
        ),
    ]
    for path, method, endpoint, entity, action, permission, risk_tier, idem in expected:
        actual_x = generated[path][method]["x-crosserp"]
        draft_x = draft_paths[path][method]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert actual_x["entity"] == entity == draft_x["entity"] == meta.entity
        assert actual_x["action"] == action == draft_x["action"] == meta.action
        assert actual_x["permission"] == permission == draft_x["permission"] == meta.permission
        assert actual_x["riskTier"] == risk_tier == draft_x["riskTier"] == meta.risk_tier
        assert meta.idempotency == idem

    post_responses = generated["/api/v1/inventory/replenishment/plans"]["post"]["responses"]
    assert "202" in post_responses
    assert "202" in draft_paths["/api/v1/inventory/replenishment/plans"]["post"]["responses"]
    app.state.database_engine.dispose()


def test_inv_replenish_auth_csrf_validation_and_unimplemented_dims(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_fixtures(engine)

    admin_name = f"rp-admin-{uuid4().hex[:8]}"
    viewer_name = f"rp-view-{uuid4().hex[:8]}"
    purchaser_name = f"rp-purch-{uuid4().hex[:8]}"
    _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, viewer_name, roles=("external_viewer",))
    _make_user(engine, purchaser_name, roles=("purchaser",))

    missing_id = str(uuid4())
    valid_body = {"horizonDays": 30, "warehouseIds": [str(seeded["wh_a"])]}

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/inventory/replenishment/plans").status_code == 401
        assert client.get("/api/v1/inventory/replenishment/plans/latest").status_code == 401
        assert client.get(f"/api/v1/inventory/replenishment/plans/{missing_id}").status_code == 401
        assert (
            client.post("/api/v1/inventory/replenishment/plans", json=valid_body).status_code == 401
        )
        assert (
            client.patch(
                f"/api/v1/inventory/replenishment/plans/{missing_id}/lines/{missing_id}",
                json={"expectedVersion": 1, "frozen": True},
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/inventory/replenishment/plans/{missing_id}/lines/{missing_id}/convert",
                json={"expectedVersion": 1, "supplierId": str(seeded["sup_cny"])},
            ).status_code
            == 401
        )

        # 2. CSRF 校验 403
        admin_csrf = _login(client, admin_name)
        assert (
            client.post("/api/v1/inventory/replenishment/plans", json=valid_body).status_code == 403
        )
        assert (
            client.patch(
                f"/api/v1/inventory/replenishment/plans/{missing_id}/lines/{missing_id}",
                json={"expectedVersion": 1, "frozen": True},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/inventory/replenishment/plans/{missing_id}/lines/{missing_id}/convert",
                json={"expectedVersion": 1, "supplierId": str(seeded["sup_cny"])},
            ).status_code
            == 403
        )

        # 3. 校验失败 422 (extra="forbid" / horizonDays / warehouseIds / KIND_TRANSIT_FORBIDDEN)
        assert (
            client.post(
                "/api/v1/inventory/replenishment/plans",
                headers={"X-CSRF-Token": admin_csrf},
                json={**valid_body, "extraField": "forbidden"},
            ).status_code
            == 422
        )
        for bad_horizon in (0, -1, 367, True, "30"):
            assert (
                client.post(
                    "/api/v1/inventory/replenishment/plans",
                    headers={"X-CSRF-Token": admin_csrf},
                    json={"horizonDays": bad_horizon, "warehouseIds": [str(seeded["wh_a"])]},
                ).status_code
                == 422
            )
        for bad_whs in ([], ["   "], [str(seeded["wh_a"]), str(seeded["wh_a"])]):
            assert (
                client.post(
                    "/api/v1/inventory/replenishment/plans",
                    headers={"X-CSRF-Token": admin_csrf},
                    json={"horizonDays": 30, "warehouseIds": bad_whs},
                ).status_code
                == 422
            )
        transit_resp = client.post(
            "/api/v1/inventory/replenishment/plans",
            headers={"X-CSRF-Token": admin_csrf},
            json={"horizonDays": 30, "warehouseIds": [str(seeded["wh_transit"])]},
        )
        assert transit_resp.status_code == 422
        assert transit_resp.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 4. 不存在 404 (非法 UUID 与不存在 UUID)
        for bad_id in (missing_id, "not-a-uuid"):
            assert client.get(f"/api/v1/inventory/replenishment/plans/{bad_id}").status_code == 404
            assert (
                client.post(
                    "/api/v1/inventory/replenishment/plans",
                    headers={"X-CSRF-Token": admin_csrf},
                    json={"horizonDays": 30, "warehouseIds": [bad_id]},
                ).status_code
                == 404
            )
            assert (
                client.patch(
                    f"/api/v1/inventory/replenishment/plans/{bad_id}/lines/{missing_id}",
                    headers={"X-CSRF-Token": admin_csrf},
                    json={"expectedVersion": 1, "frozen": True},
                ).status_code
                == 404
            )
            assert (
                client.post(
                    f"/api/v1/inventory/replenishment/plans/{bad_id}/lines/{missing_id}/convert",
                    headers={"X-CSRF-Token": admin_csrf},
                    json={"expectedVersion": 1, "supplierId": str(seeded["sup_cny"])},
                ).status_code
                == 404
            )

        # 5. 无权角色 404
        viewer_csrf = _login(client, viewer_name)
        assert client.get("/api/v1/inventory/replenishment/plans").status_code == 404
        assert client.get("/api/v1/inventory/replenishment/plans/latest").status_code == 404
        assert client.get(f"/api/v1/inventory/replenishment/plans/{missing_id}").status_code == 404
        assert (
            client.post(
                "/api/v1/inventory/replenishment/plans",
                headers={"X-CSRF-Token": viewer_csrf},
                json=valid_body,
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/v1/inventory/replenishment/plans/{missing_id}/lines/{missing_id}",
                headers={"X-CSRF-Token": viewer_csrf},
                json={"expectedVersion": 1, "frozen": True},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/inventory/replenishment/plans/{missing_id}/lines/{missing_id}/convert",
                headers={"X-CSRF-Token": viewer_csrf},
                json={"expectedVersion": 1, "supplierId": str(seeded["sup_cny"])},
            ).status_code
            == 404
        )

        # 6. 未实现维度拦截: purchaser 全 6 接口返回 403 SCOPE_DIMENSION_UNIMPLEMENTED
        purch_csrf = _login(client, purchaser_name)
        for resp in (
            client.get("/api/v1/inventory/replenishment/plans"),
            client.get("/api/v1/inventory/replenishment/plans/latest"),
            client.get(f"/api/v1/inventory/replenishment/plans/{missing_id}"),
            client.post(
                "/api/v1/inventory/replenishment/plans",
                headers={"X-CSRF-Token": purch_csrf},
                json=valid_body,
            ),
            client.patch(
                f"/api/v1/inventory/replenishment/plans/{missing_id}/lines/{missing_id}",
                headers={"X-CSRF-Token": purch_csrf},
                json={"expectedVersion": 1, "frozen": True},
            ),
            client.post(
                f"/api/v1/inventory/replenishment/plans/{missing_id}/lines/{missing_id}/convert",
                headers={"X-CSRF-Token": purch_csrf},
                json={"expectedVersion": 1, "supplierId": str(seeded["sup_cny"])},
            ),
        ):
            assert resp.status_code == 403
            assert resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    app.state.database_engine.dispose()


def test_inv_replenish_algorithm_bundle_input_hash_frozen_and_alert_link(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_fixtures(engine)
    now = datetime.now(UTC)
    today_utc = now.date()

    admin = _make_user(
        engine,
        f"rp-algo-admin-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=(("stock_ledger:read", "allow"),),
    )
    approver = _make_user(engine, f"rp-algo-app-{uuid4().hex[:8]}", roles=("owner_manager",))
    wh_a_user = _make_user(
        engine,
        f"rp-algo-wha-{uuid4().hex[:8]}",
        roles=("store_operator", "warehouse_logistics"),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:create", "allow"),
            ("material_request:write", "allow"),
            ("material_request:submit", "allow"),
            ("stock_ledger:read", "allow"),
        ),
        warehouse_ids=[seeded["wh_a"]],
    )
    empty_wh_user = _make_user(
        engine,
        f"rp-algo-empty-{uuid4().hex[:8]}",
        roles=("store_operator", "warehouse_logistics"),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:create", "allow"),
            ("material_request:write", "allow"),
            ("material_request:submit", "allow"),
        ),
    )

    with Session(engine) as session, session.begin():
        # 1. 近 3 天销量: SKU-RP-A 单卖 14 + 组合装父件销量 7 (*2=14) -> 合计 28 件
        #    avg7=28/7=4, avg14=28/14=2, avg30=28/30
        #    dailyScaled = round_half_up(5000*4 + 3000*2 + 2000*(28/30)) = 27867
        so = SalesOrder(
            id=uuid4(),
            store_id=seeded["store_a"],
            order_no="SO-RP-001",
            ordered_at=now - timedelta(days=2),
            status="pending",
            fulfillment="Merchant",
            warehouse_id=seeded["wh_a"],
            refund_amount_minor=Decimal("0.0000"),
            currency="USD",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(so)
        session.flush()
        session.add_all(
            [
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so.id,
                    line_no=1,
                    internal_sku=seeded["sku_a"],
                    title="子件A",
                    qty=14,
                    currency="USD",
                ),
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so.id,
                    line_no=2,
                    internal_sku=seeded["sku_parent"],
                    title="组合装",
                    qty=7,
                    currency="USD",
                ),
                # SKU-RP-B 近 7 天卖 7 件 -> avg7=1, avg14=0.5, avg30=7/30 -> dailyScaled=6967
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so.id,
                    line_no=3,
                    internal_sku=seeded["sku_b"],
                    title="超储件B",
                    qty=7,
                    currency="USD",
                ),
            ]
        )

        # 2. wh_a 库存与在途/Open PO:
        #    SKU-RP-A: on_hand=10, safetyStock=39 (10 < 39 -> 触发 below_safety)
        #    另加在途头程 +3 + 调拨在途 +2 + Open PO +5 -> supply=20
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku=seeded["sku_a"],
            batch_id=None,
            qty_delta=10,
            value_delta_minor=100_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
            is_sellable=True,
        )
        # SKU-RP-B: safetyStock=10, on_hand=40 (> 3*10=30 -> 触发 overstock)
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku=seeded["sku_b"],
            batch_id=None,
            qty_delta=40,
            value_delta_minor=400_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
            is_sellable=True,
        )

        carrier = Carrier(
            id=uuid4(),
            name="测试承运商",
            status="active",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(carrier)
        session.flush()
        shipment = Shipment(
            id=uuid4(),
            carrier_id=carrier.id,
            origin_warehouse_id=seeded["wh_b"],
            destination_warehouse_id=seeded["wh_a"],
            status="in_transit",
            eta=today_utc + timedelta(days=3),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(shipment)
        session.flush()
        session.add(
            ShipmentLine(
                id=uuid4(),
                shipment_id=shipment.id,
                line_no=1,
                internal_sku=seeded["sku_a"],
                qty=3,
            )
        )
        transfer_doc = InventoryDoc(
            id=uuid4(),
            kind="transfer",
            warehouse_id=None,
            source_warehouse_id=seeded["wh_b"],
            destination_warehouse_id=seeded["wh_a"],
            status="in_transit",
            version=1,
            created_by=admin.user_id,
            created_at=now,
            updated_at=now,
        )
        session.add(transfer_doc)
        session.flush()
        session.add(
            InventoryDocLine(
                id=uuid4(),
                doc_id=transfer_doc.id,
                line_no=1,
                internal_sku=seeded["sku_a"],
                qty=2,
            )
        )
        open_po = PurchaseOrder(
            id=uuid4(),
            supplier_id=seeded["sup_cny"],
            warehouse_id=seeded["wh_a"],
            currency="CNY",
            fx_rate=None,
            status="approved",
            total_amount=Decimal("100.0000"),
            base_total_amount=Decimal("100.0000"),
            origin="human",
            from_plan_line_id=None,
            from_rfq_id=None,
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(open_po)
        session.flush()
        session.add(
            PurchaseOrderLine(
                id=uuid4(),
                po_id=open_po.id,
                line_no=1,
                internal_sku=seeded["sku_a"],
                qty=8,
                received_qty=3,
                returned_qty=0,
                unit_price="12.5000",
                expected_at=now + timedelta(days=5),
                line_amount=Decimal("100.0000"),
                base_line_amount=Decimal("100.0000"),
            )
        )

        # 3. 写入未批准的 draft 需求因子 (绝对不能生效!)
        draft_factor = DemandFactor(
            id=uuid4(),
            scope=f"sku:{seeded['sku_a']}",
            scope_kind="sku",
            scope_target=seeded["sku_a"],
            multiplier="3.0",
            valid_from=today_utc - timedelta(days=1),
            valid_to=today_utc + timedelta(days=10),
            status="draft",
            proposed_by=admin.user_id,
            approved_by=None,
            approved_at=None,
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(draft_factor)

    with TestClient(app) as client:
        # 空仓库范围用户: 读列表为空、latest 404、POST 403
        app.dependency_overrides[get_principal] = lambda: empty_wh_user
        empty_list = client.get("/api/v1/inventory/replenishment/plans")
        assert empty_list.status_code == 200
        assert empty_list.json()["items"] == []
        assert client.get("/api/v1/inventory/replenishment/plans/latest").status_code == 404
        assert (
            client.post(
                "/api/v1/inventory/replenishment/plans",
                json={"horizonDays": 30, "warehouseIds": [str(seeded["wh_a"])]},
            ).status_code
            == 403
        )

        # wh_a 用户对 wh_b 跑计划 -> 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: wh_a_user
        assert (
            client.post(
                "/api/v1/inventory/replenishment/plans",
                json={"horizonDays": 30, "warehouseIds": [str(seeded["wh_b"])]},
            ).status_code
            == 403
        )

        # Admin 跑第一版计划 (包含 wh_a 与 wh_b)
        app.dependency_overrides[get_principal] = lambda: admin
        run1 = client.post(
            "/api/v1/inventory/replenishment/plans",
            headers={"Idempotency-Key": "rp-run-1", "X-Request-ID": "req-rp-run-1"},
            json={
                "horizonDays": 30,
                "warehouseIds": [str(seeded["wh_b"]), str(seeded["wh_a"])],
            },
        )
        assert run1.status_code == 202, run1.text
        job1 = run1.json()
        assert set(job1.keys()) == {
            "id",
            "kind",
            "status",
            "progress",
            "error",
            "resultRef",
            "createdBy",
            "createdAt",
        }
        assert job1["kind"] == "replenishment_plan"
        assert job1["status"] == "succeeded"
        assert job1["progress"] == 1
        plan1_id = job1["resultRef"]

        # 验证 GET /plans/{id} 与规范 SHA-256 inputHash 精确匹配
        p1_resp = client.get(f"/api/v1/inventory/replenishment/plans/{plan1_id}")
        assert p1_resp.status_code == 200
        p1 = p1_resp.json()
        assert p1["status"] == "ready"
        assert p1["version"] == 1
        lines1 = p1["lines"]
        # 仅包含非父组合装 SKU-RP-A 与 SKU-RP-B (2 SKU * 2 WH = 4 行; 父件 SKU-RP-PARENT 不出现!)
        assert len(lines1) == 4
        assert {item["internalSku"] for item in lines1} == {"SKU-RP-A", "SKU-RP-B"}

        line_a_wha = next(
            item
            for item in lines1
            if item["warehouseId"] == str(seeded["wh_a"]) and item["internalSku"] == "SKU-RP-A"
        )
        # dailyScaled=27867, multiplier="1" (draft 不生效), safetyStock=39
        # demand = round_half_up(27867*30/10000)+39 = 84+39 = 123
        # supply = 10(onHand) + 5(inTransit=3+2) + 5(openPO=8-3) = 20 -> suggestedQty = 103
        assert line_a_wha["available"] == 10
        assert line_a_wha["safetyStock"] == 39
        assert line_a_wha["leadTimeDays"] == 14
        assert line_a_wha["suggestedQty"] == 103
        assert line_a_wha["roundedQty"] == 103
        assert line_a_wha["frozen"] is False

        # 手工核对 10 字段规范 JSON SHA-256
        expected_canonical = sorted(
            [
                {
                    "warehouseId": str(seeded["wh_a"]),
                    "internalSku": "SKU-RP-A",
                    "dailyScaled": 27867,
                    "safetyDays": 14,
                    "leadDays": 14,
                    "onHandAvailable": 10,
                    "inTransitQty": 5,
                    "openPoQty": 5,
                    "demandFactorId": None,
                    "multiplier": "1",
                },
                {
                    "warehouseId": str(seeded["wh_a"]),
                    "internalSku": "SKU-RP-B",
                    "dailyScaled": 6967,
                    "safetyDays": 14,
                    "leadDays": 14,
                    "onHandAvailable": 40,
                    "inTransitQty": 0,
                    "openPoQty": 0,
                    "demandFactorId": None,
                    "multiplier": "1",
                },
                {
                    "warehouseId": str(seeded["wh_b"]),
                    "internalSku": "SKU-RP-A",
                    "dailyScaled": 0,
                    "safetyDays": 14,
                    "leadDays": 14,
                    "onHandAvailable": 0,
                    "inTransitQty": 0,
                    "openPoQty": 0,
                    "demandFactorId": None,
                    "multiplier": "1",
                },
                {
                    "warehouseId": str(seeded["wh_b"]),
                    "internalSku": "SKU-RP-B",
                    "dailyScaled": 0,
                    "safetyDays": 14,
                    "leadDays": 14,
                    "onHandAvailable": 0,
                    "inTransitQty": 0,
                    "openPoQty": 0,
                    "demandFactorId": None,
                    "multiplier": "1",
                },
            ],
            key=lambda row: (row["warehouseId"], row["internalSku"]),
        )
        expected_hash = hashlib.sha256(
            json.dumps(
                expected_canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()
        assert p1["inputHash"] == expected_hash

        # 相同输入再跑一次 (不同 warehouseIds 顺序): inputHash 完全相同, plan1 -> superseded
        run2 = client.post(
            "/api/v1/inventory/replenishment/plans",
            headers={"Idempotency-Key": "rp-run-2"},
            json={
                "horizonDays": 30,
                "warehouseIds": [str(seeded["wh_a"]), str(seeded["wh_b"])],
            },
        )
        assert run2.status_code == 202
        plan2_id = run2.json()["resultRef"]
        p2 = client.get(f"/api/v1/inventory/replenishment/plans/{plan2_id}").json()
        assert p2["inputHash"] == expected_hash
        assert (
            client.get(f"/api/v1/inventory/replenishment/plans/{plan1_id}").json()["status"]
            == "superseded"
        )

        # 4. 联调 GET /inventory/alerts: 自动触发 below_safety 与 overstock
        alerts_resp = client.get("/api/v1/inventory/alerts?pageSize=50")
        assert alerts_resp.status_code == 200
        alert_pairs = {
            (item["warehouseId"], item["internalSku"], item["kind"]): item
            for item in alerts_resp.json()["items"]
        }
        assert (str(seeded["wh_a"]), "SKU-RP-A", "below_safety") in alert_pairs
        assert (str(seeded["wh_a"]), "SKU-RP-B", "overstock") in alert_pairs
        assert alert_pairs[(str(seeded["wh_a"]), "SKU-RP-A", "below_safety")]["thresholdQty"] == 39

        # 5. wh_a 范围用户查询 list/latest/get 仅看到 wh_a 行, 写入 wh_b 行拒 403
        app.dependency_overrides[get_principal] = lambda: wh_a_user
        wh_a_latest = client.get("/api/v1/inventory/replenishment/plans/latest")
        assert wh_a_latest.status_code == 200
        assert {item["warehouseId"] for item in wh_a_latest.json()["lines"]} == {
            str(seeded["wh_a"])
        }
        line_b_whb = next(
            item
            for item in p2["lines"]
            if item["warehouseId"] == str(seeded["wh_b"]) and item["internalSku"] == "SKU-RP-A"
        )
        assert (
            client.patch(
                f"/api/v1/inventory/replenishment/plans/{plan2_id}/lines/{line_b_whb['id']}",
                json={"expectedVersion": 1, "frozen": True},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/inventory/replenishment/plans/{plan2_id}/lines/{line_b_whb['id']}/convert",
                json={"expectedVersion": 1, "supplierId": str(seeded["sup_cny"])},
            ).status_code
            == 403
        )

        # 6. 冻结 plan2 的 SKU-RP-A (wh_a) 行, 再批准 DemandFactor(2.0) 重跑 plan3:
        #    inputHash 变化; 未冻结的 SKU-RP-B 按乘数重算; 冻结行保留 suggestedQty=103
        app.dependency_overrides[get_principal] = lambda: admin
        line2_a_wha = next(
            item
            for item in p2["lines"]
            if item["warehouseId"] == str(seeded["wh_a"]) and item["internalSku"] == "SKU-RP-A"
        )
        freeze_resp = client.patch(
            f"/api/v1/inventory/replenishment/plans/{plan2_id}/lines/{line2_a_wha['id']}",
            json={"expectedVersion": 1, "frozen": True},
        )
        assert freeze_resp.status_code == 200
        assert freeze_resp.json()["version"] == 2

        # 批准 store/warehouse/sku 三个层级的需求因子测试优先级: sku > warehouse > store
        with Session(engine) as session, session.begin():
            session.add_all(
                [
                    DemandFactor(
                        id=uuid4(),
                        scope=f"store:{seeded['store_a']}",
                        scope_kind="store",
                        scope_target=str(seeded["store_a"]),
                        multiplier="1.5",
                        valid_from=today_utc - timedelta(days=1),
                        valid_to=today_utc + timedelta(days=5),
                        status="approved",
                        proposed_by=admin.user_id,
                        approved_by=approver.user_id,
                        approved_at=now,
                        provenance_json={},
                        version=2,
                        created_at=now,
                        updated_at=now,
                    ),
                    DemandFactor(
                        id=uuid4(),
                        scope=f"warehouse:{seeded['wh_a']}",
                        scope_kind="warehouse",
                        scope_target=str(seeded["wh_a"]),
                        multiplier="2.0",
                        valid_from=today_utc - timedelta(days=1),
                        valid_to=today_utc + timedelta(days=5),
                        status="approved",
                        proposed_by=admin.user_id,
                        approved_by=approver.user_id,
                        approved_at=now,
                        provenance_json={},
                        version=2,
                        created_at=now,
                        updated_at=now,
                    ),
                    DemandFactor(
                        id=uuid4(),
                        scope=f"sku:{seeded['sku_a']}",
                        scope_kind="sku",
                        scope_target=seeded["sku_a"],
                        multiplier="3.0",
                        valid_from=today_utc - timedelta(days=1),
                        valid_to=today_utc + timedelta(days=5),
                        status="approved",
                        proposed_by=admin.user_id,
                        approved_by=approver.user_id,
                        approved_at=now,
                        provenance_json={},
                        version=2,
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )

        run3 = client.post(
            "/api/v1/inventory/replenishment/plans",
            headers={"Idempotency-Key": "rp-run-3"},
            json={"horizonDays": 30, "warehouseIds": [str(seeded["wh_a"])]},
        )
        assert run3.status_code == 202
        plan3_id = run3.json()["resultRef"]
        p3 = client.get(f"/api/v1/inventory/replenishment/plans/{plan3_id}").json()
        assert p3["inputHash"] != expected_hash
        line3_a = next(item for item in p3["lines"] if item["internalSku"] == "SKU-RP-A")
        line3_b = next(item for item in p3["lines"] if item["internalSku"] == "SKU-RP-B")
        # SKU-RP-A 因被冻结, 仍继承原 suggestedQty=103 且 frozen=True
        assert line3_a["frozen"] is True
        assert line3_a["suggestedQty"] == 103
        # SKU-RP-B 匹配 warehouse:wh_a (2.0 > store:1.5): adjusted_daily = 6967*2 = 13934;
        # safetyStock=20; demand = round_half_up(13934*30/10000)+20=62; suggestedQty=62-40=22
        assert line3_b["safetyStock"] == 20
        assert line3_b["suggestedQty"] == 22

    # 校验站内 Notification(kind="replenishment") 写入与 list/q/sort 查询
    with Session(engine) as fresh:
        notif = fresh.scalar(
            select(Notification).where(
                Notification.kind == "replenishment",
                Notification.ref_entity == "ReplenishmentPlan",
                Notification.ref_id == plan3_id,
            )
        )
        assert notif is not None
        assert notif.status == "unread"
        assert notif.recipient_user_id == admin.user_id

    app.state.database_engine.dispose()


def test_inv_replenish_set_lines_convert_undo_idempotency_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_fixtures(engine)
    now = datetime.now(UTC)

    operator = _make_user(
        engine,
        f"rp-op-{uuid4().hex[:8]}",
        roles=("store_operator", "warehouse_logistics"),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:create", "allow"),
            ("material_request:write", "allow"),
            ("material_request:submit", "allow"),
            ("purchase_order:read", "allow"),
            ("purchase_order:submit", "allow"),
            ("agent_suggestion:create", "allow"),
        ),
        warehouse_ids=[seeded["wh_a"]],
    )
    other_user = _make_user(
        engine,
        f"rp-other-{uuid4().hex[:8]}",
        roles=("store_operator", "warehouse_logistics"),
        permissions=(
            ("material_request:read", "allow"),
            ("material_request:create", "allow"),
            ("material_request:write", "allow"),
            ("material_request:submit", "allow"),
        ),
        warehouse_ids=[seeded["wh_a"]],
    )
    agent_op = Principal(
        user_id=operator.user_id,
        roles=operator.roles,
        actor_type=ActorType.AGENT,
        agent_id="rp-agent-1",
        on_behalf_of=operator.user_id,
        delegation_id="dlg-rp-1",
        channel="mcp",
    )

    with Session(engine) as session, session.begin():
        # 种子: 销量使 SKU-RP-A 有建议量 > 0, SKU-RP-B 建议量 = 0
        so = SalesOrder(
            id=uuid4(),
            store_id=seeded["store_a"],
            order_no="SO-RP-CONV-1",
            ordered_at=now - timedelta(days=1),
            status="pending",
            fulfillment="Merchant",
            warehouse_id=seeded["wh_a"],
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
                internal_sku=seeded["sku_a"],
                title="补货件A",
                qty=14,
                currency="USD",
            )
        )
        # 历史已生效采购单单价 18.7500 (用于转单自动读取单价)
        hist_po = PurchaseOrder(
            id=uuid4(),
            supplier_id=seeded["sup_cny"],
            warehouse_id=seeded["wh_a"],
            currency="CNY",
            fx_rate=None,
            status="received",
            total_amount=Decimal("187.5000"),
            base_total_amount=Decimal("187.5000"),
            origin="human",
            from_plan_line_id=None,
            from_rfq_id=None,
            provenance_json={},
            version=1,
            created_at=now - timedelta(days=10),
            updated_at=now - timedelta(days=5),
        )
        session.add(hist_po)
        session.flush()
        session.add(
            PurchaseOrderLine(
                id=uuid4(),
                po_id=hist_po.id,
                line_no=1,
                internal_sku=seeded["sku_a"],
                qty=10,
                received_qty=10,
                returned_qty=0,
                unit_price="18.7500",
                expected_at=now - timedelta(days=5),
                line_amount=Decimal("187.5000"),
                base_line_amount=Decimal("187.5000"),
            )
        )

    with TestClient(app) as client:
        # 1. Agent 执行 low 风险 POST /plans
        app.dependency_overrides[get_principal] = lambda: agent_op
        c_resp = client.post(
            "/api/v1/inventory/replenishment/plans",
            headers={"Idempotency-Key": "rp-agent-create-1", "X-Request-ID": "req-rp-agent-create"},
            json={"horizonDays": 30, "warehouseIds": [str(seeded["wh_a"])]},
        )
        assert c_resp.status_code == 202
        plan_id = c_resp.json()["resultRef"]

        # 幂等回放 POST /plans
        c_replay = client.post(
            "/api/v1/inventory/replenishment/plans",
            headers={"Idempotency-Key": "rp-agent-create-1"},
            json={"horizonDays": 30, "warehouseIds": [str(seeded["wh_a"])]},
        )
        assert c_replay.status_code == 202
        assert c_replay.json() == c_resp.json()

        # 幂等冲突 409; 他人同键独立执行
        c_conflict = client.post(
            "/api/v1/inventory/replenishment/plans",
            headers={"Idempotency-Key": "rp-agent-create-1"},
            json={"horizonDays": 15, "warehouseIds": [str(seeded["wh_a"])]},
        )
        assert c_conflict.status_code == 409
        assert c_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        plan_data = client.get(f"/api/v1/inventory/replenishment/plans/{plan_id}").json()
        line_a = next(item for item in plan_data["lines"] if item["internalSku"] == "SKU-RP-A")
        line_b = next(item for item in plan_data["lines"] if item["internalSku"] == "SKU-RP-B")
        assert line_b["roundedQty"] == 0

        # 2. Agent medium 风险 set_lines 冻结 -> 24h 撤销成功
        set_resp = client.patch(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}",
            headers={"Idempotency-Key": "rp-set-1", "X-Request-ID": "req-rp-set-1"},
            json={"expectedVersion": 1, "frozen": True},
        )
        assert set_resp.status_code == 200, set_resp.text
        set_undo_id = set_resp.json()["undoId"]
        assert set_resp.json()["version"] == 2
        assert set_resp.json()["line"]["frozen"] is True

        # 版本冲突 409
        ver_conflict = client.patch(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}",
            json={"expectedVersion": 1, "frozen": False},
        )
        assert ver_conflict.status_code == 409
        assert ver_conflict.json()["code"] == "CONFLICT_VERSION"

        # 真人撤销 set_lines -> frozen 恢复为 False, version 变为 3
        app.dependency_overrides[get_principal] = lambda: operator
        undo_set = client.post(
            f"/api/v1/agent/suggestions/{set_undo_id}/undo",
            headers={"X-Request-ID": "req-rp-undo-set"},
        )
        assert undo_set.status_code == 200, undo_set.text
        assert undo_set.json()["undone"] is True
        after_undo_line = client.get(f"/api/v1/inventory/replenishment/plans/{plan_id}").json()[
            "lines"
        ]
        assert next(x for x in after_undo_line if x["id"] == line_a["id"])["frozen"] is False

        # 3. convert 校验: 外币供应商 422 FX_RATE_REQUIRED / 草稿供应商 404 / roundedQty=0 422
        fx_err = client.post(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}/convert",
            json={"expectedVersion": 3, "supplierId": str(seeded["sup_usd"])},
        )
        assert fx_err.status_code == 422
        assert fx_err.json()["details"]["rule"] == "FX_RATE_REQUIRED"

        draft_sup_err = client.post(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}/convert",
            json={"expectedVersion": 3, "supplierId": str(seeded["sup_draft"])},
        )
        assert draft_sup_err.status_code == 404

        zero_qty_err = client.post(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_b['id']}/convert",
            json={"expectedVersion": 3, "supplierId": str(seeded["sup_cny"])},
        )
        assert zero_qty_err.status_code == 422

        # 4. Agent 执行 medium 风险 convert -> 创建 CNY 草稿 PO, 幂等回放, 他人独立
        app.dependency_overrides[get_principal] = lambda: agent_op
        conv_resp = client.post(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}/convert",
            headers={"Idempotency-Key": "rp-conv-1", "X-Request-ID": "req-rp-conv-1"},
            json={"expectedVersion": 3, "supplierId": str(seeded["sup_cny"])},
        )
        assert conv_resp.status_code == 200, conv_resp.text
        conv_body = conv_resp.json()
        po1_id = conv_body["purchaseOrderId"]
        conv_undo_id = conv_body["undoId"]
        assert conv_body["version"] == 4
        assert conv_body["line"]["frozen"] is True
        assert conv_body["line"]["convertedPurchaseOrderId"] == po1_id

        # 幂等回放
        conv_replay = client.post(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}/convert",
            headers={"Idempotency-Key": "rp-conv-1"},
            json={"expectedVersion": 3, "supplierId": str(seeded["sup_cny"])},
        )
        assert conv_replay.status_code == 200
        assert conv_replay.json() == conv_body

        # 他人同键不会看到首次结果, 而因已转单/版本已变返回 409
        app.dependency_overrides[get_principal] = lambda: other_user
        other_conv = client.post(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}/convert",
            headers={"Idempotency-Key": "rp-conv-1"},
            json={"expectedVersion": 3, "supplierId": str(seeded["sup_cny"])},
        )
        assert other_conv.status_code == 409

        # 5. 验证衍生 PO 草稿细节与基线 EntityVersion
        app.dependency_overrides[get_principal] = lambda: operator
        with Session(engine) as fresh:
            po1 = fresh.get(PurchaseOrder, UUID(po1_id))
            assert po1 is not None
            assert po1.status == "draft"
            assert po1.currency == "CNY"
            assert po1.from_plan_line_id == UUID(line_a["id"])
            assert po1.warehouse_id == seeded["wh_a"]
            po1_lines = list(
                fresh.scalars(select(PurchaseOrderLine).where(PurchaseOrderLine.po_id == po1.id))
            )
            assert len(po1_lines) == 1
            assert po1_lines[0].unit_price == "18.7500"
            assert po1_lines[0].qty == line_a["roundedQty"]
            po_ver = fresh.scalar(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "PurchaseOrder",
                    EntityVersion.entity_id == po1_id,
                )
            )
            assert po_ver is not None

        # 6. 撤销 convert -> 删除衍生草稿 PO, 清空 converted_po_id 与还原 frozen=False
        undo_conv = client.post(
            f"/api/v1/agent/suggestions/{conv_undo_id}/undo",
            headers={"X-Request-ID": "req-rp-undo-conv"},
        )
        assert undo_conv.status_code == 200, undo_conv.text
        assert undo_conv.json()["undone"] is True
        with Session(engine) as fresh:
            assert fresh.get(PurchaseOrder, UUID(po1_id)) is None
            reverted_line = fresh.get(ReplenishmentPlanLine, UUID(line_a["id"]))
            assert reverted_line is not None
            assert reverted_line.converted_po_id is None
            assert reverted_line.frozen is False

        # 7. 重新 convert 得 po2 -> 提交 PO 进入非 draft 后撤销 convert 拒 409
        conv2_resp = client.post(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}/convert",
            headers={"Idempotency-Key": "rp-conv-2"},
            json={"expectedVersion": 5, "supplierId": str(seeded["sup_cny"])},
        )
        assert conv2_resp.status_code == 200, conv2_resp.text
        po2_id = conv2_resp.json()["purchaseOrderId"]
        conv2_undo_id = conv2_resp.json()["undoId"]

        sub_resp = client.post(
            f"/api/v1/procurement/orders/{po2_id}/submit",
            json={"expectedVersion": 1, "comment": "提交采购单"},
        )
        assert sub_resp.status_code == 200, sub_resp.text

        undo_conv2_err = client.post(f"/api/v1/agent/suggestions/{conv2_undo_id}/undo")
        assert undo_conv2_err.status_code == 409
        assert undo_conv2_err.json()["code"] == "ILLEGAL_TRANSITION"

        # 8. 计划变成 superseded 后, 直接调用反向撤销 set_lines 拒 409
        sup_plan_resp = client.post(
            "/api/v1/inventory/replenishment/plans",
            headers={"Idempotency-Key": "rp-supersede-1"},
            json={"horizonDays": 30, "warehouseIds": [str(seeded["wh_a"])]},
        )
        assert sup_plan_resp.status_code == 202
        new_plan_id = sup_plan_resp.json()["resultRef"]
        assert new_plan_id != plan_id

        with Session(engine) as check_sess:
            perm_svc = DefaultPermissionService()
            from crosserp.iam.service import IAMService

            perm_svc.bind(IAMService(engine))
            with pytest.raises(APIError) as exc_info:
                CATALOG_UNDO_RESTORE.apply_reverse(
                    check_sess,
                    action="ReplenishmentPlan.revert_set_lines",
                    entity_id=plan_id,
                    payload={
                        "permission": "material_request:write",
                        "lineId": line_a["id"],
                        "frozen": False,
                    },
                    principal=operator,
                    permission_service=perm_svc,
                )
            assert exc_info.value.code is ErrorCode.ILLEGAL_TRANSITION
            assert exc_info.value.status_code == 409

        # 9. 撤仓后写被拒 403 / 读被拒 404; 撤权后幂等回放返回 404
        new_plan_data = client.get(f"/api/v1/inventory/replenishment/plans/{new_plan_id}").json()
        new_line_a_id = next(
            item["id"] for item in new_plan_data["lines"] if item["internalSku"] == "SKU-RP-A"
        )
        with Session(engine) as session, session.begin():
            session.query(UserWarehouseGrant).filter(
                UserWarehouseGrant.user_id == operator.user_id
            ).delete()
        assert (
            client.patch(
                f"/api/v1/inventory/replenishment/plans/{new_plan_id}/lines/{new_line_a_id}",
                json={"expectedVersion": 1, "frozen": True},
            ).status_code
            == 403
        )
        assert client.get(f"/api/v1/inventory/replenishment/plans/{new_plan_id}").status_code == 404

        with Session(engine) as session, session.begin():
            session.add(
                IamPermissionOverride(
                    user_id=operator.user_id,
                    permission="material_request:submit",
                    effect="deny",
                    reason="revoke submit",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )
        app.dependency_overrides[get_principal] = lambda: agent_op
        revoked_replay = client.post(
            f"/api/v1/inventory/replenishment/plans/{plan_id}/lines/{line_a['id']}/convert",
            headers={"Idempotency-Key": "rp-conv-1"},
            json={"expectedVersion": 3, "supplierId": str(seeded["sup_cny"])},
        )
        assert revoked_replay.status_code == 404

    # 10. 全新 Session 核验审计链 (actor_type, on_behalf_of, request_id) 与事件链
    with Session(engine) as fresh:
        audit_create = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "ReplenishmentPlan",
                AuditLog.action == "ReplenishmentPlan.create",
                AuditLog.request_id == "req-rp-agent-create",
            )
        )
        assert audit_create is not None
        assert audit_create.actor_type == "agent"
        assert audit_create.on_behalf_of == str(operator.user_id)

        audit_conv = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "ReplenishmentPlan",
                AuditLog.action == "ReplenishmentPlan.lines_convert",
                AuditLog.request_id == "req-rp-conv-1",
            )
        )
        assert audit_conv is not None
        assert audit_conv.actor_type == "agent"
        assert audit_conv.on_behalf_of == str(operator.user_id)

        events = list(
            fresh.scalars(
                select(EntityEvent).where(
                    EntityEvent.entity_type == "ReplenishmentPlan",
                    EntityEvent.entity_id == plan_id,
                )
            )
        )
        ev_types = {ev.event_type for ev in events}
        assert "replenishment_plan.created" in ev_types
        assert "replenishment_plan.set_lines.done" in ev_types
        assert "replenishment_plan.lines_convert.done" in ev_types

        job_row = fresh.get(Job, UUID(c_resp.json()["id"]))
        assert job_row is not None
        assert job_row.status == "succeeded"
        assert job_row.result_ref == plan_id

    app.state.database_engine.dispose()
