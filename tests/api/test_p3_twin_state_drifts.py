"""P3-02 数字孪生状态视图、同步保真与偏差纠偏 8 接口集成测试."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.audit.log import verify_chain as verify_audit_chain
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user, revoke_role
from crosserp.db.schema import (
    AccountingPeriod,
    AuditLog,
    Carrier,
    CashTransaction,
    EntityVersion,
    ExpenseClaim,
    IamPermissionOverride,
    ImportBatch,
    Listing,
    Notification,
    PurchaseOrder,
    SalesOrder,
    Shipment,
    Sku,
    StockBalance,
    StockCount,
    StockMovement,
    Store,
    Supplier,
    TwinDrift,
    TwinSnapshot,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Voucher,
    Warehouse,
)
from crosserp.platform.principal import ActorType, Principal, get_principal


def _login(client: TestClient, username: str, password: str = "Twin-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(client.cookies["crosserp_csrf"])


def _seed_user(session: Session, username: str, *roles: Role) -> UUID:
    user = create_user(
        session,
        username=username,
        password="Twin-test-password-123",
        roles=roles,
    )
    return user.id


def _grant_permission(
    session: Session, user_id: UUID, permission: str, *, effect: str = "allow"
) -> None:
    session.add(
        IamPermissionOverride(
            user_id=user_id,
            permission=permission,
            effect=effect,
            reason="twin test override",
            data_scopes=[],
            starts_at=None,
            expires_at=None,
            created_at=datetime.now(UTC),
        )
    )
    session.flush()


def _seed_scoped_user(
    client: TestClient,
    engine,
    *,
    username: str,
    granter_id: UUID,
    permissions: set[str],
    store_ids: list[UUID],
    warehouse_ids: list[UUID],
) -> UUID:
    role_slug = f"twin-role-{uuid4().hex[:8]}"
    client.app.state.iam_service.create_role(
        role_slug,
        name=role_slug,
        permissions=permissions,
        parent_ids=set(),
        data_scopes={"ownedStores", "ownedWarehouses"},
    )
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=username,
            password="Twin-test-password-123",
            roles=(),
        )
        session.add(UserRole(user_id=user.id, role=role_slug, granted_at=datetime.now(UTC)))
        now = datetime.now(UTC)
        for sid in store_ids:
            session.add(
                UserStoreGrant(user_id=user.id, store_id=sid, granted_by=granter_id, granted_at=now)
            )
        for wid in warehouse_ids:
            session.add(
                UserWarehouseGrant(
                    user_id=user.id, warehouse_id=wid, granted_by=granter_id, granted_at=now
                )
            )
        return user.id


def _seed_core_entities(session: Session, owner_id: UUID) -> dict[str, UUID]:
    now = datetime.now(UTC)
    store1 = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name="孪生主店",
        currency="USD",
        legal_entity="主体甲",
    )
    store2 = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="DE",
        name="孪生他店",
        currency="EUR",
        legal_entity="主体乙",
    )
    wh1 = Warehouse(
        id=uuid4(),
        name="主仓一号",
        kind="overseas_3pl",
        country="US",
        owner="ops",
        status="active",
        version=1,
        created_by=owner_id,
        created_at=now,
        updated_at=now,
    )
    wh2 = Warehouse(
        id=uuid4(),
        name="外仓二号",
        kind="overseas_3pl",
        country="DE",
        owner="ops",
        status="active",
        version=1,
        created_by=owner_id,
        created_at=now,
        updated_at=now,
    )
    wh_transit = Warehouse(
        id=uuid4(),
        name="系统在途仓",
        kind="transit",
        country="CN",
        owner="system",
        status="active",
        version=1,
        created_by=owner_id,
        created_at=now,
        updated_at=now,
    )
    session.add_all([store1, store2, wh1, wh2, wh_transit])
    session.flush()

    sku1 = Sku(
        id=uuid4(),
        store_id=store1.id,
        platform_sku="PSKU-TWIN-1",
        internal_sku="ISKU-TWIN-1",
        title="孪生测试商品",
        aliases_json=[],
        source_refs_json=[],
        active=True,
        created_at=now,
        updated_at=now,
    )
    listing1 = Listing(
        id=uuid4(),
        store_id=store1.id,
        platform_sku="PSKU-TWIN-1",
        asin="B00TWIN001",
        price=Decimal("29.9900"),
        currency="USD",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    bal1 = StockBalance(
        id=uuid4(),
        warehouse_id=wh1.id,
        internal_sku="ISKU-TWIN-1",
        batch_id=None,
        batch_key="",
        on_hand=100,
        reserved=10,
        balance_amount_minor=Decimal("500.0000"),
        currency="CNY",
        moving_avg_unit_cost="5.0000",
        is_sellable=True,
        version=1,
        updated_at=now,
    )
    bal_transit = StockBalance(
        id=uuid4(),
        warehouse_id=wh_transit.id,
        internal_sku="ISKU-TWIN-1",
        batch_id=None,
        batch_key="",
        on_hand=25,
        reserved=0,
        balance_amount_minor=Decimal("125.0000"),
        currency="CNY",
        moving_avg_unit_cost="5.0000",
        is_sellable=True,
        version=1,
        updated_at=now,
    )
    order1 = SalesOrder(
        id=uuid4(),
        store_id=store1.id,
        order_no="ORD-TWIN-001",
        ordered_at=now,
        status="shipped",
        fulfillment="Merchant",
        warehouse_id=wh1.id,
        currency="USD",
        refund_amount_minor=Decimal("0.0000"),
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    supplier = Supplier(
        id=uuid4(),
        name="孪生供应商",
        currency="CNY",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    carrier = Carrier(
        id=uuid4(),
        name="孪生承运商",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add_all([sku1, listing1, bal1, bal_transit, order1, supplier, carrier])
    session.flush()

    po1 = PurchaseOrder(
        id=uuid4(),
        supplier_id=supplier.id,
        warehouse_id=wh1.id,
        currency="CNY",
        fx_rate=Decimal("1.0"),
        status="approved",
        total_amount=Decimal("1000.0000"),
        base_total_amount=Decimal("1000.0000"),
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    ship1 = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh1.id,
        destination_warehouse_id=wh2.id,
        status="in_transit",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    voucher1 = Voucher(
        id=uuid4(),
        voucher_no="VCH-TWIN-001",
        store_id=store1.id,
        period="2026-11",
        source_type="settlement",
        source_id="twin-src-1",
        state="draft",
        docstatus=0,
        origin="human",
        currency="USD",
        total_debit=Decimal("50.0000"),
        total_credit=Decimal("50.0000"),
        inputs_hash="a" * 64,
        accounts_hash="b" * 64,
        created_by=str(owner_id),
        created_at=now,
        updated_at=now,
    )
    claim1 = ExpenseClaim(
        id=uuid4(),
        claim_no="EXP-TWIN-001",
        employee_id=owner_id,
        department="dept_default",
        currency="CNY",
        total=Decimal("88.0000"),
        status="draft",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    cash1 = CashTransaction(
        id=uuid4(),
        store_id=store1.id,
        account_id="acct-usd-1",
        currency="USD",
        amount=Decimal("200.0000"),
        base_amount=Decimal("1400.0000"),
        value_date=now.date(),
        counterparty="Amazon",
        status="unmatched",
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    period_row = AccountingPeriod(
        id=uuid4(),
        period="2026-11",
        status="open",
        version=1,
        created_at=now,
        updated_at=now,
    )
    batch1 = ImportBatch(
        id=uuid4(),
        connector_id="amazon_inv",
        connector_version="1.0",
        file_name="inv.csv",
        imported_at=now - timedelta(hours=2),
        row_count=10,
        status="done",
        error_count=0,
        source="file",
        kind="inventory",
        created_by=owner_id,
    )
    session.add_all([po1, ship1, voucher1, claim1, cash1, period_row, batch1])
    session.flush()
    return {
        "store1": store1.id,
        "store2": store2.id,
        "wh1": wh1.id,
        "wh2": wh2.id,
        "sku1": sku1.id,
        "listing1": listing1.id,
        "bal1": bal1.id,
        "order1": order1.id,
        "po1": po1.id,
        "ship1": ship1.id,
        "voucher1": voucher1.id,
        "claim1": claim1.id,
        "batch1": batch1.id,
    }


def _seed_drift(
    session: Session,
    *,
    entity_type: str,
    entity_id: UUID,
    store_id: UUID | None = None,
    warehouse_id: UUID | None = None,
    money_impact: bool = False,
    field: str = "qty",
    system_value: object = 100,
    external_value: object = 95,
    status: str = "open",
    assignee_user_id: UUID | None = None,
    created_by: UUID | None = None,
    provenance: dict[str, object] | None = None,
) -> TwinDrift:
    now = datetime.now(UTC)
    row = TwinDrift(
        id=uuid4(),
        handler="agent",
        agent_attempts=0,
        assignee_user_id=assignee_user_id,
        money_impact=money_impact,
        entity_type=entity_type,
        entity_id=entity_id,
        store_id=store_id,
        warehouse_id=warehouse_id,
        field=field,
        system_value_json=system_value,
        external_value_json=external_value,
        external_source="amazon_sp_api",
        detected_at=now,
        status=status,
        correction_ref=None,
        resolution_note=None,
        escalation_json=None,
        version=1,
        created_by=created_by,
        created_at=now,
        updated_at=now,
        provenance_json={} if provenance is None else provenance,
    )
    session.add(row)
    session.flush()
    return row


def test_twin_auth_and_permission_matrix(json_client: TestClient, api_engine) -> None:
    drift_id = str(uuid4())
    # 1. 未登录全部 401
    for method, path, body in (
        ("GET", "/api/v1/twin/overview", None),
        ("GET", f"/api/v1/twin/state/Store/{uuid4()}", None),
        ("GET", "/api/v1/twin/sync-status", None),
        ("GET", "/api/v1/twin/drifts", None),
        ("POST", f"/api/v1/twin/drifts/{drift_id}/resolve", {}),
        ("POST", f"/api/v1/twin/drifts/{drift_id}/accept", {"reason": "已知时间差"}),
        ("POST", f"/api/v1/twin/drifts/{drift_id}/escalate", {}),
        ("GET", "/api/v1/twin/snapshots", None),
    ):
        resp = json_client.get(path) if method == "GET" else json_client.post(path, json=body)
        assert resp.status_code == 401, f"{method} {path} expected 401 got {resp.status_code}"

    # 2. 登录无权限角色 (viewer 只有 report:read, 没有 stock_reconciliation:create/approve)
    with Session(api_engine) as session, session.begin():
        viewer_id = _seed_user(session, "twin-viewer", Role.VIEWER)
        no_report_id = _seed_user(session, "twin-noperm", Role.OPERATOR)
        _grant_permission(session, no_report_id, "report:read", effect="deny")
        _grant_permission(session, no_report_id, "stock_reconciliation:create", effect="deny")
        _grant_permission(session, no_report_id, "stock_reconciliation:approve", effect="deny")

    csrf = _login(json_client, "twin-noperm")
    for path in (
        "/api/v1/twin/overview",
        "/api/v1/twin/sync-status",
        "/api/v1/twin/drifts",
        "/api/v1/twin/snapshots",
    ):
        assert json_client.get(path).status_code == 404

    for path, body in (
        (f"/api/v1/twin/drifts/{drift_id}/resolve", {}),
        (f"/api/v1/twin/drifts/{drift_id}/accept", {"reason": "ok"}),
        (f"/api/v1/twin/drifts/{drift_id}/escalate", {}),
    ):
        resp = json_client.post(path, json=body, headers={"X-CSRF-Token": csrf})
        assert resp.status_code == 404

    # viewer 有 report:read 但无写权限
    csrf_v = _login(json_client, "twin-viewer")
    assert json_client.get("/api/v1/twin/overview").status_code == 200
    assert (
        json_client.post(
            f"/api/v1/twin/drifts/{drift_id}/resolve",
            json={},
            headers={"X-CSRF-Token": csrf_v},
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/twin/drifts/{drift_id}/accept",
            json={"reason": "ok"},
            headers={"X-CSRF-Token": csrf_v},
        ).status_code
        == 404
    )
    assert viewer_id != no_report_id


def test_twin_state_entity_permissions_scope_and_as_of(json_client: TestClient, api_engine) -> None:
    with Session(api_engine) as session, session.begin():
        admin_id = _seed_user(session, "twin-state-admin", Role.ADMIN)
        ids = _seed_core_entities(session, admin_id)
        # 为 Sku 写入两个时间点版本以验证 asOf 回看
        t1 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=UTC)
        t2 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=UTC)
        session.add_all(
            [
                EntityVersion(
                    id=uuid4(),
                    entity_type="Sku",
                    entity_id=str(ids["sku1"]),
                    version=1,
                    changed_at=t1,
                    actor_type="human",
                    actor_id=admin_id,
                    channel="web",
                    action_id="Sku.create",
                    before_json=None,
                    after_json={
                        "id": str(ids["sku1"]),
                        "title": "旧标题v1",
                        "unitCost": "12.0000",
                    },
                    diff_json=None,
                ),
                EntityVersion(
                    id=uuid4(),
                    entity_type="Sku",
                    entity_id=str(ids["sku1"]),
                    version=2,
                    changed_at=t2,
                    actor_type="human",
                    actor_id=admin_id,
                    channel="web",
                    action_id="Sku.update",
                    before_json={"title": "旧标题v1"},
                    after_json={
                        "id": str(ids["sku1"]),
                        "title": "新标题v2",
                        "unitCost": "15.0000",
                    },
                    diff_json=None,
                ),
                EntityVersion(
                    id=uuid4(),
                    entity_type="SalesOrder",
                    entity_id=str(ids["order1"]),
                    version=1,
                    changed_at=t1,
                    actor_type="human",
                    actor_id=admin_id,
                    channel="web",
                    action_id="SalesOrder.create",
                    before_json=None,
                    after_json={
                        "id": str(ids["order1"]),
                        "orderNo": "ORD-TWIN-001",
                        "buyerName": "张三",
                        "buyerEmail": "buyer@example.com",
                    },
                    diff_json=None,
                ),
            ]
        )

    _seed_scoped_user(
        json_client,
        api_engine,
        username="twin-state-limited",
        granter_id=admin_id,
        permissions={
            "report:read",
            "item:read",
            "listing:read",
            "warehouse:read",
            "stock_ledger:read",
            "sales_order:read",
            "purchase_order:read",
            "shipment:read",
            "journal_entry:read",
            "expense_claim:read",
        },
        store_ids=[ids["store2"]],
        warehouse_ids=[ids["wh2"]],
    )
    _seed_scoped_user(
        json_client,
        api_engine,
        username="twin-state-nofield",
        granter_id=admin_id,
        permissions={"item:read", "sales_order:read"},
        store_ids=[ids["store1"]],
        warehouse_ids=[ids["wh1"]],
    )

    _login(json_client, "twin-state-admin")
    # 1. admin 读取全部 11 种实体均 200
    for entity_type, key in (
        ("Store", "store1"),
        ("Sku", "sku1"),
        ("Listing", "listing1"),
        ("Warehouse", "wh1"),
        ("StockBalance", "bal1"),
        ("InventoryPosition", "bal1"),
        ("SalesOrder", "order1"),
        ("PurchaseOrder", "po1"),
        ("Shipment", "ship1"),
        ("Voucher", "voucher1"),
        ("ExpenseClaim", "claim1"),
    ):
        resp = json_client.get(f"/api/v1/twin/state/{entity_type}/{ids[key]}")
        assert resp.status_code == 200, f"{entity_type}: {resp.text}"
        body = resp.json()
        assert body["entityType"] == entity_type
        assert body["source"] == "current"

    # 2. 未知实体类型与不存在 ID 均返回 404
    assert json_client.get(f"/api/v1/twin/state/UnknownEntity/{ids['store1']}").status_code == 404
    assert json_client.get(f"/api/v1/twin/state/Store/{uuid4()}").status_code == 404

    # 3. asOf 时点回看精确命中对应 EntityVersion
    mid_ts = "2026-11-05T00:00:00Z"
    as_of_resp = json_client.get(
        f"/api/v1/twin/state/Sku/{ids['sku1']}",
        params={"asOf": mid_ts},
    )
    assert as_of_resp.status_code == 200, as_of_resp.text
    as_of_data = as_of_resp.json()
    assert as_of_data["source"] == "entity_version"
    assert as_of_data["version"] == 1
    assert as_of_data["state"]["title"] == "旧标题v1"

    # 晚于 v2 的时点命中 v2
    after_resp = json_client.get(
        f"/api/v1/twin/state/Sku/{ids['sku1']}",
        params={"asOf": "2026-11-12T00:00:00Z"},
    )
    assert after_resp.status_code == 200
    assert after_resp.json()["version"] == 2
    assert after_resp.json()["state"]["title"] == "新标题v2"

    # 早于创建时间的时点返回 404; 非法 asOf 返回 422
    assert (
        json_client.get(
            f"/api/v1/twin/state/Sku/{ids['sku1']}",
            params={"asOf": "2020-01-01T00:00:00Z"},
        ).status_code
        == 404
    )
    assert (
        json_client.get(
            f"/api/v1/twin/state/Sku/{ids['sku1']}",
            params={"asOf": "not-a-timestamp"},
        ).status_code
        == 422
    )

    # 4. 越范围与无权用户统一返回 404 (包括携带 asOf)
    _login(json_client, "twin-state-limited")
    assert json_client.get(f"/api/v1/twin/state/Store/{ids['store1']}").status_code == 404
    assert json_client.get(f"/api/v1/twin/state/Sku/{ids['sku1']}").status_code == 404
    assert (
        json_client.get(
            f"/api/v1/twin/state/Sku/{ids['sku1']}",
            params={"asOf": mid_ts},
        ).status_code
        == 404
    )
    assert json_client.get(f"/api/v1/twin/state/Warehouse/{ids['wh1']}").status_code == 404
    assert json_client.get(f"/api/v1/twin/state/Store/{ids['store2']}").status_code == 200
    assert json_client.get(f"/api/v1/twin/state/Warehouse/{ids['wh2']}").status_code == 200
    # 报销单为 admin_id 所有, limited_id 无权读也应 404
    assert json_client.get(f"/api/v1/twin/state/ExpenseClaim/{ids['claim1']}").status_code == 404

    # 5. asOf 历史快照统一按字段权限裁剪 (无 sku.cost:read / buyer.contact:read)
    _login(json_client, "twin-state-nofield")
    sku_snap = json_client.get(
        f"/api/v1/twin/state/Sku/{ids['sku1']}",
        params={"asOf": mid_ts},
    )
    assert sku_snap.status_code == 200
    assert "unitCost" not in sku_snap.json()["state"]
    ord_snap = json_client.get(
        f"/api/v1/twin/state/SalesOrder/{ids['order1']}",
        params={"asOf": mid_ts},
    )
    assert ord_snap.status_code == 200
    assert "buyerName" not in ord_snap.json()["state"]
    assert "buyerEmail" not in ord_snap.json()["state"]


def test_twin_overview_sync_status_and_snapshots_scoped(
    json_client: TestClient, api_engine
) -> None:
    with Session(api_engine) as session, session.begin():
        admin_id = _seed_user(session, "twin-ov-admin", Role.ADMIN)
        ids = _seed_core_entities(session, admin_id)
        _seed_drift(
            session,
            entity_type="StockBalance",
            entity_id=ids["bal1"],
            warehouse_id=ids["wh1"],
            money_impact=True,
            created_by=admin_id,
        )
        snap1 = TwinSnapshot(
            id=uuid4(),
            as_of=datetime.now(UTC) - timedelta(hours=1),
            kind="daily",
            hash="h" * 64,
            scope_json=[f"store:{ids['store1']}"],
            state_json={"stores": 1, "inventoryValue": {"amountMinor": 5000000, "currency": "CNY"}},
            created_by=admin_id,
            created_at=datetime.now(UTC),
            provenance_json={},
        )
        snap2 = TwinSnapshot(
            id=uuid4(),
            as_of=datetime.now(UTC) - timedelta(hours=2),
            kind="daily",
            hash="k" * 64,
            scope_json=[f"store:{ids['store2']}"],
            state_json={"stores": 1},
            created_by=admin_id,
            created_at=datetime.now(UTC),
            provenance_json={},
        )
        session.add_all([snap1, snap2])

    _seed_scoped_user(
        json_client,
        api_engine,
        username="twin-ov-viewer",
        granter_id=admin_id,
        permissions={"report:read"},
        store_ids=[ids["store1"]],
        warehouse_ids=[ids["wh1"]],
    )

    _login(json_client, "twin-ov-admin")
    ov_admin = json_client.get("/api/v1/twin/overview")
    assert ov_admin.status_code == 200, ov_admin.text
    ov_data = ov_admin.json()
    assert ov_data["stores"] == 2
    assert ov_data["skus"] == 1
    assert ov_data["warehouses"] == 2
    assert ov_data["inventory"]["onHandQty"] == 100
    assert ov_data["inventory"]["availableQty"] == 90
    assert ov_data["inventory"]["inventoryValue"]["amountMinor"] == 5000000
    assert ov_data["inTransit"]["activeShipments"] == 1
    assert ov_data["inTransit"]["inTransitQty"] == 25
    assert ov_data["openDrifts"] == 1

    sync_resp = json_client.get("/api/v1/twin/sync-status")
    assert sync_resp.status_code == 200
    sync_data = sync_resp.json()
    assert sync_data["totalOpenDrifts"] == 1
    inv_source = next(s for s in sync_data["sources"] if s["source"] == "inventory")
    assert inv_source["frequency"] == "daily"
    assert inv_source["lastSyncAt"] is not None
    assert inv_source["openDrifts"] == 1
    assert inv_source["fidelity"] == "drifted"

    snaps_admin = json_client.get("/api/v1/twin/snapshots")
    assert snaps_admin.status_code == 200
    assert snaps_admin.json()["total"] == 2

    # viewer 仅 store1/wh1 且无 sku.cost:read: 1 店, 1 快照, 0 在途且裁剪 inventoryValue
    _login(json_client, "twin-ov-viewer")
    ov_viewer = json_client.get("/api/v1/twin/overview")
    assert ov_viewer.status_code == 200
    assert ov_viewer.json()["stores"] == 1
    assert ov_viewer.json()["inTransit"]["activeShipments"] == 0
    assert ov_viewer.json()["inTransit"]["inTransitQty"] == 0
    assert "inventoryValue" not in ov_viewer.json()["inventory"]

    snaps_viewer = json_client.get("/api/v1/twin/snapshots")
    assert snaps_viewer.status_code == 200
    assert snaps_viewer.json()["total"] == 1
    assert "inventoryValue" not in snaps_viewer.json()["items"][0]["state"]


def test_twin_drifts_resolve_money_safety_and_24h_undo(json_client: TestClient, api_engine) -> None:
    with Session(api_engine) as session, session.begin():
        admin_id = _seed_user(session, "twin-res-admin", Role.ADMIN)
        ids = _seed_core_entities(session, admin_id)
        drift_non_money = _seed_drift(
            session,
            entity_type="Listing",
            entity_id=ids["listing1"],
            store_id=ids["store1"],
            money_impact=False,
            field="asin",
            system_value="OLD",
            external_value="B00TWIN001",
            created_by=admin_id,
        )
        drift_inv_money = _seed_drift(
            session,
            entity_type="StockBalance",
            entity_id=ids["bal1"],
            warehouse_id=ids["wh1"],
            money_impact=True,
            field="on_hand",
            system_value=100,
            external_value=92,
            created_by=admin_id,
        )
        drift_fin_money = _seed_drift(
            session,
            entity_type="Voucher",
            entity_id=ids["voucher1"],
            store_id=ids["store1"],
            money_impact=True,
            field="amount",
            system_value="50.00",
            external_value="75.00",
            created_by=admin_id,
        )
        d_non_id = str(drift_non_money.id)
        d_inv_id = str(drift_inv_money.id)
        d_fin_id = str(drift_fin_money.id)

    _seed_scoped_user(
        json_client,
        api_engine,
        username="twin-res-scoped",
        granter_id=admin_id,
        permissions={
            "report:read",
            "stock_reconciliation:create",
            "stock_reconciliation:approve",
        },
        store_ids=[ids["store2"]],
        warehouse_ids=[ids["wh2"]],
    )

    # 1. 范围外用户读不到 (drifts 过滤)、写报 403 DATA_SCOPE_DENIED
    csrf_s = _login(json_client, "twin-res-scoped")
    assert json_client.get("/api/v1/twin/drifts").json()["total"] == 0
    denied_resp = json_client.post(
        f"/api/v1/twin/drifts/{d_non_id}/resolve",
        json={"expectedVersion": 1},
        headers={"X-CSRF-Token": csrf_s, "Idempotency-Key": "res-denied-1"},
    )
    assert denied_resp.status_code == 403
    assert denied_resp.json()["code"] == "DATA_SCOPE_DENIED"

    # 2. AI 直接执行 medium 动作: 非钱账纠偏直接 closed
    agent_principal = Principal(
        user_id=admin_id,
        roles=frozenset({Role.ADMIN.value}),
        actor_type=ActorType.AGENT,
        agent_id="twin-agent",
        on_behalf_of=admin_id,
        channel="mcp",
        run_id="twin-run-1",
    )
    json_client.cookies.clear()
    json_client.app.dependency_overrides[get_principal] = lambda: agent_principal
    try:
        # 版本冲突 409
        conflict_resp = json_client.post(
            f"/api/v1/twin/drifts/{d_non_id}/resolve",
            json={"expectedVersion": 99},
            headers={"Idempotency-Key": "res-conflict-1"},
        )
        assert conflict_resp.status_code == 409

        r_non = json_client.post(
            f"/api/v1/twin/drifts/{d_non_id}/resolve",
            json={"expectedVersion": 1, "note": "同步asin"},
            headers={"Idempotency-Key": "res-non-1"},
        )
        assert r_non.status_code == 200, r_non.text
        assert r_non.json()["status"] == "resolving"
        non_undo_id = r_non.json()["undoId"]
        assert non_undo_id

        # 3. 钱账库存偏差: 仅生成 StockCount(draft), 不修改 StockBalance.on_hand 或 StockMovement
        r_inv = json_client.post(
            f"/api/v1/twin/drifts/{d_inv_id}/resolve",
            json={"expectedVersion": 1, "note": "盘点差异"},
            headers={"Idempotency-Key": "res-inv-1"},
        )
        assert r_inv.status_code == 200, r_inv.text
        inv_body = r_inv.json()
        assert inv_body["status"] == "resolving"
        assert inv_body["draftKind"] == "StockCount"
        assert inv_body["correctionRef"] == f"StockCount:{inv_body['draftId']}"
        inv_undo_id = inv_body["undoId"]

        # 4. 钱账财务偏差: 仅生成 Voucher(draft), 不自动过账
        r_fin = json_client.post(
            f"/api/v1/twin/drifts/{d_fin_id}/resolve",
            json={"expectedVersion": 1, "period": "2026-11", "note": "资金差"},
            headers={"Idempotency-Key": "res-fin-1"},
        )
        assert r_fin.status_code == 200, r_fin.text
        fin_body = r_fin.json()
        assert fin_body["status"] == "resolving"
        assert fin_body["draftKind"] == "Voucher"
        assert fin_body["correctionRef"] == f"Voucher:{fin_body['draftId']}"
        fin_undo_id = fin_body["undoId"]
    finally:
        json_client.app.dependency_overrides.clear()

    # 全新 Session 验证持久化结果、未改库存余额、且草稿均处于 draft 状态
    with Session(api_engine) as verify_sess:
        bal_row = verify_sess.get(StockBalance, ids["bal1"])
        assert bal_row is not None and bal_row.on_hand == 100
        assert verify_sess.scalar(select(func.count(StockMovement.id))) == 0
        sc_row = verify_sess.get(StockCount, UUID(inv_body["draftId"]))
        assert sc_row is not None and sc_row.status == "draft"
        v_row = verify_sess.get(Voucher, UUID(fin_body["draftId"]))
        assert v_row is not None and v_row.state == "draft" and v_row.docstatus == 0
        assert v_row.total_debit == Decimal("25.0000")
        assert v_row.total_credit == Decimal("25.0000")
        audits = list(
            verify_sess.scalars(select(AuditLog).where(AuditLog.action == "TwinDrift.resolve"))
        )
        assert len(audits) == 3
        assert all(a.actor_type == "agent" and a.on_behalf_of == str(admin_id) for a in audits)
        chain_res = verify_audit_chain(verify_sess)
        assert chain_res.ok, chain_res.reason

    # 5. 24h 撤销 (真人执行 critical 撤销): 撤销非钱账 resolve 并级联删除草稿, 恢复 open
    csrf_a = _login(json_client, "twin-res-admin")
    undo_non = json_client.post(
        f"/api/v1/agent/suggestions/{non_undo_id}/undo",
        headers={"X-CSRF-Token": csrf_a, "Idempotency-Key": "undo-non-1"},
    )
    assert undo_non.status_code == 200, undo_non.text
    undo_inv = json_client.post(
        f"/api/v1/agent/suggestions/{inv_undo_id}/undo",
        headers={"X-CSRF-Token": csrf_a, "Idempotency-Key": "undo-inv-1"},
    )
    assert undo_inv.status_code == 200, undo_inv.text
    undo_fin = json_client.post(
        f"/api/v1/agent/suggestions/{fin_undo_id}/undo",
        headers={"X-CSRF-Token": csrf_a, "Idempotency-Key": "undo-fin-1"},
    )
    assert undo_fin.status_code == 200, undo_fin.text

    with Session(api_engine) as after_undo:
        assert after_undo.get(StockCount, UUID(inv_body["draftId"])) is None
        assert after_undo.get(Voucher, UUID(fin_body["draftId"])) is None
        d_non_row = after_undo.get(TwinDrift, UUID(d_non_id))
        d_inv_row = after_undo.get(TwinDrift, UUID(d_inv_id))
        d_fin_row = after_undo.get(TwinDrift, UUID(d_fin_id))
        assert (
            d_non_row is not None
            and d_non_row.status == "open"
            and d_non_row.correction_ref is None
            and d_non_row.resolution_note is None
        )
        assert (
            d_inv_row is not None
            and d_inv_row.status == "open"
            and d_inv_row.correction_ref is None
        )
        assert (
            d_fin_row is not None
            and d_fin_row.status == "open"
            and d_fin_row.correction_ref is None
        )


def test_twin_drifts_accept_escalate_undo_and_idempotency(
    json_client: TestClient, api_engine
) -> None:
    with Session(api_engine) as session, session.begin():
        admin_id = _seed_user(session, "twin-ae-admin", Role.ADMIN)
        uploader_id = _seed_user(session, "twin-ae-uploader", Role.ADMIN)
        other_admin_id = _seed_user(session, "twin-ae-other", Role.ADMIN)
        ids = _seed_core_entities(session, uploader_id)

        drift_non_money = _seed_drift(
            session,
            entity_type="Listing",
            entity_id=ids["listing1"],
            store_id=ids["store1"],
            money_impact=False,
            field="status",
            created_by=admin_id,
        )
        drift_money = _seed_drift(
            session,
            entity_type="Voucher",
            entity_id=ids["voucher1"],
            store_id=ids["store1"],
            money_impact=True,
            field="total_debit",
            created_by=admin_id,
            provenance={"batchId": str(ids["batch1"])},
        )
        d_non_id = str(drift_non_money.id)
        d_money_id = str(drift_money.id)

    agent_principal = Principal(
        user_id=admin_id,
        roles=frozenset({Role.ADMIN.value}),
        actor_type=ActorType.AGENT,
        agent_id="twin-agent-2",
        on_behalf_of=admin_id,
        channel="mcp",
    )
    json_client.app.dependency_overrides[get_principal] = lambda: agent_principal
    try:
        # 1. 空 reason 422
        assert (
            json_client.post(
                f"/api/v1/twin/drifts/{d_non_id}/accept",
                json={"reason": "   "},
                headers={"Idempotency-Key": "acc-empty"},
            ).status_code
            == 422
        )

        # 2. AI 对钱账偏差 accept 返回 403 RISK_BLOCKED
        ai_block = json_client.post(
            f"/api/v1/twin/drifts/{d_money_id}/accept",
            json={"reason": "尝试忽略钱账差", "expectedVersion": 1},
            headers={"Idempotency-Key": "acc-money-ai"},
        )
        assert ai_block.status_code == 403
        assert ai_block.json()["code"] == "RISK_BLOCKED"

        # 3. AI 对非钱账偏差 accept 成功 + 幂等回放 + 同键不同体 409
        acc_ok = json_client.post(
            f"/api/v1/twin/drifts/{d_non_id}/accept",
            json={"reason": "已知延迟", "expectedVersion": 1},
            headers={"Idempotency-Key": "acc-non-1"},
        )
        assert acc_ok.status_code == 200, acc_ok.text
        assert acc_ok.json()["status"] == "accepted"
        acc_undo_id = acc_ok.json()["undoId"]

        acc_replay = json_client.post(
            f"/api/v1/twin/drifts/{d_non_id}/accept",
            json={"reason": "已知延迟", "expectedVersion": 1},
            headers={"Idempotency-Key": "acc-non-1"},
        )
        assert acc_replay.status_code == 200
        assert acc_replay.json()["version"] == acc_ok.json()["version"]

        acc_mismatch = json_client.post(
            f"/api/v1/twin/drifts/{d_non_id}/accept",
            json={"reason": "另一个原因", "expectedVersion": 1},
            headers={"Idempotency-Key": "acc-non-1"},
        )
        assert acc_mismatch.status_code == 409

        # 4. AI escalate 钱账偏差: 写站内 Notification 给来源批次上传人 uploader_id
        esc_ok = json_client.post(
            f"/api/v1/twin/drifts/{d_money_id}/escalate",
            json={
                "expectedVersion": 1,
                "reason": "需财务核实",
                "attempts": [{"step": "check_ledger"}],
                "evidence": [{"ref": "batch"}],
            },
            headers={"Idempotency-Key": "esc-1"},
        )
        assert esc_ok.status_code == 200, esc_ok.text
        esc_body = esc_ok.json()
        assert esc_body["status"] == "escalated"
        assert esc_body["assigneeUserId"] == str(uploader_id)
        assert esc_body["agentAttempts"] == 1
        esc_undo_id = esc_body["undoId"]
        notif_id = UUID(esc_body["notificationId"])
    finally:
        json_client.app.dependency_overrides.clear()

    with Session(api_engine) as sess:
        notif = sess.get(Notification, notif_id)
        assert notif is not None
        assert notif.recipient_user_id == uploader_id
        assert notif.status == "unread"
        assert notif.ref_entity == "TwinDrift"
        assert notif.ref_id == d_money_id

    # 5. 真人撤销 accept 与 escalate (验证清理站内未读通知)
    csrf_a = _login(json_client, "twin-ae-admin")
    assert (
        json_client.post(
            f"/api/v1/agent/suggestions/{acc_undo_id}/undo",
            headers={"X-CSRF-Token": csrf_a, "Idempotency-Key": "undo-acc-1"},
        ).status_code
        == 200
    )
    assert (
        json_client.post(
            f"/api/v1/agent/suggestions/{esc_undo_id}/undo",
            headers={"X-CSRF-Token": csrf_a, "Idempotency-Key": "undo-esc-1"},
        ).status_code
        == 200
    )

    with Session(api_engine) as sess2:
        assert sess2.get(Notification, notif_id) is None
        assert sess2.get(TwinDrift, UUID(d_non_id)).status == "open"
        assert sess2.get(TwinDrift, UUID(d_money_id)).status == "open"

    # 6. 真人确认接受钱账偏差 + 幂等隔离 (他人同键各自独立执行 + 权限收回后同键回放 404)
    acc_human = json_client.post(
        f"/api/v1/twin/drifts/{d_money_id}/accept",
        json={"reason": "会计已核对时间差", "expectedVersion": 3},
        headers={"X-CSRF-Token": csrf_a, "Idempotency-Key": "shared-key-1"},
    )
    assert acc_human.status_code == 200, acc_human.text
    assert acc_human.json()["status"] == "accepted"

    # 他人用相同 Idempotency-Key 调用同一路由: 独立执行, 偏差已 accepted 故报 409
    csrf_other = _login(json_client, "twin-ae-other")
    other_resp = json_client.post(
        f"/api/v1/twin/drifts/{d_money_id}/accept",
        json={"reason": "会计已核对时间差", "expectedVersion": 3},
        headers={"X-CSRF-Token": csrf_other, "Idempotency-Key": "shared-key-1"},
    )
    assert other_resp.status_code == 409
    assert other_admin_id != admin_id

    # 收回 admin 权限后同键回放应返回 404
    with Session(api_engine) as sess3, sess3.begin():
        revoke_role(sess3, admin_id, Role.ADMIN.value)
    csrf_revoked = _login(json_client, "twin-ae-admin")
    revoked_replay = json_client.post(
        f"/api/v1/twin/drifts/{d_money_id}/accept",
        json={"reason": "会计已核对时间差", "expectedVersion": 3},
        headers={"X-CSRF-Token": csrf_revoked, "Idempotency-Key": "shared-key-1"},
    )
    assert revoked_replay.status_code == 404
