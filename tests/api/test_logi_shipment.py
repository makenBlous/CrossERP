"""P2-01-shipment 头程运单 6 接口、双仓范围、在途结转、费用核对、审批撤销与幂等测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.logi_shipments import (
    get_logistics_shipments,
    get_logistics_shipments_by_id,
    post_logistics_shipments,
    post_logistics_shipments_by_id_arrive,
    post_logistics_shipments_by_id_charges,
    post_logistics_shipments_by_id_depart,
)
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    Batch,
    Carrier,
    EntityEvent,
    FreightCheck,
    IamPermissionOverride,
    Shipment,
    ShipmentCharge,
    ShipmentLine,
    Sku,
    StockBalance,
    StockMovement,
    TrackingEvent,
    UserRole,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    warehouse_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Shipment-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="shipment api test",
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
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Shipment-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_logistics_env(engine: Any) -> dict[str, Any]:
    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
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
        name="德国海外仓",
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
        name="中远海运",
        status="active",
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    carrier_inactive = Carrier(
        id=uuid4(),
        name="停运物流",
        status="inactive",
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    sku_a = Sku(
        id=uuid4(),
        store_id=None,
        platform_sku="AMZ-SHIP-01",
        internal_sku="SKU-SHIP-01",
        title="测试头程商品A",
        active=True,
        aliases_json=[],
        source_refs_json=[],
        created_at=now,
        updated_at=now,
    )
    sku_b = Sku(
        id=uuid4(),
        store_id=None,
        platform_sku="AMZ-SHIP-02",
        internal_sku="SKU-SHIP-02",
        title="测试头程商品B",
        active=True,
        aliases_json=[],
        source_refs_json=[],
        created_at=now,
        updated_at=now,
    )
    batch_a = Batch(
        id=uuid4(),
        batch_no="B-SHIP-001",
        internal_sku="SKU-SHIP-01",
        expires_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        if session.get(Warehouse, TRANSIT_WAREHOUSE_ID) is None:
            session.add(
                Warehouse(
                    id=TRANSIT_WAREHOUSE_ID,
                    name="系统在途仓",
                    kind="transit",
                    country="INT",
                    owner="system",
                    status="active",
                    version=1,
                    created_by=None,
                    created_at=now,
                    updated_at=now,
                )
            )
        session.add_all(
            [wh_origin, wh_dest, wh_other, carrier, carrier_inactive, sku_a, sku_b, batch_a]
        )
        session.flush()
        # 发出仓初始库存: SKU-SHIP-01 (batch_a) 20 件共 400 元; SKU-SHIP-02 10 件共 150 元
        post_stock_movement(
            session,
            warehouse_id=wh_origin.id,
            internal_sku="SKU-SHIP-01",
            batch_id=batch_a.id,
            qty_delta=20,
            value_delta_minor=4_000_000,
            source_type="seed",
            source_id=uuid4(),
            posted_at=now,
            currency="CNY",
            is_sellable=True,
        )
        post_stock_movement(
            session,
            warehouse_id=wh_origin.id,
            internal_sku="SKU-SHIP-02",
            batch_id=None,
            qty_delta=10,
            value_delta_minor=1_500_000,
            source_type="seed",
            source_id=uuid4(),
            posted_at=now,
            currency="CNY",
            is_sellable=True,
        )
    return {
        "wh_origin": wh_origin.id,
        "wh_dest": wh_dest.id,
        "wh_other": wh_other.id,
        "carrier": carrier.id,
        "carrier_inactive": carrier_inactive.id,
        "sku_a": "SKU-SHIP-01",
        "sku_b": "SKU-SHIP-02",
        "batch_a": batch_a.id,
    }


def _balance_snapshot(
    engine: Any, warehouse_id: UUID, internal_sku: str, batch_id: UUID | None
) -> tuple[int, int]:
    batch_key = "" if batch_id is None else str(batch_id)
    with Session(engine) as session:
        bal = session.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == warehouse_id,
                StockBalance.internal_sku == internal_sku,
                StockBalance.batch_key == batch_key,
            )
        )
        if bal is None:
            return 0, 0
        return bal.on_hand, to_amount_minor(bal.balance_amount_minor)


def test_shipment_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/logistics/shipments",
            "get",
            get_logistics_shipments,
            "Shipment",
            "Shipment.list",
            "shipment:read",
            "none",
            "none",
        ),
        (
            "/api/v1/logistics/shipments",
            "post",
            post_logistics_shipments,
            "Shipment",
            "Shipment.create",
            "shipment:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/logistics/shipments/{id}",
            "get",
            get_logistics_shipments_by_id,
            "Shipment",
            "Shipment.get",
            "shipment:read",
            "none",
            "none",
        ),
        (
            "/api/v1/logistics/shipments/{id}/charges",
            "post",
            post_logistics_shipments_by_id_charges,
            "Shipment",
            "Shipment.charges",
            "shipment:write",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/logistics/shipments/{id}/depart",
            "post",
            post_logistics_shipments_by_id_depart,
            "Shipment",
            "Shipment.depart",
            "shipment:write",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/logistics/shipments/{id}/arrive",
            "post",
            post_logistics_shipments_by_id_arrive,
            "Shipment",
            "Shipment.arrive",
            "shipment:write",
            "high",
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


def test_shipment_auth_csrf_permissions_and_static_validation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_logistics_env(engine)
    admin = _make_user(engine, f"ship-adm-{uuid4().hex[:8]}", roles=("owner_manager",))
    no_perm_name = f"ship-noperm-{uuid4().hex[:8]}"
    _make_user(engine, no_perm_name, roles=("customer_service",))

    valid_create = {
        "carrierId": str(seeded["carrier"]),
        "originWarehouseId": str(seeded["wh_origin"]),
        "destinationWarehouseId": str(seeded["wh_dest"]),
        "eta": "2026-12-01",
        "lines": [{"internalSku": seeded["sku_a"], "qty": 2, "batchId": str(seeded["batch_a"])}],
    }
    valid_charges = {
        "expectedVersion": 1,
        "charges": [{"chargeType": "freight", "amount": {"amountMinor": 10000, "currency": "CNY"}}],
    }
    valid_dt = {"expectedVersion": 1, "occurredAt": "2026-11-25T10:00:00Z"}
    missing_id = str(uuid4())

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/logistics/shipments").status_code == 401
        assert client.get(f"/api/v1/logistics/shipments/{missing_id}").status_code == 401
        assert client.post("/api/v1/logistics/shipments", json=valid_create).status_code == 401
        assert (
            client.post(
                f"/api/v1/logistics/shipments/{missing_id}/charges", json=valid_charges
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/logistics/shipments/{missing_id}/depart", json=valid_dt
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/logistics/shipments/{missing_id}/arrive", json=valid_dt
            ).status_code
            == 401
        )

        # 2. 登录但缺 CSRF -> 403 CSRF_INVALID
        csrf = _login(client, no_perm_name)
        for path, payload in (
            ("/api/v1/logistics/shipments", valid_create),
            (f"/api/v1/logistics/shipments/{missing_id}/charges", valid_charges),
            (f"/api/v1/logistics/shipments/{missing_id}/depart", valid_dt),
            (f"/api/v1/logistics/shipments/{missing_id}/arrive", valid_dt),
        ):
            bad_csrf = client.post(path, headers={"X-CSRF-Token": "wrong"}, json=payload)
            assert bad_csrf.status_code == 403
            assert bad_csrf.json()["code"] == "CSRF_INVALID"

        # 3. 有效 CSRF 但无功能权限 -> 404
        assert client.get("/api/v1/logistics/shipments").status_code == 404
        assert client.get(f"/api/v1/logistics/shipments/{missing_id}").status_code == 404
        for path, payload in (
            ("/api/v1/logistics/shipments", valid_create),
            (f"/api/v1/logistics/shipments/{missing_id}/charges", valid_charges),
            (f"/api/v1/logistics/shipments/{missing_id}/depart", valid_dt),
            (f"/api/v1/logistics/shipments/{missing_id}/arrive", valid_dt),
        ):
            res = client.post(path, headers={"X-CSRF-Token": csrf}, json=payload)
            assert res.status_code == 404

        # 4. 管理员测试 404、extra="forbid"、禁 transit 仓与输入校验
        client.cookies.clear()
        app.dependency_overrides[get_principal] = lambda: admin

        assert client.get(f"/api/v1/logistics/shipments/{missing_id}").status_code == 404
        assert client.get("/api/v1/logistics/shipments/bad-uuid").status_code == 404
        assert (
            client.post(
                f"/api/v1/logistics/shipments/{missing_id}/charges", json=valid_charges
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/shipments/bad-uuid/depart", json=valid_dt
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/logistics/shipments/{missing_id}/arrive", json=valid_dt
            ).status_code
            == 404
        )

        # extra="forbid"
        extra_res = client.post(
            "/api/v1/logistics/shipments",
            json={**valid_create, "extraField": "nope"},
        )
        assert extra_res.status_code == 422
        assert extra_res.json()["code"] == "VALIDATION_ERROR"

        # 禁 transit 仓 (origin 或 destination)
        for bad_wh_payload in (
            {**valid_create, "originWarehouseId": str(TRANSIT_WAREHOUSE_ID)},
            {**valid_create, "destinationWarehouseId": str(TRANSIT_WAREHOUSE_ID)},
        ):
            transit_res = client.post("/api/v1/logistics/shipments", json=bad_wh_payload)
            assert transit_res.status_code == 422, transit_res.text
            assert transit_res.json()["code"] == "VALIDATION_FAILED"
            assert transit_res.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 同仓拒绝
        same_wh = client.post(
            "/api/v1/logistics/shipments",
            json={**valid_create, "destinationWarehouseId": str(seeded["wh_origin"])},
        )
        assert same_wh.status_code == 422
        assert same_wh.json()["code"] == "VALIDATION_FAILED"

        # 停用承运商、未知 SKU、不匹配批次拒绝
        inactive_car = client.post(
            "/api/v1/logistics/shipments",
            json={**valid_create, "carrierId": str(seeded["carrier_inactive"])},
        )
        assert inactive_car.status_code == 422

        bad_sku = client.post(
            "/api/v1/logistics/shipments",
            json={**valid_create, "lines": [{"internalSku": "NO-SUCH-SKU", "qty": 1}]},
        )
        assert bad_sku.status_code == 422

        # eta 禁 bool/int/非法格式
        for bad_eta in (True, 1700000000, "2026/12/01"):
            res_eta = client.post(
                "/api/v1/logistics/shipments",
                json={**valid_create, "eta": bad_eta},
            )
            assert res_eta.status_code == 422

        # 正常建单用于校验 depart/arrive occurredAt 拒数字/bool/无时区
        created = client.post("/api/v1/logistics/shipments", json=valid_create)
        assert created.status_code == 201, created.text
        ship_id = created.json()["id"]

        for bad_ts in (1700000000, True, "2026-11-25T10:00:00"):
            bad_dep = client.post(
                f"/api/v1/logistics/shipments/{ship_id}/depart",
                json={"expectedVersion": 1, "occurredAt": bad_ts},
            )
            assert bad_dep.status_code == 422
            bad_arr = client.post(
                f"/api/v1/logistics/shipments/{ship_id}/arrive",
                json={"expectedVersion": 1, "occurredAt": bad_ts},
            )
            assert bad_arr.status_code == 422

    engine.dispose()


def test_shipment_dual_warehouse_scope_and_unimplemented_dimension(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_logistics_env(engine)

    admin = _make_user(engine, f"sc-adm-{uuid4().hex[:8]}", roles=("owner_manager",))
    only_origin = _make_user(
        engine,
        f"sc-ori-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"]],
    )
    only_dest = _make_user(
        engine,
        f"sc-dst-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
        warehouse_ids=[seeded["wh_dest"]],
    )
    empty_wh = _make_user(
        engine,
        f"sc-emp-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
        warehouse_ids=[],
    )
    both_wh = _make_user(
        engine,
        f"sc-both-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    purchaser = _make_user(
        engine,
        f"sc-pur-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
    )

    with TestClient(app) as client:
        # 管理员创建一笔 origin -> dest 运单和一笔 origin -> other 运单
        app.dependency_overrides[get_principal] = lambda: admin
        s1_res = client.post(
            "/api/v1/logistics/shipments",
            json={
                "carrierId": str(seeded["carrier"]),
                "originWarehouseId": str(seeded["wh_origin"]),
                "destinationWarehouseId": str(seeded["wh_dest"]),
                "lines": [
                    {
                        "internalSku": seeded["sku_a"],
                        "qty": 3,
                        "batchId": str(seeded["batch_a"]),
                    }
                ],
            },
        )
        assert s1_res.status_code == 201, s1_res.text
        s1_id = s1_res.json()["id"]

        s2_res = client.post(
            "/api/v1/logistics/shipments",
            json={
                "carrierId": str(seeded["carrier"]),
                "originWarehouseId": str(seeded["wh_origin"]),
                "destinationWarehouseId": str(seeded["wh_other"]),
                "lines": [{"internalSku": seeded["sku_b"], "qty": 2}],
            },
        )
        assert s2_res.status_code == 201, s2_res.text

        # 只有单侧仓库授权或空仓授权: 列表不可见, 详情 404, 写 403 DATA_SCOPE_DENIED
        for restricted in (only_origin, only_dest, empty_wh):
            app.dependency_overrides[get_principal] = lambda r=restricted: r
            lst = client.get("/api/v1/logistics/shipments")
            assert lst.status_code == 200
            assert lst.json()["items"] == []
            assert lst.json()["total"] == 0

            det = client.get(f"/api/v1/logistics/shipments/{s1_id}")
            assert det.status_code == 404

            cre = client.post(
                "/api/v1/logistics/shipments",
                json={
                    "carrierId": str(seeded["carrier"]),
                    "originWarehouseId": str(seeded["wh_origin"]),
                    "destinationWarehouseId": str(seeded["wh_dest"]),
                    "lines": [{"internalSku": seeded["sku_b"], "qty": 1}],
                },
            )
            assert cre.status_code == 403
            assert cre.json()["code"] == "DATA_SCOPE_DENIED"

            for path, body in (
                (
                    f"/api/v1/logistics/shipments/{s1_id}/charges",
                    {
                        "expectedVersion": 1,
                        "charges": [
                            {
                                "chargeType": "freight",
                                "amount": {"amountMinor": 10000, "currency": "CNY"},
                            }
                        ],
                    },
                ),
                (
                    f"/api/v1/logistics/shipments/{s1_id}/depart",
                    {"expectedVersion": 1, "occurredAt": "2026-11-25T10:00:00Z"},
                ),
                (
                    f"/api/v1/logistics/shipments/{s1_id}/arrive",
                    {"expectedVersion": 1, "occurredAt": "2026-11-26T10:00:00Z"},
                ),
            ):
                wr = client.post(path, json=body)
                assert wr.status_code == 403
                assert wr.json()["code"] == "DATA_SCOPE_DENIED"

        # 同时拥有 origin + dest 双仓授权: 仅看到 s1 (看不到 origin->other 的 s2), 详情 200
        app.dependency_overrides[get_principal] = lambda: both_wh
        both_list = client.get("/api/v1/logistics/shipments")
        assert both_list.status_code == 200
        assert both_list.json()["total"] == 1
        assert both_list.json()["items"][0]["id"] == s1_id

        both_det = client.get(f"/api/v1/logistics/shipments/{s1_id}")
        assert both_det.status_code == 200
        assert both_det.json()["id"] == s1_id

        # 未实现维度 (purchaser 含 purchaseOrder): 全 6 接口返回 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: purchaser
        for call in (
            lambda: client.get("/api/v1/logistics/shipments"),
            lambda: client.get(f"/api/v1/logistics/shipments/{s1_id}"),
            lambda: client.post(
                "/api/v1/logistics/shipments",
                json={
                    "carrierId": str(seeded["carrier"]),
                    "originWarehouseId": str(seeded["wh_origin"]),
                    "destinationWarehouseId": str(seeded["wh_dest"]),
                    "lines": [{"internalSku": seeded["sku_b"], "qty": 1}],
                },
            ),
            lambda: client.post(
                f"/api/v1/logistics/shipments/{s1_id}/charges",
                json={
                    "expectedVersion": 1,
                    "charges": [
                        {
                            "chargeType": "freight",
                            "amount": {"amountMinor": 10000, "currency": "CNY"},
                        }
                    ],
                },
            ),
            lambda: client.post(
                f"/api/v1/logistics/shipments/{s1_id}/depart",
                json={"expectedVersion": 1, "occurredAt": "2026-11-25T10:00:00Z"},
            ),
            lambda: client.post(
                f"/api/v1/logistics/shipments/{s1_id}/arrive",
                json={"expectedVersion": 1, "occurredAt": "2026-11-26T10:00:00Z"},
            ),
        ):
            res = call()
            assert res.status_code == 403
            assert res.json()["code"] == "DATA_SCOPE_DENIED"
            assert res.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    engine.dispose()


def test_shipment_create_medium_undo_dual_scope_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_logistics_env(engine)

    human_full = _make_user(
        engine,
        f"undo-full-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=("agent_suggestion:create", "agent_suggestion:read"),
    )
    human_partial = _make_user(
        engine,
        f"undo-part-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:write", "agent_suggestion:create", "agent_suggestion:read"),
        warehouse_ids=[seeded["wh_origin"]],
    )
    agent = Principal(
        user_id=human_full.user_id,
        roles=human_full.roles,
        actor_type=ActorType.AGENT,
        agent_id="logi-agent",
        on_behalf_of=human_full.user_id,
        delegation_id="dlg-ship-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: agent
        created = client.post(
            "/api/v1/logistics/shipments",
            headers={"Idempotency-Key": "ag-ship-undo-1", "X-Request-ID": "req-ship-undo-1"},
            json={
                "carrierId": str(seeded["carrier"]),
                "originWarehouseId": str(seeded["wh_origin"]),
                "destinationWarehouseId": str(seeded["wh_dest"]),
                "eta": "2026-12-10",
                "lines": [
                    {
                        "internalSku": seeded["sku_a"],
                        "qty": 4,
                        "batchId": str(seeded["batch_a"]),
                    }
                ],
            },
        )
        assert created.status_code == 201, created.text
        ship_id = UUID(created.json()["id"])
        undo_id = created.json()["undoId"]

        # 只有单侧仓库授权的人撤销被 403 DATA_SCOPE_DENIED 拒绝 (验证 before 含双仓键)
        app.dependency_overrides[get_principal] = lambda: human_partial
        denied_undo = client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
        assert denied_undo.status_code == 403
        assert denied_undo.json()["code"] == "DATA_SCOPE_DENIED"

        # 双仓有权人查看每日摘要并撤销成功
        app.dependency_overrides[get_principal] = lambda: human_full
        summary = client.get("/api/v1/agent/daily-summary")
        assert summary.status_code == 200
        assert summary.json()["count"] == 1

        ok_undo = client.post(
            f"/api/v1/agent/suggestions/{undo_id}/undo",
            headers={"X-Request-ID": "req-ship-undo-exec"},
        )
        assert ok_undo.status_code == 200, ok_undo.text
        assert ok_undo.json()["undone"] is True

    with Session(engine) as fresh:
        assert fresh.get(Shipment, ship_id) is None
        ship_lines = list(
            fresh.scalars(select(ShipmentLine).where(ShipmentLine.shipment_id == ship_id))
        )
        assert ship_lines == []
        audits = list(
            fresh.scalars(
                select(AuditLog).where(
                    AuditLog.action.in_(("Shipment.create", "AgentSuggestion.undo"))
                )
            )
        )
        assert len(audits) == 2
        create_audit = next(a for a in audits if a.action == "Shipment.create")
        assert create_audit.actor_type == "agent"
        assert create_audit.on_behalf_of == str(human_full.user_id)
        assert create_audit.request_id == "req-ship-undo-1"
    engine.dispose()


def test_shipment_depart_arrive_approval_and_negative_stock(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_logistics_env(engine)

    initiator = _make_user(
        engine,
        f"ship-init-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
    )
    approver = _make_user(
        engine,
        f"ship-appr-{uuid4().hex[:8]}",
        roles=("finance",),
        permissions=("approval:approve", "approval:read"),
    )
    agent = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="logi-agent",
        on_behalf_of=initiator.user_id,
        delegation_id="dlg-ship-2",
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. 新建超库存数量运单并验证人类自动生效 depart 被 NEGATIVE_STOCK_DENIED 拒绝
        app.dependency_overrides[get_principal] = lambda: initiator
        over_ship = client.post(
            "/api/v1/logistics/shipments",
            json={
                "carrierId": str(seeded["carrier"]),
                "originWarehouseId": str(seeded["wh_origin"]),
                "destinationWarehouseId": str(seeded["wh_dest"]),
                "lines": [
                    {"internalSku": seeded["sku_a"], "qty": 999, "batchId": str(seeded["batch_a"])}
                ],
            },
        )
        assert over_ship.status_code == 201
        over_id = over_ship.json()["id"]

        neg_dep = client.post(
            f"/api/v1/logistics/shipments/{over_id}/depart",
            json={"expectedVersion": 1, "occurredAt": "2026-11-25T10:00:00Z"},
        )
        assert neg_dep.status_code == 422, neg_dep.text
        assert neg_dep.json()["code"] == "VALIDATION_FAILED"
        assert neg_dep.json()["details"]["rule"] == "NEGATIVE_STOCK_DENIED"
        assert _balance_snapshot(
            engine, seeded["wh_origin"], seeded["sku_a"], seeded["batch_a"]
        ) == (20, 4_000_000)

        # 2. 新建正常多行运单:
        # 5 件 SKU-A (batch_a, 均价 20 元 -> 1_000_000) + 4 件 SKU-B (无批次, 均价 15 元 -> 600_000)
        ship_res = client.post(
            "/api/v1/logistics/shipments",
            json={
                "carrierId": str(seeded["carrier"]),
                "originWarehouseId": str(seeded["wh_origin"]),
                "destinationWarehouseId": str(seeded["wh_dest"]),
                "eta": "2026-12-05",
                "lines": [
                    {"internalSku": seeded["sku_a"], "qty": 5, "batchId": str(seeded["batch_a"])},
                    {"internalSku": seeded["sku_b"], "qty": 4},
                ],
            },
        )
        assert ship_res.status_code == 201, ship_res.text
        ship_id = UUID(ship_res.json()["id"])

        # 验证 planned 状态不允许 arrive (409 ILLEGAL_TRANSITION) & 版本冲突 (409 CONFLICT_VERSION)
        bad_arr = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/arrive",
            json={"expectedVersion": 1, "occurredAt": "2026-11-26T10:00:00Z"},
        )
        assert bad_arr.status_code == 409
        assert bad_arr.json()["code"] == "ILLEGAL_TRANSITION"

        bad_ver = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/depart",
            json={"expectedVersion": 99, "occurredAt": "2026-11-25T10:00:00Z"},
        )
        assert bad_ver.status_code == 409
        assert bad_ver.json()["code"] == "CONFLICT_VERSION"

        # 3. 配置审批规则后, Agent 发起高风险 depart -> 审批前数据库零变更
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    approval_type="shipment",
                    version=1,
                    steps_json=[{"kind": "role", "role": "finance"}],
                    enabled=True,
                    updated_by=initiator.user_id,
                    updated_at=datetime.now(UTC),
                )
            )
        app.dependency_overrides[get_principal] = lambda: agent
        dep_req = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/depart",
            headers={"Idempotency-Key": "ag-dep-1", "X-Request-ID": "req-ag-dep-1"},
            json={"expectedVersion": 1, "occurredAt": "2026-11-25T10:00:00Z"},
        )
        assert dep_req.status_code == 200, dep_req.text
        assert dep_req.json()["applied"] is False
        dep_approval_id = dep_req.json()["approvalId"]

        with Session(engine) as fresh:
            row = fresh.get(Shipment, ship_id)
            assert row is not None and row.status == "planned" and row.version == 1
            tracking_events = list(
                fresh.scalars(select(TrackingEvent).where(TrackingEvent.shipment_id == ship_id))
            )
            assert tracking_events == []
        assert _balance_snapshot(
            engine, seeded["wh_origin"], seeded["sku_a"], seeded["batch_a"]
        ) == (20, 4_000_000)
        assert _balance_snapshot(
            engine, TRANSIT_WAREHOUSE_ID, seeded["sku_a"], seeded["batch_a"]
        ) == (0, 0)

        # 4. 审批人批准 depart -> 扣发出仓、等额入在途仓、生成 TrackingEvent & EntityEvent
        app.dependency_overrides[get_principal] = lambda: approver
        dec_dep = client.post(
            f"/api/v1/approvals/{dep_approval_id}/decide",
            json={"decision": "approve", "comment": "同意发运"},
        )
        assert dec_dep.status_code == 200, dec_dep.text

        assert _balance_snapshot(
            engine, seeded["wh_origin"], seeded["sku_a"], seeded["batch_a"]
        ) == (15, 3_000_000)
        assert _balance_snapshot(
            engine, seeded["wh_origin"], seeded["sku_b"], None
        ) == (6, 900_000)
        assert _balance_snapshot(
            engine, TRANSIT_WAREHOUSE_ID, seeded["sku_a"], seeded["batch_a"]
        ) == (5, 1_000_000)
        assert _balance_snapshot(
            engine, TRANSIT_WAREHOUSE_ID, seeded["sku_b"], None
        ) == (4, 600_000)

        # 5. Agent 发起高风险 arrive -> 审批前在途未动 -> 审批通过后等额转入目的仓
        app.dependency_overrides[get_principal] = lambda: agent
        arr_req = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/arrive",
            headers={"Idempotency-Key": "ag-arr-1", "X-Request-ID": "req-ag-arr-1"},
            json={"expectedVersion": 2, "occurredAt": "2026-11-28T12:30:00+08:00"},
        )
        assert arr_req.status_code == 200, arr_req.text
        assert arr_req.json()["applied"] is False
        arr_approval_id = arr_req.json()["approvalId"]

        app.dependency_overrides[get_principal] = lambda: approver
        dec_arr = client.post(
            f"/api/v1/approvals/{arr_approval_id}/decide",
            json={"decision": "approve", "comment": "确认到仓"},
        )
        assert dec_arr.status_code == 200, dec_arr.text

        assert _balance_snapshot(
            engine, TRANSIT_WAREHOUSE_ID, seeded["sku_a"], seeded["batch_a"]
        ) == (0, 0)
        assert _balance_snapshot(
            engine, TRANSIT_WAREHOUSE_ID, seeded["sku_b"], None
        ) == (0, 0)
        assert _balance_snapshot(
            engine, seeded["wh_dest"], seeded["sku_a"], seeded["batch_a"]
        ) == (5, 1_000_000)
        assert _balance_snapshot(
            engine, seeded["wh_dest"], seeded["sku_b"], None
        ) == (4, 600_000)

        # 6. 检查 ShipmentDetail 严格匹配 OpenAPI (无多余计算/内部字段)
        app.dependency_overrides[get_principal] = lambda: initiator
        det_res = client.get(f"/api/v1/logistics/shipments/{ship_id}")
        assert det_res.status_code == 200, det_res.text
        det = det_res.json()
        assert set(det.keys()) == {
            "id",
            "version",
            "status",
            "carrierId",
            "originWarehouseId",
            "destinationWarehouseId",
            "eta",
            "lines",
            "charges",
            "updatedAt",
        }
        assert det["status"] == "arrived"
        assert det["version"] == 3
        assert det["lines"] == [
            {"internalSku": seeded["sku_a"], "qty": 5, "batchId": str(seeded["batch_a"])},
            {"internalSku": seeded["sku_b"], "qty": 4},
        ]

    with Session(engine) as fresh:
        row = fresh.get(Shipment, ship_id)
        assert row is not None and row.status == "arrived" and row.version == 3
        events = list(
            fresh.scalars(
                select(TrackingEvent)
                .where(TrackingEvent.shipment_id == ship_id)
                .order_by(TrackingEvent.occurred_at.asc())
            )
        )
        assert [(e.status, e.location) for e in events] == [("departed", "CN"), ("arrived", "US")]
        domain_events = {
            e.event_type
            for e in fresh.scalars(
                select(EntityEvent).where(EntityEvent.entity_id == str(ship_id))
            )
        }
        assert {"shipment.departed", "shipment.arrived", "logistics.shipment.arrived"}.issubset(
            domain_events
        )
        mvs = list(fresh.scalars(select(StockMovement).where(StockMovement.source_id == ship_id)))
        assert len(mvs) == 8
    engine.dispose()


def test_shipment_charges_fx_and_rate_card_freight_check(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_logistics_env(engine)

    initiator = _make_user(
        engine,
        f"chg-init-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
    )
    approver = _make_user(
        engine,
        f"chg-appr-{uuid4().hex[:8]}",
        roles=("finance",),
        permissions=("approval:approve", "approval:read"),
    )
    agent = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="logi-agent",
        on_behalf_of=initiator.user_id,
        delegation_id="dlg-chg-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: initiator
        ship_res = client.post(
            "/api/v1/logistics/shipments",
            json={
                "carrierId": str(seeded["carrier"]),
                "originWarehouseId": str(seeded["wh_origin"]),
                "destinationWarehouseId": str(seeded["wh_dest"]),
                "lines": [
                    {
                        "internalSku": seeded["sku_a"],
                        "qty": 10,
                        "batchId": str(seeded["batch_a"]),
                    }
                ],
            },
        )
        assert ship_res.status_code == 201
        ship_id = UUID(ship_res.json()["id"])

        # 1. CNY 传 rate -> 422 AMOUNT_NOT_ACCEPTED; 外币缺 rate -> 422 FX_RATE_REQUIRED
        cny_with_rate = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/charges",
            json={
                "expectedVersion": 1,
                "charges": [
                    {
                        "chargeType": "freight",
                        "amount": {"amountMinor": 10000, "currency": "CNY"},
                        "rate": "1",
                    }
                ],
            },
        )
        assert cny_with_rate.status_code == 422
        assert cny_with_rate.json()["code"] == "VALIDATION_FAILED"
        assert cny_with_rate.json()["details"]["rule"] == "AMOUNT_NOT_ACCEPTED"

        usd_no_rate = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/charges",
            json={
                "expectedVersion": 1,
                "charges": [
                    {
                        "chargeType": "freight",
                        "amount": {"amountMinor": 10000, "currency": "USD"},
                    }
                ],
            },
        )
        assert usd_no_rate.status_code == 422
        assert usd_no_rate.json()["code"] == "VALIDATION_FAILED"
        assert usd_no_rate.json()["details"]["rule"] == "FX_RATE_REQUIRED"

        for bad_rate in ("0", "-7.1", "7.1e0", 7.1):
            bad_r = client.post(
                f"/api/v1/logistics/shipments/{ship_id}/charges",
                json={
                    "expectedVersion": 1,
                    "charges": [
                        {
                            "chargeType": "freight",
                            "amount": {"amountMinor": 10000, "currency": "USD"},
                            "rate": bad_rate,
                        }
                    ],
                },
            )
            assert bad_r.status_code == 422

        # 2. 无匹配 RateCard 时: Human 自动生效记录费用, 不生成 FreightCheck
        # 10050 * 7.1235 = 71591.175 -> half_up = 71591
        no_rc_chg = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/charges",
            json={
                "expectedVersion": 1,
                "charges": [
                    {
                        "chargeType": "freight",
                        "amount": {"amountMinor": 10050, "currency": "USD"},
                        "rate": "7.1235",
                    }
                ],
            },
        )
        assert no_rc_chg.status_code == 200, no_rc_chg.text
        assert no_rc_chg.json()["applied"] is True
        assert no_rc_chg.json()["version"] == 2

        with Session(engine) as fresh:
            fc_none = fresh.scalar(
                select(FreightCheck).where(FreightCheck.shipment_id == ship_id)
            )
            assert fc_none is None
            chgs = list(
                fresh.scalars(
                    select(ShipmentCharge).where(ShipmentCharge.shipment_id == ship_id)
                )
            )
            assert len(chgs) == 1
            assert to_amount_minor(chgs[0].amount_minor) == 10050
            assert to_amount_minor(chgs[0].base_amount_minor) == 71591
            assert chgs[0].fx_rate == Decimal("7.1235")

        # 3. 创建匹配 (carrier, zone="US", charge_basis="qty", currency="CNY") 的 RateCard
        rc_res = client.post(
            "/api/v1/logistics/rate-cards",
            json={
                "carrierId": str(seeded["carrier"]),
                "chargeBasis": "qty",
                "currency": "CNY",
                "zone": "US",
                "bands": [
                    {"minInclusive": 0, "maxExclusive": 10, "unitPrice": "15.00"},
                    {"minInclusive": 10, "unitPrice": "12.50"},
                ],
            },
        )
        assert rc_res.status_code == 201, rc_res.text

        # 配置审批规则后, Agent 发起追加港杂费 -> 审批前数据库无新费用、无 FreightCheck
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    approval_type="shipment",
                    version=1,
                    steps_json=[{"kind": "role", "role": "finance"}],
                    enabled=True,
                    updated_by=initiator.user_id,
                    updated_at=datetime.now(UTC),
                )
            )
        app.dependency_overrides[get_principal] = lambda: agent
        ag_chg = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/charges",
            headers={"Idempotency-Key": "ag-chg-1", "X-Request-ID": "req-ag-chg-1"},
            json={
                "expectedVersion": 2,
                "charges": [
                    {
                        "chargeType": "port",
                        "amount": {"amountMinor": 50000, "currency": "CNY"},
                    }
                ],
            },
        )
        assert ag_chg.status_code == 200, ag_chg.text
        assert ag_chg.json()["applied"] is False
        chg_approval_id = ag_chg.json()["approvalId"]

        with Session(engine) as fresh:
            assert (
                len(
                    list(
                        fresh.scalars(
                            select(ShipmentCharge).where(ShipmentCharge.shipment_id == ship_id)
                        )
                    )
                )
                == 1
            )
            assert (
                fresh.scalar(select(FreightCheck).where(FreightCheck.shipment_id == ship_id))
                is None
            )

        # 审批人批准 -> 落库第 2 条费用并生成 FreightCheck
        # total_qty = 10 -> unitPrice 12.50 -> expected = 10 * 12.50 * 10000 = 1_250_000 CNY
        # billed = 71591 + 50000 = 121591 CNY
        app.dependency_overrides[get_principal] = lambda: approver
        dec_chg = client.post(
            f"/api/v1/approvals/{chg_approval_id}/decide",
            json={"decision": "approve", "comment": "费用无误"},
        )
        assert dec_chg.status_code == 200, dec_chg.text

        with Session(engine) as fresh:
            fc = fresh.scalar(select(FreightCheck).where(FreightCheck.shipment_id == ship_id))
            assert fc is not None
            assert fc.status == "open"
            assert fc.expected_currency == "CNY"
            assert to_amount_minor(fc.expected_amount) == 1_250_000
            assert fc.billed_currency == "CNY"
            assert to_amount_minor(fc.billed_amount) == 121_591
            ev = fresh.scalar(
                select(EntityEvent).where(
                    EntityEvent.entity_id == str(ship_id),
                    EntityEvent.event_type == "logistics.charge.recorded",
                )
            )
            assert ev is not None

        # 验证 ShipmentDetail.charges 严格只含 chargeType 与 amount
        app.dependency_overrides[get_principal] = lambda: initiator
        det = client.get(f"/api/v1/logistics/shipments/{ship_id}").json()
        assert det["charges"] == [
            {"chargeType": "freight", "amount": {"amountMinor": 10050, "currency": "USD"}},
            {"chargeType": "port", "amount": {"amountMinor": 50000, "currency": "CNY"}},
        ]

        # 4. closed 状态的运单拒绝录费 (409)
        with Session(engine) as fresh, fresh.begin():
            row = fresh.get(Shipment, ship_id)
            assert row is not None
            row.status = "closed"
        closed_chg = client.post(
            f"/api/v1/logistics/shipments/{ship_id}/charges",
            json={
                "expectedVersion": 3,
                "charges": [
                    {"chargeType": "duty", "amount": {"amountMinor": 1000, "currency": "CNY"}}
                ],
            },
        )
        assert closed_chg.status_code == 409
        assert closed_chg.json()["code"] == "ILLEGAL_TRANSITION"

    engine.dispose()


def test_shipment_idempotency_replay_and_scope_revocation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_logistics_env(engine)

    user1 = _make_user(
        engine,
        f"idem-u1-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    user2 = _make_user(
        engine,
        f"idem-u2-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:create", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )

    create_body = {
        "carrierId": str(seeded["carrier"]),
        "originWarehouseId": str(seeded["wh_origin"]),
        "destinationWarehouseId": str(seeded["wh_dest"]),
        "lines": [{"internalSku": seeded["sku_a"], "qty": 2, "batchId": str(seeded["batch_a"])}],
    }

    with TestClient(app) as client:
        # 1. create 同人同键同体回放, 同键不同体 409, 他人同键独立执行
        app.dependency_overrides[get_principal] = lambda: user1
        c1 = client.post(
            "/api/v1/logistics/shipments",
            headers={"Idempotency-Key": "ship-idem-create"},
            json=create_body,
        )
        assert c1.status_code == 201, c1.text
        c1_replay = client.post(
            "/api/v1/logistics/shipments",
            headers={"Idempotency-Key": "ship-idem-create"},
            json=create_body,
        )
        assert c1_replay.status_code == 201
        assert c1_replay.json()["id"] == c1.json()["id"]

        c1_mismatch = client.post(
            "/api/v1/logistics/shipments",
            headers={"Idempotency-Key": "ship-idem-create"},
            json={**create_body, "eta": "2026-12-20"},
        )
        assert c1_mismatch.status_code == 409
        assert c1_mismatch.json()["code"] == "IDEMPOTENCY_CONFLICT"

        app.dependency_overrides[get_principal] = lambda: user2
        c2 = client.post(
            "/api/v1/logistics/shipments",
            headers={"Idempotency-Key": "ship-idem-create"},
            json=create_body,
        )
        assert c2.status_code == 201
        assert c2.json()["id"] != c1.json()["id"]

        # 2. charges / depart / arrive 同键同体回放与不同体 409
        app.dependency_overrides[get_principal] = lambda: user1
        s1_id = c1.json()["id"]
        chg_body = {
            "expectedVersion": 1,
            "charges": [
                {"chargeType": "freight", "amount": {"amountMinor": 20000, "currency": "CNY"}}
            ],
        }
        r_chg = client.post(
            f"/api/v1/logistics/shipments/{s1_id}/charges",
            headers={"Idempotency-Key": "ship-idem-chg"},
            json=chg_body,
        )
        assert r_chg.status_code == 200
        assert r_chg.json()["version"] == 2
        r_chg_replay = client.post(
            f"/api/v1/logistics/shipments/{s1_id}/charges",
            headers={"Idempotency-Key": "ship-idem-chg"},
            json=chg_body,
        )
        assert r_chg_replay.status_code == 200
        assert r_chg_replay.json() == r_chg.json()

        r_chg_mismatch = client.post(
            f"/api/v1/logistics/shipments/{s1_id}/charges",
            headers={"Idempotency-Key": "ship-idem-chg"},
            json={
                "expectedVersion": 1,
                "charges": [
                    {"chargeType": "duty", "amount": {"amountMinor": 1000, "currency": "CNY"}}
                ],
            },
        )
        assert r_chg_mismatch.status_code == 409
        assert r_chg_mismatch.json()["code"] == "IDEMPOTENCY_CONFLICT"

        dep_body = {"expectedVersion": 2, "occurredAt": "2026-11-25T10:00:00Z"}
        r_dep = client.post(
            f"/api/v1/logistics/shipments/{s1_id}/depart",
            headers={"Idempotency-Key": "ship-idem-dep"},
            json=dep_body,
        )
        assert r_dep.status_code == 200
        assert (
            client.post(
                f"/api/v1/logistics/shipments/{s1_id}/depart",
                headers={"Idempotency-Key": "ship-idem-dep"},
                json=dep_body,
            ).json()
            == r_dep.json()
        )

        # 3. 撤回单侧 UserWarehouseGrant 后同键回放 -> 必须返回 403 DATA_SCOPE_DENIED
        with Session(engine) as session, session.begin():
            dest_grant = session.scalar(
                select(UserWarehouseGrant).where(
                    UserWarehouseGrant.user_id == user1.user_id,
                    UserWarehouseGrant.warehouse_id == seeded["wh_dest"],
                )
            )
            assert dest_grant is not None
            session.delete(dest_grant)

        revoked_scope_replay = client.post(
            f"/api/v1/logistics/shipments/{s1_id}/depart",
            headers={"Idempotency-Key": "ship-idem-dep"},
            json=dep_body,
        )
        assert revoked_scope_replay.status_code == 403
        assert revoked_scope_replay.json()["code"] == "DATA_SCOPE_DENIED"

        # 4. 撤回功能权限点 (显式 deny override) 后同键回放 -> 必须返回 404
        with Session(engine) as session, session.begin():
            now = datetime.now(UTC)
            for perm in ("shipment:create", "shipment:write"):
                session.add(
                    IamPermissionOverride(
                        user_id=user1.user_id,
                        permission=perm,
                        effect="deny",
                        reason="revoke permission for idempotency test",
                        data_scopes=[],
                        created_at=now,
                    )
                )

        assert (
            client.post(
                "/api/v1/logistics/shipments",
                headers={"Idempotency-Key": "ship-idem-create"},
                json=create_body,
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/logistics/shipments/{s1_id}/depart",
                headers={"Idempotency-Key": "ship-idem-dep"},
                json=dep_body,
            ).status_code
            == 404
        )

    engine.dispose()
