"""P2-01-tracking 物流追踪 2 接口、双仓范围、异常联动、导入投射三路径与幂等测试."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.logi_tracking import (
    get_logistics_tracking,
    post_logistics_tracking_by_id_classify,
)
from crosserp.auth.roles import Role
from crosserp.catalog import ingest_project
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AuditLog,
    Batch,
    Carrier,
    EntityEvent,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    ImportBatch,
    IngestProjection,
    MappingRule,
    OrderException,
    RawRow,
    SalesOrder,
    Shipment,
    Sku,
    Store,
    TrackingEvent,
    UserRole,
    UserWarehouseGrant,
    Warehouse,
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
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Tracking-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="tracking api test",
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


def _login(client: TestClient, username: str, password: str = "Tracking-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _switch_principal(client: TestClient, monkeypatch: Any, principal: Principal) -> None:
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _seed_tracking_env(engine: Any) -> dict[str, Any]:
    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    wh_origin = Warehouse(
        id=uuid4(),
        name="深圳追踪发出仓",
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
        name="美西追踪目的仓",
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
        name="欧洲追踪仓",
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
        name="顺丰国际",
        status="active",
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    store = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name="TrackingStore",
        currency="USD",
    )
    sku = Sku(
        id=uuid4(),
        store_id=store.id,
        platform_sku="AMZ-TRK-01",
        internal_sku="SKU-TRK-01",
        title="追踪测试商品",
        active=True,
        aliases_json=[],
        source_refs_json=[],
        created_at=now,
        updated_at=now,
    )
    batch_a = Batch(
        id=uuid4(),
        batch_no="B-TRK-001",
        internal_sku="SKU-TRK-01",
        expires_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_in = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_origin.id,
        destination_warehouse_id=wh_dest.id,
        status="in_transit",
        eta=None,
        last_tracking_at=now,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_oob_dest = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_origin.id,
        destination_warehouse_id=wh_other.id,
        status="in_transit",
        eta=None,
        last_tracking_at=now,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ship_oob_origin = Shipment(
        id=uuid4(),
        carrier_id=carrier.id,
        origin_warehouse_id=wh_other.id,
        destination_warehouse_id=wh_dest.id,
        status="in_transit",
        eta=None,
        last_tracking_at=now,
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ev_in_1 = TrackingEvent(
        id=uuid4(),
        shipment_id=ship_in.id,
        occurred_at=datetime(2026, 11, 20, 10, 0, tzinfo=UTC),
        status="departed",
        location="CN-Shenzhen",
        tags_json=[],
        provenance_json={"actionId": "Shipment.depart"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ev_in_2 = TrackingEvent(
        id=uuid4(),
        shipment_id=ship_in.id,
        occurred_at=datetime(2026, 11, 21, 12, 0, tzinfo=UTC),
        status="customs_checking",
        location="US-LAX",
        tags_json=["normal"],
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ev_oob_dest = TrackingEvent(
        id=uuid4(),
        shipment_id=ship_oob_dest.id,
        occurred_at=datetime(2026, 11, 21, 13, 0, tzinfo=UTC),
        status="arrived",
        location="DE-FRA",
        tags_json=[],
        provenance_json={"actionId": "seed"},
        version=1,
        created_at=now,
        updated_at=now,
    )
    ev_oob_origin = TrackingEvent(
        id=uuid4(),
        shipment_id=ship_oob_origin.id,
        occurred_at=datetime(2026, 11, 21, 14, 0, tzinfo=UTC),
        status="departed",
        location="DE-HAM",
        tags_json=[],
        provenance_json={"actionId": "seed"},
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
        session.add_all([wh_origin, wh_dest, wh_other, carrier, store])
        session.flush()
        session.add(sku)
        session.flush()
        session.add(batch_a)
        session.flush()
        session.add_all([ship_in, ship_oob_dest, ship_oob_origin])
        session.flush()
        session.add_all([ev_in_1, ev_in_2, ev_oob_dest, ev_oob_origin])
        session.flush()
        post_stock_movement(
            session,
            warehouse_id=wh_origin.id,
            internal_sku="SKU-TRK-01",
            batch_id=batch_a.id,
            qty_delta=20,
            value_delta_minor=2_000_000,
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
        "store": store.id,
        "sku": "SKU-TRK-01",
        "batch_a": batch_a.id,
        "ship_in": ship_in.id,
        "ship_oob_dest": ship_oob_dest.id,
        "ship_oob_origin": ship_oob_origin.id,
        "ev_in_1": ev_in_1.id,
        "ev_in_2": ev_in_2.id,
        "ev_oob_dest": ev_oob_dest.id,
        "ev_oob_origin": ev_oob_origin.id,
    }


def test_tracking_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/logistics/tracking",
            "get",
            get_logistics_tracking,
            "TrackingEvent",
            "TrackingEvent.list",
            "shipment:read",
            "none",
            "none",
        ),
        (
            "/api/v1/logistics/tracking/{id}/classify",
            "post",
            post_logistics_tracking_by_id_classify,
            "TrackingEvent",
            "TrackingEvent.classify",
            "shipment:write",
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


def test_tracking_auth_csrf_permissions_and_tag_validation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_tracking_env(engine)
    admin_user = _make_user(engine, f"trk-adm-{uuid4().hex[:8]}", roles=(Role.ADMIN.value,))
    no_perm_name = f"trk-noperm-{uuid4().hex[:8]}"
    _make_user(engine, no_perm_name, roles=("customer_service",))
    missing_id = str(uuid4())

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/logistics/tracking").status_code == 401
        assert (
            client.post(
                f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
                json={"tags": ["normal"]},
            ).status_code
            == 401
        )

        # 2. 缺/错 CSRF 403 CSRF_INVALID
        csrf = _login(client, no_perm_name)
        bad_csrf = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"X-CSRF-Token": "wrong-token"},
            json={"tags": ["normal"]},
        )
        assert bad_csrf.status_code == 403
        assert bad_csrf.json()["code"] == "CSRF_INVALID"

        # 3. 无功能权限 -> 404
        assert client.get("/api/v1/logistics/tracking").status_code == 404
        no_perm_classify = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"X-CSRF-Token": csrf},
            json={"tags": ["normal"]},
        )
        assert no_perm_classify.status_code == 404

        # 4. 有权限但不存在 / 非法 UUID -> 404
        app.dependency_overrides[get_principal] = lambda: admin_user
        client.cookies.clear()
        assert (
            client.post(
                f"/api/v1/logistics/tracking/{missing_id}/classify",
                json={"tags": ["normal"]},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/logistics/tracking/not-a-uuid/classify",
                json={"tags": ["normal"]},
            ).status_code
            == 404
        )

        # 5. extra="forbid" 未知字段 -> 422
        extra_resp = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            json={"tags": ["normal"], "unexpectedField": "bad"},
        )
        assert extra_resp.status_code == 422

        # 6. 空请求体 / 无 body / 空 tags / 空白 / 非白名单标签 -> 422
        assert (
            client.post(f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify").status_code
            == 422
        )
        assert (
            client.post(
                f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify", json={}
            ).status_code
            == 422
        )
        empty_tags = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            json={"tags": []},
        )
        assert empty_tags.status_code == 422
        assert empty_tags.json()["code"] == "VALIDATION_FAILED"

        blank_tag = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            json={"tags": ["  "]},
        )
        assert blank_tag.status_code == 422
        assert blank_tag.json()["code"] == "VALIDATION_FAILED"

        unknown_tag = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            json={"tags": ["unknown_tag"]},
        )
        assert unknown_tag.status_code == 422
        assert unknown_tag.json()["code"] == "VALIDATION_FAILED"

        unknown_comment = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            json={"comment": "delay, bad_tag"},
        )
        assert unknown_comment.status_code == 422
        assert unknown_comment.json()["code"] == "VALIDATION_FAILED"

        # 7. 无效 sort -> 422
        bad_sort = client.get("/api/v1/logistics/tracking?sort=unknownField")
        assert bad_sort.status_code == 422

    engine.dispose()


def test_tracking_dual_warehouse_scope_and_list_query(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_tracking_env(engine)

    dual_user = _make_user(
        engine,
        f"trk-dual-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    origin_only_user = _make_user(
        engine,
        f"trk-orig-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"]],
    )
    dest_only_user = _make_user(
        engine,
        f"trk-dest-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_dest"]],
    )
    empty_scope_user = _make_user(
        engine,
        f"trk-empty-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[],
    )

    with TestClient(app) as client:
        # 1. 双仓授权用户: 只见两端都在范围内的 2 条, 缺目的仓/缺发出仓均不可见
        app.dependency_overrides[get_principal] = lambda: dual_user
        list_resp = client.get("/api/v1/logistics/tracking?sort=-occurredAt")
        assert list_resp.status_code == 200, list_resp.text
        body = list_resp.json()
        assert body["total"] == 2
        assert [item["id"] for item in body["items"]] == [
            str(seeded["ev_in_2"]),
            str(seeded["ev_in_1"]),
        ]
        first = body["items"][0]
        assert set(first.keys()) == {
            "id",
            "shipmentId",
            "at",
            "occurredAt",
            "status",
            "location",
            "tags",
            "version",
            "createdAt",
            "updatedAt",
        }
        assert first["at"] == first["occurredAt"]
        assert first["occurredAt"].endswith("+00:00")

        # 分页与 q / sort 筛选
        q_resp = client.get("/api/v1/logistics/tracking?q=LAX&page=1&pageSize=1&sort=status")
        assert q_resp.status_code == 200
        assert q_resp.json()["total"] == 1
        assert q_resp.json()["items"][0]["id"] == str(seeded["ev_in_2"])

        # 缺目的仓与缺发出仓的追踪事件写入均报 403 DATA_SCOPE_DENIED
        for oob_ev in (seeded["ev_oob_dest"], seeded["ev_oob_origin"]):
            oob_write = client.post(
                f"/api/v1/logistics/tracking/{oob_ev}/classify",
                json={"tags": ["delay"]},
            )
            assert oob_write.status_code == 403
            assert oob_write.json()["code"] == "DATA_SCOPE_DENIED"

        # 2. 单侧仓用户: 列表为空, 写 ev_in_1 报 403 DATA_SCOPE_DENIED
        for single_user in (origin_only_user, dest_only_user):
            app.dependency_overrides[get_principal] = lambda u=single_user: u
            r_list = client.get("/api/v1/logistics/tracking")
            assert r_list.status_code == 200
            assert r_list.json() == {"items": [], "page": 1, "pageSize": 20, "total": 0}
            r_write = client.post(
                f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
                json={"tags": ["normal"]},
            )
            assert r_write.status_code == 403
            assert r_write.json()["code"] == "DATA_SCOPE_DENIED"

        # 3. 空仓范围用户: 列表为空, 写 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: empty_scope_user
        empty_list = client.get("/api/v1/logistics/tracking")
        assert empty_list.status_code == 200
        assert empty_list.json() == {"items": [], "page": 1, "pageSize": 20, "total": 0}
        empty_write = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            json={"tags": ["normal"]},
        )
        assert empty_write.status_code == 403
        assert empty_write.json()["code"] == "DATA_SCOPE_DENIED"

        # 4. 未实现维度: 列表和写均拦截为 403 SCOPE_DIMENSION_UNIMPLEMENTED
        with Session(engine, expire_on_commit=False) as session, session.begin():
            session.add(
                IamDataScopeRule(
                    name="trk-unimpl-dept",
                    entity="TrackingEvent",
                    scope_type="department",
                    values=["dept-1"],
                    updated_by=dual_user.user_id,
                    updated_at=datetime.now(UTC),
                )
            )
        app.dependency_overrides[get_principal] = lambda: dual_user
        unimpl_list = client.get("/api/v1/logistics/tracking")
        assert unimpl_list.status_code == 403
        assert unimpl_list.json()["code"] == "DATA_SCOPE_DENIED"
        assert unimpl_list.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        unimpl_write = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            json={"tags": ["normal"]},
        )
        assert unimpl_write.status_code == 403
        assert unimpl_write.json()["code"] == "DATA_SCOPE_DENIED"
        assert unimpl_write.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    engine.dispose()


def test_tracking_classify_ai_baseline_version_and_order_exception_linkage(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_tracking_env(engine)
    now = datetime(2026, 11, 22, 8, 0, tzinfo=UTC)

    human_user = _make_user(
        engine,
        f"trk-cls-adm-{uuid4().hex[:8]}",
        roles=(Role.ADMIN.value,),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    agent_user = Principal(
        user_id=human_user.user_id,
        roles=human_user.roles,
        actor_type=ActorType.AGENT,
        agent_id="tracking-classify-agent",
        on_behalf_of=human_user.user_id,
        channel="mcp",
        run_id="run-trk-001",
    )

    # 创建两笔关联 ship_in 的订单及一笔未关联订单
    order_1_id = uuid4()
    order_2_id = uuid4()
    order_other_id = uuid4()
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all(
            [
                SalesOrder(
                    id=order_1_id,
                    store_id=seeded["store"],
                    order_no="ORD-TRK-001",
                    ordered_at=now,
                    status="shipped",
                    fulfillment="Merchant",
                    warehouse_id=seeded["wh_origin"],
                    shipment_id=seeded["ship_in"],
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                SalesOrder(
                    id=order_2_id,
                    store_id=seeded["store"],
                    order_no="ORD-TRK-002",
                    ordered_at=now,
                    status="shipped",
                    fulfillment="FBA",
                    warehouse_id=seeded["wh_dest"],
                    shipment_id=seeded["ship_in"],
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                SalesOrder(
                    id=order_other_id,
                    store_id=seeded["store"],
                    order_no="ORD-TRK-OTHER",
                    ordered_at=now,
                    status="pending",
                    fulfillment="Merchant",
                    warehouse_id=seeded["wh_origin"],
                    shipment_id=None,
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    with TestClient(app) as client:
        # 1. 通过 Shipment.create -> depart 生成真实 TrackingEvent (无初始 EntityVersion 行)
        app.dependency_overrides[get_principal] = lambda: human_user
        create_ship = client.post(
            "/api/v1/logistics/shipments",
            headers={"Idempotency-Key": "trk-ship-create"},
            json={
                "carrierId": str(seeded["carrier"]),
                "originWarehouseId": str(seeded["wh_origin"]),
                "destinationWarehouseId": str(seeded["wh_dest"]),
                "lines": [
                    {"internalSku": seeded["sku"], "qty": 3, "batchId": str(seeded["batch_a"])}
                ],
            },
        )
        assert create_ship.status_code == 201, create_ship.text
        departed_ship_id = UUID(create_ship.json()["id"])

        dep_resp = client.post(
            f"/api/v1/logistics/shipments/{departed_ship_id}/depart",
            headers={"Idempotency-Key": "trk-ship-depart"},
            json={"expectedVersion": 1, "occurredAt": "2026-11-23T08:00:00Z"},
        )
        assert dep_resp.status_code == 200, dep_resp.text

        with Session(engine) as fresh:
            depart_ev = fresh.scalar(
                select(TrackingEvent).where(
                    TrackingEvent.shipment_id == departed_ship_id,
                    TrackingEvent.status == "departed",
                )
            )
            assert depart_ev is not None
            depart_ev_id = depart_ev.id
            # depart 直接 ORM 插入 TrackingEvent, 尚无 EntityVersion
            assert (
                fresh.scalar(
                    select(EntityVersion.id).where(
                        EntityVersion.entity_type == "TrackingEvent",
                        EntityVersion.entity_id == str(depart_ev_id),
                    )
                )
                is None
            )

        # 2. 对无关联订单的 depart TrackingEvent 传入 expectedVersion=1
        #    由 AI Agent 直接执行 (low 风险)
        app.dependency_overrides[get_principal] = lambda: agent_user
        dep_cls = client.post(
            f"/api/v1/logistics/tracking/{depart_ev_id}/classify",
            headers={"X-Request-ID": "req-agent-depart-cls"},
            json={"expectedVersion": 1, "comment": "delay, customs_hold, delay"},
        )
        assert dep_cls.status_code == 200, dep_cls.text
        dep_body = dep_cls.json()
        assert dep_body["tags"] == ["delay", "customs_hold"]
        assert dep_body["version"] == 2
        assert dep_body["createdExceptionIds"] == []
        assert dep_body["approvalId"] is None
        assert dep_body["undoId"]

        # 3. 对有关联订单的 ev_in_1 由 AI Agent 归类为 delay + lost -> 生成 2*2=4 条 OrderException
        cls_1 = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"X-Request-ID": "req-agent-cls-1", "Idempotency-Key": "cls-1"},
            json={"expectedVersion": 1, "tags": ["delay", "lost", "delay"]},
        )
        assert cls_1.status_code == 200, cls_1.text
        body_1 = cls_1.json()
        assert body_1["tags"] == ["delay", "lost"]
        assert body_1["version"] == 2
        assert len(body_1["createdExceptionIds"]) == 4

        # 4. 版本冲突 409 CONFLICT_VERSION
        conflict = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            json={"expectedVersion": 1, "tags": ["returned"]},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "CONFLICT_VERSION"

        # 5. 重复归类含已存在未解决 kind (delay) + 新 kind (returned):
        #    delay 不重复生成, returned 只生成 2 条
        cls_2 = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"X-Request-ID": "req-agent-cls-2"},
            json={"expectedVersion": 2, "comment": "delay returned"},
        )
        assert cls_2.status_code == 200, cls_2.text
        body_2 = cls_2.json()
        assert body_2["tags"] == ["delay", "returned"]
        assert body_2["version"] == 3
        assert len(body_2["createdExceptionIds"]) == 2

        # 6. 归类为非异常标签 normal/customs_hold/damaged -> 不生成异常
        cls_3 = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_2']}/classify",
            headers={"X-Request-ID": "req-agent-cls-3"},
            json={"expectedVersion": 1, "tags": ["normal", "damaged"]},
        )
        assert cls_3.status_code == 200, cls_3.text
        assert cls_3.json()["createdExceptionIds"] == []

        # 7. 全新 Session 校验 OrderException、AuditLog 与 EntityEvent
        with Session(engine) as fresh:
            excs_1 = list(
                fresh.scalars(select(OrderException).where(OrderException.order_id == order_1_id))
            )
            excs_2 = list(
                fresh.scalars(select(OrderException).where(OrderException.order_id == order_2_id))
            )
            assert {e.kind for e in excs_1} == {"delay", "lost", "returned"}
            assert {e.kind for e in excs_2} == {"delay", "lost", "returned"}
            assert len(excs_1) == 3
            assert len(excs_2) == 3
            assert (
                fresh.scalar(
                    select(OrderException.id).where(OrderException.order_id == order_other_id)
                )
                is None
            )

            audit = fresh.scalar(
                select(AuditLog).where(
                    AuditLog.target_type == "TrackingEvent",
                    AuditLog.action == "TrackingEvent.classify",
                    AuditLog.request_id == "req-agent-cls-1",
                )
            )
            assert audit is not None
            assert audit.actor_type == "agent"
            assert audit.on_behalf_of == str(human_user.user_id)
            assert audit.request_id == "req-agent-cls-1"

            ev = fresh.scalar(
                select(EntityEvent).where(
                    EntityEvent.entity_type == "TrackingEvent",
                    EntityEvent.entity_id == str(seeded["ev_in_1"]),
                    EntityEvent.event_type == "tracking_event.classify.done",
                )
            )
            assert ev is not None

    engine.dispose()


def test_tracking_ingest_projection_three_paths_scope_and_undo(
    api_database: str, monkeypatch: Any
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_tracking_env(engine)
    now = datetime(2026, 11, 24, 9, 0, tzinfo=UTC)

    assert ("TrackingEvent", "IngestBatch.project") in ingest_project._ACTION_DEFINITIONS
    assert ("TrackingEvent", "TrackingEvent.ingest") in ingest_project._ACTION_DEFINITIONS

    human_admin = _make_user(
        engine,
        f"trk-proj-adm-{uuid4().hex[:8]}",
        roles=(Role.ADMIN.value,),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    scoped_user = _make_user(
        engine,
        f"trk-proj-wh-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(
            "integration:import",
            "shipment:read",
            "shipment:write",
            "agent_suggestion:create",
        ),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    assert scoped_user.user_id is not None
    agent_user = replace(
        scoped_user,
        actor_type=ActorType.AGENT,
        agent_id="trk-ingest-agent",
        on_behalf_of=scoped_user.user_id,
        channel="mcp",
        run_id="run-trk-proj",
    )

    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(
            MappingRule(
                id=uuid4(),
                rule_key="tracking-ingest",
                rule_version="tracking-v1",
                kind="tracking",
                body_json={
                    "projection": {"entity": "TrackingEvent", "action": "TrackingEvent.ingest"}
                },
                status="active",
                verified=True,
                created_at=now,
            )
        )

    def _create_batch(payload_json: dict[str, Any], creator_id: UUID) -> UUID:
        batch_id = uuid4()
        with Session(engine, expire_on_commit=False) as session, session.begin():
            session.add(
                ImportBatch(
                    id=batch_id,
                    connector_id="generic.mapped",
                    connector_version="1",
                    mapping_rule_version="tracking-v1",
                    file_name="tracking.json",
                    file_sha256=uuid4().hex + uuid4().hex,
                    imported_at=now,
                    row_count=1,
                    landed_count=1,
                    valid_count=1,
                    status="cleansed",
                    error_count=0,
                    created_by=creator_id,
                    received_at=now,
                )
            )
            session.add(
                RawRow(
                    batch_id=batch_id,
                    row_no=1,
                    payload_json=payload_json,
                    received_at=now,
                )
            )
        return batch_id

    with TestClient(app) as client:
        # 1. 缺必填字段 / 无时区时间 / 非白名单 tags -> 422 且批次保持 cleansed
        _switch_principal(client, monkeypatch, agent_user)
        assert scoped_user.user_id is not None

        bad_missing_at = _create_batch(
            {
                "id": str(uuid4()),
                "shipmentId": str(seeded["ship_in"]),
                "status": "in_transit",
            },
            scoped_user.user_id,
        )
        assert (
            client.post(
                f"/api/v1/ingest/batches/{bad_missing_at}/project",
                headers={"Idempotency-Key": "trk-bad-at"},
            ).status_code
            == 422
        )

        bad_naive_at = _create_batch(
            {
                "id": str(uuid4()),
                "shipmentId": str(seeded["ship_in"]),
                "at": "2026-11-24T10:00:00",
                "status": "in_transit",
            },
            scoped_user.user_id,
        )
        assert (
            client.post(
                f"/api/v1/ingest/batches/{bad_naive_at}/project",
                headers={"Idempotency-Key": "trk-naive-at"},
            ).status_code
            == 422
        )

        bad_tag_batch = _create_batch(
            {
                "id": str(uuid4()),
                "shipmentId": str(seeded["ship_in"]),
                "at": "2026-11-24T10:00:00Z",
                "status": "in_transit",
                "tags": ["illegal_tag"],
            },
            scoped_user.user_id,
        )
        assert (
            client.post(
                f"/api/v1/ingest/batches/{bad_tag_batch}/project",
                headers={"Idempotency-Key": "trk-bad-tag"},
            ).status_code
            == 422
        )

        # 2. 未知运单 -> 404
        unknown_ship_batch = _create_batch(
            {
                "id": str(uuid4()),
                "shipmentId": str(uuid4()),
                "at": "2026-11-24T10:00:00Z",
                "status": "in_transit",
            },
            scoped_user.user_id,
        )
        assert (
            client.post(
                f"/api/v1/ingest/batches/{unknown_ship_batch}/project",
                headers={"Idempotency-Key": "trk-404-ship"},
            ).status_code
            == 404
        )

        # 3. 超双仓范围 -> 403 DATA_SCOPE_DENIED
        oob_batch = _create_batch(
            {
                "id": str(uuid4()),
                "shipmentId": str(seeded["ship_oob_dest"]),
                "at": "2026-11-24T10:00:00Z",
                "status": "in_transit",
            },
            scoped_user.user_id,
        )
        oob_resp = client.post(
            f"/api/v1/ingest/batches/{oob_batch}/project",
            headers={"Idempotency-Key": "trk-oob-ship"},
        )
        assert oob_resp.status_code == 403
        assert oob_resp.json()["code"] == "DATA_SCOPE_DENIED"

        # 4. 成功投射落库 TrackingEvent 并更新 Shipment.last_tracking_at
        proj_ev_id = uuid4()
        new_at = "2026-11-25T15:30:00+00:00"
        ok_batch = _create_batch(
            {
                "id": str(proj_ev_id),
                "shipmentId": str(seeded["ship_in"]),
                "at": new_at,
                "status": "arrived_port",
                "location": "US-LGB",
                "tags": ["customs_hold"],
            },
            scoped_user.user_id,
        )
        proj_resp = client.post(
            f"/api/v1/ingest/batches/{ok_batch}/project",
            headers={"Idempotency-Key": "trk-proj-ok", "X-Request-ID": "req-trk-proj-ok"},
        )
        assert proj_resp.status_code == 200, proj_resp.text
        proj_body = proj_resp.json()
        assert proj_body["projected"] == 1
        undo_id = proj_body["items"][0]["result"]["undoId"]

        with Session(engine) as fresh:
            ev_row = fresh.get(TrackingEvent, proj_ev_id)
            assert ev_row is not None
            assert ev_row.status == "arrived_port"
            assert ev_row.location == "US-LGB"
            assert ev_row.tags_json == ["customs_hold"]
            assert ev_row.version == 1
            ship_row = fresh.get(Shipment, seeded["ship_in"])
            assert ship_row is not None
            assert ship_row.last_tracking_at is not None
            assert ship_row.last_tracking_at.astimezone(UTC) == datetime(
                2026, 11, 25, 15, 30, tzinfo=UTC
            )
            audit = fresh.scalar(
                select(AuditLog).where(
                    AuditLog.target_type == "TrackingEvent",
                    AuditLog.action == "IngestBatch.project",
                    AuditLog.request_id == "req-trk-proj-ok",
                )
            )
            assert audit is not None
            assert audit.actor_type == "agent"
            assert audit.on_behalf_of == str(scoped_user.user_id)

        # 5. 三路径: 列表查询可见 + 新建投射再测试 24h 撤销
        proj_ev_2 = uuid4()
        batch_for_undo = _create_batch(
            {
                "id": str(proj_ev_2),
                "shipmentId": str(seeded["ship_in"]),
                "at": "2026-11-26T10:00:00Z",
                "status": "out_for_delivery",
                "location": "US-ONT",
                "tags": ["normal"],
            },
            scoped_user.user_id,
        )
        proj_2_resp = client.post(
            f"/api/v1/ingest/batches/{batch_for_undo}/project",
            headers={"Idempotency-Key": "trk-proj-undo-target"},
        )
        assert proj_2_resp.status_code == 200, proj_2_resp.text
        undo_id_2 = proj_2_resp.json()["items"][0]["result"]["undoId"]

        # 撤销前先验证超出双仓范围的用户撤销报 403 DATA_SCOPE_DENIED
        no_wh_human = _make_user(
            engine,
            f"trk-undo-oob-{uuid4().hex[:8]}",
            roles=("warehouse_logistics",),
            permissions=("integration:import", "shipment:write", "agent_suggestion:create"),
            warehouse_ids=[seeded["wh_origin"]],
        )
        _switch_principal(client, monkeypatch, no_wh_human)
        undo_oob = client.post(
            f"/api/v1/agent/suggestions/{undo_id_2}/undo",
            headers={"Idempotency-Key": "trk-undo-oob-1"},
        )
        assert undo_oob.status_code == 403
        assert undo_oob.json()["code"] == "DATA_SCOPE_DENIED"

        # 合法双仓真人用户撤销 -> 删除新建 TrackingEvent 并还原 Shipment.last_tracking_at
        _switch_principal(client, monkeypatch, scoped_user)
        undo_ok = client.post(
            f"/api/v1/agent/suggestions/{undo_id_2}/undo",
            headers={"Idempotency-Key": "trk-undo-ok-1"},
        )
        assert undo_ok.status_code == 200, undo_ok.text
        assert undo_ok.json()["undone"] is True

        with Session(engine) as fresh:
            assert fresh.get(TrackingEvent, proj_ev_2) is None
            ship_after_undo = fresh.get(Shipment, seeded["ship_in"])
            assert ship_after_undo is not None
            assert ship_after_undo.last_tracking_at is not None
            assert ship_after_undo.last_tracking_at.astimezone(UTC) == datetime(
                2026, 11, 25, 15, 30, tzinfo=UTC
            )

        # 6. 批次替代 supersede 补偿标记
        assert human_admin.user_id is not None
        replacement_batch = _create_batch(
            {
                "id": str(uuid4()),
                "shipmentId": str(seeded["ship_in"]),
                "at": "2026-11-27T09:00:00Z",
                "status": "delivered",
                "location": "US-ONT8",
            },
            human_admin.user_id,
        )
        _switch_principal(client, monkeypatch, human_admin)
        sup_resp = client.post(
            f"/api/v1/ingest/batches/{ok_batch}/supersede",
            headers={"Idempotency-Key": "trk-supersede-1"},
            json={"newBatchId": str(replacement_batch), "expectedVersion": 2},
        )
        assert sup_resp.status_code == 200, sup_resp.text
        with Session(engine) as fresh:
            old_b = fresh.get(ImportBatch, ok_batch)
            assert old_b is not None
            assert old_b.status == "superseded"
            proj_item = fresh.scalar(
                select(IngestProjection).where(IngestProjection.batch_id == ok_batch)
            )
            assert proj_item is not None
            assert proj_item.compensated is True
            assert (
                fresh.scalar(
                    select(EntityEvent).where(
                        EntityEvent.event_type == "ingest_batch.projection.compensated",
                        EntityEvent.entity_type == "TrackingEvent",
                        EntityEvent.entity_id == str(proj_ev_id),
                    )
                )
                is not None
            )
            # 第一个投射曾写入 AgentUndo
            assert fresh.get(AgentUndo, UUID(undo_id)) is not None
            assert fresh.scalar(select(func.count()).select_from(TrackingEvent)) >= 4

    engine.dispose()


def test_tracking_classify_idempotency_and_revocation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_tracking_env(engine)

    user1 = _make_user(
        engine,
        f"trk-idem-u1-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )
    user2 = _make_user(
        engine,
        f"trk-idem-u2-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=("shipment:read", "shipment:write"),
        warehouse_ids=[seeded["wh_origin"], seeded["wh_dest"]],
    )

    body_1 = {"expectedVersion": 1, "tags": ["delay"]}
    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: user1
        r1 = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"Idempotency-Key": "trk-idem-key", "X-Request-ID": "req-idem-1"},
            json=body_1,
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["version"] == 2

        # 同人同键同体回放
        r1_replay = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"Idempotency-Key": "trk-idem-key"},
            json=body_1,
        )
        assert r1_replay.status_code == 200
        assert r1_replay.json() == r1.json()

        # 同键不同体 -> 409 IDEMPOTENCY_CONFLICT
        r1_mismatch = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"Idempotency-Key": "trk-idem-key"},
            json={"expectedVersion": 1, "tags": ["lost"]},
        )
        assert r1_mismatch.status_code == 409
        assert r1_mismatch.json()["code"] == "IDEMPOTENCY_CONFLICT"

        # 他人同键隔离: 不看到 user1 的回放, 按当前实体实际版本校验
        app.dependency_overrides[get_principal] = lambda: user2
        r2_conflict = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"Idempotency-Key": "trk-idem-key"},
            json=body_1,
        )
        assert r2_conflict.status_code == 409
        assert r2_conflict.json()["code"] == "CONFLICT_VERSION"

        r2_ok = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"Idempotency-Key": "trk-idem-key"},
            json={"expectedVersion": 2, "tags": ["returned"]},
        )
        assert r2_ok.status_code == 200
        assert r2_ok.json()["version"] == 3

        # 撤回单侧 UserWarehouseGrant 后同键回放 -> 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: user1
        with Session(engine, expire_on_commit=False) as session, session.begin():
            dest_grant = session.scalar(
                select(UserWarehouseGrant).where(
                    UserWarehouseGrant.user_id == user1.user_id,
                    UserWarehouseGrant.warehouse_id == seeded["wh_dest"],
                )
            )
            assert dest_grant is not None
            session.delete(dest_grant)

        revoked_scope = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"Idempotency-Key": "trk-idem-key"},
            json=body_1,
        )
        assert revoked_scope.status_code == 403
        assert revoked_scope.json()["code"] == "DATA_SCOPE_DENIED"

        # 撤回功能权限点后同键回放 -> 404
        with Session(engine, expire_on_commit=False) as session, session.begin():
            session.add(
                IamPermissionOverride(
                    user_id=user1.user_id,
                    permission="shipment:write",
                    effect="deny",
                    reason="revoke permission for tracking idempotency test",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )

        revoked_perm = client.post(
            f"/api/v1/logistics/tracking/{seeded['ev_in_1']}/classify",
            headers={"Idempotency-Key": "trk-idem-key"},
            json=body_1,
        )
        assert revoked_perm.status_code == 404

        # 全新 Session 核验 AuditLog
        with Session(engine) as fresh:
            audit = fresh.scalar(
                select(AuditLog).where(
                    AuditLog.target_type == "TrackingEvent",
                    AuditLog.action == "TrackingEvent.classify",
                    AuditLog.request_id == "req-idem-1",
                )
            )
            assert audit is not None
            assert audit.actor_type == "human"
            assert audit.on_behalf_of is None
            assert audit.request_id == "req-idem-1"

    engine.dispose()
