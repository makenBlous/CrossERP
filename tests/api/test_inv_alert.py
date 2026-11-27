"""P2-01 库存预警计算与 API 全流程验收测试."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.inv_alerts import (
    get_inventory_alerts,
    post_inventory_alerts_by_id_ack,
)
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    Batch,
    EntityEvent,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    InventoryAlert,
    StockBalance,
    StockMovement,
    UserRole,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.inv.alerts import (
    ReadySafetyTarget,
    compute_safety_qty,
    evaluate_inventory_alerts,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[tuple[str, str], ...] = (),
    warehouse_ids: list[UUID] | None = None,
    granter_id: UUID | None = None,
) -> Principal:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Alert-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect=effect,
                    reason="inv alert api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        if warehouse_ids is not None:
            for wh_id in warehouse_ids:
                session.add(
                    UserWarehouseGrant(
                        user_id=user.id,
                        warehouse_id=wh_id,
                        granted_by=granter_id or user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Alert-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_warehouses(engine: Any) -> dict[str, UUID]:
    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    wh_a = Warehouse(
        id=uuid4(),
        name="华南预警A仓",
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
        name="美西预警B仓",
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
        name="在途预警测试仓",
        kind="transit",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([wh_a, wh_b, wh_transit])
    return {
        "wh_a": wh_a.id,
        "wh_b": wh_b.id,
        "wh_transit": wh_transit.id,
    }


def _balance_snapshot(
    engine: Any, warehouse_id: UUID, internal_sku: str, batch_id: UUID | None
) -> tuple[int, int, int]:
    batch_key = str(batch_id) if batch_id is not None else ""
    with Session(engine) as session:
        bal = session.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == warehouse_id,
                StockBalance.internal_sku == internal_sku,
                StockBalance.batch_key == batch_key,
            )
        )
        if bal is None:
            return 0, 0, 0
        return bal.on_hand, bal.reserved, to_amount_minor(bal.balance_amount_minor)


def test_inv_alert_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/inventory/alerts",
            "get",
            get_inventory_alerts,
            "InventoryAlert",
            "InventoryAlert.list",
            "stock_ledger:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/alerts/{id}/ack",
            "post",
            post_inventory_alerts_by_id_ack,
            "InventoryAlert",
            "InventoryAlert.ack",
            "stock_ledger:read",
            "low",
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
    app.state.database_engine.dispose()


def test_inv_alert_auth_csrf_permissions_and_scopes(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses(engine)
    now = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    # 仅授 stock_ledger:read 即可 list 与 ack (08 §15.10, 不另造权限点)
    reader_wh_a = _make_user(
        engine,
        f"alert-wh-a-{uuid4().hex[:8]}",
        permissions=(("stock_ledger:read", "allow"),),
        warehouse_ids=[seeded["wh_a"]],
    )
    no_perm = _make_user(engine, f"alert-noperm-{uuid4().hex[:8]}", roles=("customer_service",))
    empty_scoped = _make_user(
        engine,
        f"alert-empty-{uuid4().hex[:8]}",
        roles=("store_operator",),
        permissions=(("stock_ledger:read", "allow"),),
    )
    unimpl_scoped = _make_user(
        engine,
        f"alert-unimpl-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=(("stock_ledger:read", "allow"),),
    )

    with Session(engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                name="alert-all-wh-rule",
                entity="*",
                scope_type="ownedWarehouses",
                values=[],
                updated_at=now,
            )
        )
        alerts = evaluate_inventory_alerts(
            session,
            as_of=now,
            ready_safety_targets=(
                ReadySafetyTarget(
                    warehouse_id=seeded["wh_a"],
                    internal_sku="SKU-ALT-A",
                    daily_scaled=20000,
                    safety_days=5,
                ),
                ReadySafetyTarget(
                    warehouse_id=seeded["wh_b"],
                    internal_sku="SKU-ALT-B",
                    daily_scaled=20000,
                    safety_days=5,
                ),
            ),
        )
        alert_a_id = next(a.id for a in alerts if a.warehouse_id == seeded["wh_a"])
        alert_b_id = next(a.id for a in alerts if a.warehouse_id == seeded["wh_b"])

    # 1. Cookie 会话校验 CSRF
    csrf_user_name = f"alert-csrf-{uuid4().hex[:8]}"
    _make_user(
        engine,
        csrf_user_name,
        roles=("owner_manager",),
    )
    with TestClient(app) as client:
        csrf = _login(client, csrf_user_name)
        no_csrf_resp = client.post(f"/api/v1/inventory/alerts/{alert_a_id}/ack", json={})
        assert no_csrf_resp.status_code == 403

        bad_body_resp = client.post(
            f"/api/v1/inventory/alerts/{alert_a_id}/ack",
            headers={"X-CSRF-Token": csrf},
            json={"unexpectedField": 123},
        )
        assert bad_body_resp.status_code == 422

    # 2. 未登录 401
    with TestClient(app) as client:
        assert client.get("/api/v1/inventory/alerts").status_code == 401
        assert client.post(f"/api/v1/inventory/alerts/{alert_a_id}/ack", json={}).status_code == 401

        # 3. 无权 404
        app.dependency_overrides[get_principal] = lambda: no_perm
        assert client.get("/api/v1/inventory/alerts").status_code == 404
        assert client.post(f"/api/v1/inventory/alerts/{alert_a_id}/ack", json={}).status_code == 404

        # 4. 未实现维度 -> 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: unimpl_scoped
        for method_call in (
            lambda: client.get("/api/v1/inventory/alerts"),
            lambda: client.post(f"/api/v1/inventory/alerts/{alert_a_id}/ack", json={}),
        ):
            r = method_call()
            assert r.status_code == 403
            assert r.json()["code"] == "DATA_SCOPE_DENIED"
            assert r.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 5. 空范围 -> list 返回空列表, ack 返回 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: empty_scoped
        list_empty = client.get("/api/v1/inventory/alerts")
        assert list_empty.status_code == 200
        assert list_empty.json() == {"items": [], "page": 1, "pageSize": 20, "total": 0}
        ack_empty = client.post(f"/api/v1/inventory/alerts/{alert_a_id}/ack", json={})
        assert ack_empty.status_code == 403
        assert ack_empty.json()["code"] == "DATA_SCOPE_DENIED"

        # 6. wh_a 范围用户 (仅含 stock_ledger:read):
        #    list 仅见 wh_a; 不存在 id -> 404; 越权 wh_b -> 403 DATA_SCOPE_DENIED; 本仓 ack -> 200
        app.dependency_overrides[get_principal] = lambda: reader_wh_a
        list_a = client.get("/api/v1/inventory/alerts")
        assert list_a.status_code == 200
        body_a = list_a.json()
        assert body_a["total"] == 1
        assert body_a["items"][0]["id"] == str(alert_a_id)
        assert body_a["items"][0]["warehouseId"] == str(seeded["wh_a"])

        assert client.post(f"/api/v1/inventory/alerts/{uuid4()}/ack", json={}).status_code == 404
        assert client.post("/api/v1/inventory/alerts/not-a-uuid/ack", json={}).status_code == 404

        ack_b = client.post(f"/api/v1/inventory/alerts/{alert_b_id}/ack", json={})
        assert ack_b.status_code == 403
        assert ack_b.json()["code"] == "DATA_SCOPE_DENIED"

        ack_a = client.post(
            f"/api/v1/inventory/alerts/{alert_a_id}/ack",
            json={"expectedVersion": 1, "comment": "已安排跟进"},
        )
        assert ack_a.status_code == 200, ack_a.text
        ack_json = ack_a.json()
        assert ack_json["id"] == str(alert_a_id)
        assert ack_json["status"] == "acked"
        assert ack_json["version"] == 2
        assert ack_json["auditLogId"]
    engine.dispose()


def test_inv_alert_near_expiry_beijing_30_day_boundary(api_database: str, monkeypatch: Any) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses(engine)
    admin = _make_user(engine, f"alert-exp-admin-{uuid4().hex[:8]}", roles=("owner_manager",))

    # 选在 UTC 2026-11-27 17:00:00Z -> 北京时间已经是 2026-11-28 01:00:00+08:00!
    # 若误用 UTC 日期(2026-11-27), 则 2026-12-28 距其为 31 天会漏报;
    # 用北京时间 2026-11-28 则正好 30 天触发!
    cross_day_utc = datetime(2026, 11, 27, 17, 0, tzinfo=UTC)
    monkeypatch.setattr("crosserp.inv.alerts._utc_now", lambda: cross_day_utc)

    with Session(engine) as session, session.begin():
        b_exact_30 = Batch(
            id=uuid4(),
            batch_no="B-EXP-30",
            internal_sku="SKU-EXP-30",
            expires_at=date(2026, 12, 28),
            version=1,
            created_at=cross_day_utc,
            updated_at=cross_day_utc,
        )
        b_day_31 = Batch(
            id=uuid4(),
            batch_no="B-EXP-31",
            internal_sku="SKU-EXP-31",
            expires_at=date(2026, 12, 29),
            version=1,
            created_at=cross_day_utc,
            updated_at=cross_day_utc,
        )
        b_no_exp = Batch(
            id=uuid4(),
            batch_no="B-NO-EXP",
            internal_sku="SKU-NO-EXP",
            expires_at=None,
            version=1,
            created_at=cross_day_utc,
            updated_at=cross_day_utc,
        )
        b_zero_qty = Batch(
            id=uuid4(),
            batch_no="B-EXP-ZERO",
            internal_sku="SKU-EXP-ZERO",
            expires_at=date(2026, 12, 5),
            version=1,
            created_at=cross_day_utc,
            updated_at=cross_day_utc,
        )
        session.add_all([b_exact_30, b_day_31, b_no_exp, b_zero_qty])
        session.flush()

        for sku, batch_id, qty in (
            ("SKU-EXP-30", b_exact_30.id, 12),
            ("SKU-EXP-31", b_day_31.id, 8),
            ("SKU-NO-EXP", b_no_exp.id, 15),
        ):
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_a"],
                internal_sku=sku,
                batch_id=batch_id,
                qty_delta=qty,
                value_delta_minor=qty * 100_000,
                source_type="opening",
                source_id=uuid4(),
                posted_at=cross_day_utc,
            )

        # 入库后再全额出库使 on_hand == 0, 验证 0 结存临期批次不触发预警
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-EXP-ZERO",
            batch_id=b_zero_qty.id,
            qty_delta=5,
            value_delta_minor=500_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=cross_day_utc,
        )
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-EXP-ZERO",
            batch_id=b_zero_qty.id,
            qty_delta=-5,
            value_delta_minor=None,
            source_type="shipment",
            source_id=uuid4(),
            posted_at=cross_day_utc,
        )
        b30_id = b_exact_30.id

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin
        resp = client.get("/api/v1/inventory/alerts")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["total"] == 1
        item = data["items"][0]
        assert item["kind"] == "near_expiry"
        assert item["status"] == "open"
        assert item["internalSku"] == "SKU-EXP-30"
        assert item["batchId"] == str(b30_id)
        assert item["currentQty"] == 12
        assert item["thresholdQty"] == 30
        assert item["expiresAt"] == "2026-12-28"
        assert item["createdAt"].endswith("+00:00")
        assert item["updatedAt"].endswith("+00:00")

    with Session(engine) as session:
        events = list(
            session.scalars(
                select(EntityEvent).where(EntityEvent.event_type == "inventory.batch.near_expiry")
            )
        )
        assert len(events) == 1
        assert events[0].entity_type == "InventoryAlert"
        assert events[0].entity_id == item["id"]
    engine.dispose()


def test_inv_alert_safety_overstock_ack_and_recalc_preservation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses(engine)
    now = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
    admin = _make_user(engine, f"alert-safe-admin-{uuid4().hex[:8]}", roles=("owner_manager",))

    # 1. 验证 round_half_up 整数安全库存公式 (07 C-5.2)
    assert compute_safety_qty(15000, 1) == 2
    assert compute_safety_qty(14999, 1) == 1
    assert compute_safety_qty(5000, 1) == 1
    assert compute_safety_qty(0, 7) == 0

    with Session(engine) as session, session.begin():
        # SKU-LOW: daily_scaled=25000, safety_days=4 -> safety_qty=10;
        # 可售仓 on_hand=12, reserved=5 -> available=7 (< 10 -> below_safety);
        # 在途仓 +50、不可售 +30 均不计入可售现货!
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-LOW",
            batch_id=None,
            qty_delta=12,
            value_delta_minor=120_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
            is_sellable=True,
        )
        bal_low = session.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == seeded["wh_a"],
                StockBalance.internal_sku == "SKU-LOW",
            )
        )
        assert bal_low is not None
        bal_low.reserved = 5

        post_stock_movement(
            session,
            warehouse_id=seeded["wh_transit"],
            internal_sku="SKU-LOW",
            batch_id=None,
            qty_delta=50,
            value_delta_minor=500_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
            is_sellable=True,
        )
        bad_batch = Batch(
            id=uuid4(),
            batch_no="B-BAD-SKU-LOW",
            internal_sku="SKU-LOW",
            expires_at=None,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(bad_batch)
        session.flush()
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-LOW",
            batch_id=bad_batch.id,
            qty_delta=30,
            value_delta_minor=300_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
            is_sellable=False,
        )

        # SKU-OVER: safety_qty=5, 3*safety=15; available=16 -> overstock
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-OVER",
            batch_id=None,
            qty_delta=16,
            value_delta_minor=160_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )

        # SKU-EXACT-3X: safety_qty=5, available=15 (== 3*5) -> 不触发 overstock
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-EXACT-3X",
            batch_id=None,
            qty_delta=15,
            value_delta_minor=150_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )

        # SKU-ZERO-SAFETY: safety_qty=0, available=999 -> 绝不触发 overstock
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-ZERO-SAFETY",
            batch_id=None,
            qty_delta=999,
            value_delta_minor=999_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )

        # SKU-NO-TARGET: 无 ReadySafetyTarget 传入 -> 即使库存为 0/很大也不猜安全库存
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-NO-TARGET",
            batch_id=None,
            qty_delta=500,
            value_delta_minor=500_000,
            source_type="opening",
            source_id=uuid4(),
            posted_at=now,
        )

        # 先传空 targets: 绝不生成 below_safety / overstock
        assert evaluate_inventory_alerts(session, as_of=now, ready_safety_targets=()) == []

        targets = (
            ReadySafetyTarget(
                warehouse_id=seeded["wh_a"],
                internal_sku="SKU-LOW",
                daily_scaled=25000,
                safety_days=4,
            ),
            ReadySafetyTarget(
                warehouse_id=seeded["wh_a"],
                internal_sku="SKU-OVER",
                daily_scaled=10000,
                safety_days=5,
            ),
            ReadySafetyTarget(
                warehouse_id=seeded["wh_a"],
                internal_sku="SKU-EXACT-3X",
                daily_scaled=10000,
                safety_days=5,
            ),
            ReadySafetyTarget(
                warehouse_id=seeded["wh_a"],
                internal_sku="SKU-ZERO-SAFETY",
                daily_scaled=0,
                safety_days=7,
            ),
        )
        generated = evaluate_inventory_alerts(session, as_of=now, ready_safety_targets=targets)
        assert {(item.internal_sku, item.kind) for item in generated} == {
            ("SKU-LOW", "below_safety"),
            ("SKU-OVER", "overstock"),
        }
        low_alert = next(item for item in generated if item.internal_sku == "SKU-LOW")
        assert low_alert.current_qty == 7
        assert low_alert.threshold_qty == 10
        over_alert = next(item for item in generated if item.internal_sku == "SKU-OVER")
        assert over_alert.current_qty == 16
        assert over_alert.threshold_qty == 15

        ev_types = set(
            session.scalars(
                select(EntityEvent.event_type).where(
                    EntityEvent.entity_type == "InventoryAlert",
                )
            )
        )
        assert ev_types == {"inventory.below_safety", "inventory.overstock"}
        low_alert_id = low_alert.id
        movement_count_before = session.scalar(select(func.count()).select_from(StockMovement))

    # 2. 通过 API ack low_alert, 并校验版本冲突、重复 ack、零库存变动
    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin

        conflict = client.post(
            f"/api/v1/inventory/alerts/{low_alert_id}/ack",
            json={"expectedVersion": 99},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "CONFLICT_VERSION"

        ok = client.post(
            f"/api/v1/inventory/alerts/{low_alert_id}/ack",
            json={"expectedVersion": 1, "reason": "人工核实中"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["status"] == "acked"
        assert ok.json()["version"] == 2

        dup = client.post(f"/api/v1/inventory/alerts/{low_alert_id}/ack", json={})
        assert dup.status_code == 409
        assert dup.json()["code"] == "ILLEGAL_TRANSITION"

        # 支持 kind/status/q/sort 查询
        filtered = client.get(
            "/api/v1/inventory/alerts?kind=below_safety&status=acked&sort=-version"
        )
        assert filtered.status_code == 200
        assert filtered.json()["total"] == 1
        assert filtered.json()["items"][0]["id"] == str(low_alert_id)

    # 确认库存余额与流水条数零变动
    assert _balance_snapshot(engine, seeded["wh_a"], "SKU-LOW", None) == (12, 5, 120_000)
    with Session(engine) as session:
        assert (
            session.scalar(select(func.count()).select_from(StockMovement)) == movement_count_before
        )

    # 3. 修改可用数量后重新计算: 已 acked 预警必须保持 acked 不被重置为 open, 仅刷新 current_qty
    with Session(engine) as session, session.begin():
        post_stock_movement(
            session,
            warehouse_id=seeded["wh_a"],
            internal_sku="SKU-LOW",
            batch_id=None,
            qty_delta=-2,
            value_delta_minor=None,
            source_type="shipment",
            source_id=uuid4(),
            posted_at=now + timedelta(hours=1),
            is_sellable=True,
        )
        recalculated = evaluate_inventory_alerts(
            session,
            as_of=now + timedelta(hours=1),
            ready_safety_targets=(
                ReadySafetyTarget(
                    warehouse_id=seeded["wh_a"],
                    internal_sku="SKU-LOW",
                    daily_scaled=25000,
                    safety_days=4,
                ),
            ),
        )
        assert len(recalculated) == 1
        assert recalculated[0].id == low_alert_id
        assert recalculated[0].status == "acked"
        assert recalculated[0].current_qty == 5
        assert recalculated[0].version == 2
    engine.dispose()


def test_inv_alert_ai_low_risk_audit_idempotency_and_fresh_session(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses(engine)
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)

    user_a = _make_user(
        engine,
        f"alert-ai-a-{uuid4().hex[:8]}",
        permissions=(("stock_ledger:read", "allow"),),
    )
    user_b = _make_user(
        engine,
        f"alert-ai-b-{uuid4().hex[:8]}",
        permissions=(("stock_ledger:read", "allow"),),
    )
    assert user_a.user_id is not None
    assert user_b.user_id is not None

    agent_a = Principal(
        user_id=user_a.user_id,
        roles=frozenset(),
        actor_type=ActorType.AGENT,
        agent_id="inv-alert-agent",
        on_behalf_of=user_a.user_id,
    )
    agent_b = Principal(
        user_id=user_b.user_id,
        roles=frozenset(),
        actor_type=ActorType.AGENT,
        agent_id="inv-alert-agent",
        on_behalf_of=user_b.user_id,
    )

    with Session(engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                name="alert-ai-all-wh",
                entity="*",
                scope_type="all",
                values=[],
                updated_at=now,
            )
        )
        alerts = evaluate_inventory_alerts(
            session,
            as_of=now,
            ready_safety_targets=(
                ReadySafetyTarget(
                    warehouse_id=seeded["wh_a"],
                    internal_sku="SKU-AI-1",
                    daily_scaled=10000,
                    safety_days=3,
                ),
                ReadySafetyTarget(
                    warehouse_id=seeded["wh_b"],
                    internal_sku="SKU-AI-2",
                    daily_scaled=10000,
                    safety_days=3,
                ),
            ),
        )
        alert_1_id = next(a.id for a in alerts if a.internal_sku == "SKU-AI-1")
        alert_2_id = next(a.id for a in alerts if a.internal_sku == "SKU-AI-2")

    req_body = {"expectedVersion": 1, "comment": "AI 自动已读低库存预警"}
    req_id = f"req-alert-{uuid4().hex[:8]}"
    with TestClient(app) as client:
        # 1. AI low 风险可直接执行 ack + 同键同体幂等回放
        app.dependency_overrides[get_principal] = lambda: agent_a
        r1 = client.post(
            f"/api/v1/inventory/alerts/{alert_1_id}/ack",
            headers={"Idempotency-Key": "alert-ack-k1", "X-Request-ID": req_id},
            json=req_body,
        )
        assert r1.status_code == 200, r1.text
        body1 = r1.json()
        assert body1["id"] == str(alert_1_id)
        assert body1["status"] == "acked"
        assert body1["version"] == 2
        assert body1["auditLogId"]

        replay = client.post(
            f"/api/v1/inventory/alerts/{alert_1_id}/ack",
            headers={"Idempotency-Key": "alert-ack-k1"},
            json=req_body,
        )
        assert replay.status_code == 200
        assert replay.json() == body1

        # 2. 同人同键不同体 -> 409 幂等冲突
        mismatch = client.post(
            f"/api/v1/inventory/alerts/{alert_1_id}/ack",
            headers={"Idempotency-Key": "alert-ack-k1"},
            json={"expectedVersion": 1, "comment": "不同请求体"},
        )
        assert mismatch.status_code == 409
        assert mismatch.json()["code"] in {"IDEMPOTENCY_CONFLICT", "IDEMPOTENCY_REPLAY_MISMATCH"}

        # 3. 他人同键各自独立执行, 看不到 agent_a 的首次结果
        app.dependency_overrides[get_principal] = lambda: agent_b
        other = client.post(
            f"/api/v1/inventory/alerts/{alert_2_id}/ack",
            headers={"Idempotency-Key": "alert-ack-k1"},
            json=req_body,
        )
        assert other.status_code == 200, other.text
        assert other.json()["id"] == str(alert_2_id)
        assert other.json()["id"] != body1["id"]

        # 4. 收回 user_a 权限后回放 -> 404
        with Session(engine) as session, session.begin():
            overrides = list(
                session.scalars(
                    select(IamPermissionOverride).where(
                        IamPermissionOverride.user_id == user_a.user_id
                    )
                )
            )
            for ov in overrides:
                session.delete(ov)

        app.dependency_overrides[get_principal] = lambda: agent_a
        revoked = client.post(
            f"/api/v1/inventory/alerts/{alert_1_id}/ack",
            headers={"Idempotency-Key": "alert-ack-k1"},
            json=req_body,
        )
        assert revoked.status_code == 404

    # 5. 全新 Session 验证持久化、审计 actor_type/on_behalf_of/request_id 与事件
    with Session(engine) as fresh_session:
        saved = fresh_session.get(InventoryAlert, alert_1_id)
        assert saved is not None
        assert saved.status == "acked"
        assert saved.acked_by == user_a.user_id
        assert saved.acked_at is not None
        assert saved.version == 2

        audit = fresh_session.get(AuditLog, UUID(body1["auditLogId"]))
        assert audit is not None
        assert audit.action == "InventoryAlert.ack"
        assert audit.actor_type == "agent"
        assert audit.on_behalf_of == str(user_a.user_id)
        assert audit.request_id == req_id

        ver = fresh_session.scalar(
            select(EntityVersion).where(
                EntityVersion.entity_type == "InventoryAlert",
                EntityVersion.entity_id == str(alert_1_id),
                EntityVersion.version == 2,
            )
        )
        assert ver is not None
        assert ver.actor_type == "agent"
        assert ver.on_behalf_of == user_a.user_id

        ack_event = fresh_session.scalar(
            select(EntityEvent).where(
                EntityEvent.entity_type == "InventoryAlert",
                EntityEvent.entity_id == str(alert_1_id),
                EntityEvent.event_type == "inventory_alert.ack.done",
            )
        )
        assert ack_event is not None
    engine.dispose()
