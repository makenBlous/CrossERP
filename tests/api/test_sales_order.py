"""P2-01-order: 销售订单只读接口、0049 回填迁移、双维范围、字段脱敏与目录驱动投射测试."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import yaml
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.errors import ErrorCode
from crosserp.auth.roles import Role
from crosserp.catalog import ingest_project
from crosserp.db.migrate import make_alembic_config, upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AuditLog,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    ImportBatch,
    MappingRule,
    OrderException,
    OrderLine,
    RawRow,
    SalesOrder,
    SalesOrderLine,
    Sku,
    SkuMapping,
    Store,
    UserRole,
    UserStoreGrant,
    Warehouse,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.ontology.catalog import load_catalog
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _seed_store(
    engine: object,
    name: str,
    *,
    platform: str = "amazon",
    marketplace: str = "Amazon.com",
    currency: str = "USD",
) -> UUID:
    store_id = uuid4()
    with Session(engine) as session, session.begin():  # type: ignore[arg-type]
        session.add(
            Store(
                id=store_id,
                platform=platform,
                marketplace=marketplace,
                name=name,
                currency=currency,
                version=1,
            )
        )
    return store_id


def _seed_warehouse(engine: object, name: str, *, kind: str = "domestic") -> UUID:
    warehouse_id = uuid4()
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():  # type: ignore[arg-type]
        session.add(
            Warehouse(
                id=warehouse_id,
                name=name,
                kind=kind,
                country="US",
                owner="ops",
                status="active",
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return warehouse_id


def _create_principal(
    engine: object,
    *,
    role: str = Role.ADMIN.value,
    agent: bool = False,
) -> Principal:
    with Session(engine) as session, session.begin():  # type: ignore[arg-type]
        user = create_user(
            session,
            username=f"sales-{uuid4().hex[:10]}",
            password="Sales-test-password-123",
            roles=(),
        )
        session.add(UserRole(user_id=user.id, role=role, granted_at=datetime.now(UTC)))
        user_id = user.id
    if agent:
        return Principal(
            user_id=user_id,
            roles=frozenset({role}),
            actor_type=ActorType.AGENT,
            agent_id="sales-agent",
            on_behalf_of=user_id,
            channel="mcp",
        )
    return Principal(user_id=user_id, roles=frozenset({role}))


def _switch_principal(client: TestClient, monkeypatch: object, principal: Principal) -> None:
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(  # type: ignore[attr-defined]
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _set_scope_rule(
    engine: object,
    *,
    name: str,
    entity: str,
    scope_type: str,
    values: list[str],
    updated_by: UUID,
) -> None:
    with Session(engine) as session, session.begin():  # type: ignore[arg-type]
        session.add(
            IamDataScopeRule(
                name=name,
                entity=entity,
                scope_type=scope_type,
                values=values,
                updated_by=updated_by,
                updated_at=datetime.now(UTC),
            )
        )


def test_sales_endpoints_match_openapi_metadata(json_client: TestClient) -> None:
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    generated = json_client.app.openapi()["paths"]
    targets = (
        ("get", "/api/v1/sales/orders"),
        ("get", "/api/v1/sales/orders/{id}"),
        ("get", "/api/v1/sales/channels"),
        ("get", "/api/v1/sales/fulfillment"),
    )
    for method, path in targets:
        actual = generated[path][method]["x-crosserp"]
        draft = spec["paths"][path][method]["x-crosserp"]
        for key in ("permission", "riskTier", "entity", "action"):
            assert actual[key] == draft[key], (path, key, actual, draft)
        assert actual["permission"] == "sales_order:read"
        assert actual["riskTier"] == "none"


def test_sales_read_endpoints_require_auth_and_permission(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    order_id = uuid4()
    for path in (
        "/api/v1/sales/orders",
        f"/api/v1/sales/orders/{order_id}",
        "/api/v1/sales/channels",
        "/api/v1/sales/fulfillment",
    ):
        unauth = json_client.get(path)
        assert unauth.status_code == 401, path
        assert unauth.json()["code"] == ErrorCode.AUTH_REQUIRED

    admin = _create_principal(api_engine, role=Role.ADMIN.value)
    with Session(api_engine) as session, session.begin():
        session.add(
            IamPermissionOverride(
                user_id=admin.user_id,
                permission="sales_order:read",
                effect="deny",
                reason="测试无权限 404",
                created_by=admin.user_id,
                created_at=datetime.now(UTC),
            )
        )
    _switch_principal(json_client, monkeypatch, admin)
    for path in (
        "/api/v1/sales/orders",
        f"/api/v1/sales/orders/{order_id}",
        "/api/v1/sales/channels",
        "/api/v1/sales/fulfillment",
    ):
        denied = json_client.get(path)
        assert denied.status_code == 404, path
        assert denied.json()["code"] == ErrorCode.FORBIDDEN

    allowed = _create_principal(api_engine, role=Role.ADMIN.value)
    _switch_principal(json_client, monkeypatch, allowed)
    assert json_client.get(f"/api/v1/sales/orders/{uuid4()}").status_code == 404
    assert json_client.get("/api/v1/sales/orders/not-a-uuid").status_code == 404


def test_0049_migration_backfills_order_line_readonly(tmp_path: Path) -> None:
    db_path = tmp_path / "backfill.db"
    url = sqlite_file_url(db_path)
    command.upgrade(make_alembic_config(url), "0048_inv_alert")
    engine = make_engine(url)
    store_id = uuid4()
    batch_id = uuid4()
    t1 = datetime(2026, 11, 1, 8, 30, tzinfo=UTC)
    t2 = datetime(2026, 11, 2, 9, 15, tzinfo=UTC)
    try:
        with Session(engine) as session, session.begin():
            session.add(
                Store(
                    id=store_id,
                    platform="amazon",
                    marketplace="Amazon.com",
                    name="美站一店",
                    currency="USD",
                    version=1,
                )
            )
            session.add(
                ImportBatch(
                    id=batch_id,
                    connector_id="generic.mapped",
                    connector_version="1",
                    file_name="orders.csv",
                    file_sha256="b" * 64,
                    imported_at=t1,
                    row_count=3,
                    status="projected",
                    error_count=0,
                )
            )
            raw1 = RawRow(batch_id=batch_id, row_no=1, payload_json={"order_id": "ORD-001"})
            raw2 = RawRow(batch_id=batch_id, row_no=2, payload_json={"order_id": "ORD-001"})
            raw3 = RawRow(batch_id=batch_id, row_no=3, payload_json={"order_id": "ORD-002"})
            session.add_all([raw1, raw2, raw3])
            session.flush()
            session.add(
                Sku(
                    id=uuid4(),
                    store_id=store_id,
                    platform_sku="AMZ-CUP-1",
                    internal_sku="INT-CUP-1",
                    title="不锈钢保温杯",
                    aliases_json=[],
                    active=True,
                    created_at=t1,
                    updated_at=t1,
                )
            )
            session.add_all(
                [
                    OrderLine(
                        id=uuid4(),
                        store_id=store_id,
                        platform_order_id="ORD-001",
                        order_item_id="ITEM-1",
                        platform_sku="AMZ-CUP-1",
                        qty=2,
                        order_date=t2,
                        item_price=Decimal("19.9950"),
                        currency="USD",
                        source_batch_id=batch_id,
                        raw_row_id=raw1.id,
                    ),
                    OrderLine(
                        id=uuid4(),
                        store_id=store_id,
                        platform_order_id="ORD-001",
                        order_item_id="ITEM-2",
                        platform_sku="UNMAPPED-SKU",
                        qty=1,
                        order_date=t1,
                        item_price=Decimal("5.5000"),
                        currency="USD",
                        source_batch_id=batch_id,
                        raw_row_id=raw2.id,
                    ),
                    OrderLine(
                        id=uuid4(),
                        store_id=store_id,
                        platform_order_id="ORD-002",
                        order_item_id="ITEM-3",
                        platform_sku="AMZ-CUP-1",
                        qty=3,
                        order_date=t2,
                        item_price=None,
                        currency="USD",
                        source_batch_id=batch_id,
                        raw_row_id=raw3.id,
                    ),
                ]
            )
            raw_ids_ord1 = sorted([raw1.id, raw2.id])

        upgrade_head(url)
        with Session(engine) as session:
            assert session.scalar(select(func.count()).select_from(OrderLine)) == 3
            orders = list(session.scalars(select(SalesOrder).order_by(SalesOrder.order_no)))
            assert len(orders) == 2
            ord1, ord2 = orders
            assert ord1.order_no == "ORD-001"
            assert ord1.ordered_at == t1
            assert ord1.status == "pending"
            assert ord1.fulfillment == "Merchant"
            assert ord1.refund_amount_minor == Decimal("0.0000")
            assert ord1.provenance_json["sourceTable"] == "order_line"
            assert len(ord1.provenance_json["orderLineIds"]) == 2
            assert sorted(ord1.provenance_json["rawRowIds"]) == raw_ids_ord1

            lines1 = list(
                session.scalars(
                    select(SalesOrderLine)
                    .where(SalesOrderLine.order_id == ord1.id)
                    .order_by(SalesOrderLine.line_no)
                )
            )
            assert len(lines1) == 2
            by_sku = {line.internal_sku: line for line in lines1}
            assert set(by_sku) == {"INT-CUP-1", "UNMAPPED-SKU"}
            assert by_sku["INT-CUP-1"].title == "不锈钢保温杯"
            assert by_sku["INT-CUP-1"].unit_price_amount == Decimal("19.9950")
            assert by_sku["UNMAPPED-SKU"].title == ""
            assert by_sku["UNMAPPED-SKU"].unit_price_amount == Decimal("5.5000")

            lines2 = list(
                session.scalars(select(SalesOrderLine).where(SalesOrderLine.order_id == ord2.id))
            )
            assert len(lines2) == 1
            assert lines2[0].internal_sku == "INT-CUP-1"
            assert lines2[0].unit_price_amount is None
    finally:
        engine.dispose()


def test_sales_dual_scope_matrix_and_channels(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_allowed = _seed_store(api_engine, "允许店铺", platform="amazon", marketplace="Amazon.com")
    store_denied = _seed_store(api_engine, "禁止店铺", platform="shopify", marketplace="Shopify")
    wh_allowed = _seed_warehouse(api_engine, "允许仓", kind="domestic")
    wh_denied = _seed_warehouse(api_engine, "禁止仓", kind="overseas")

    operator = _create_principal(api_engine, role=Role.ADMIN.value)
    _set_scope_rule(
        api_engine,
        name="sales-store-scope",
        entity="SalesOrder",
        scope_type="storeIds",
        values=[str(store_allowed)],
        updated_by=operator.user_id,
    )
    _set_scope_rule(
        api_engine,
        name="store-channel-scope",
        entity="Store",
        scope_type="storeIds",
        values=[str(store_allowed)],
        updated_by=operator.user_id,
    )
    _set_scope_rule(
        api_engine,
        name="sales-wh-scope",
        entity="SalesOrder",
        scope_type="warehouseIds",
        values=[str(wh_allowed)],
        updated_by=operator.user_id,
    )

    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    o_store_only = uuid4()
    o_both_ok = uuid4()
    o_wh_denied = uuid4()
    o_store_denied = uuid4()
    o_both_denied = uuid4()
    with Session(api_engine) as session, session.begin():
        session.add_all(
            [
                SalesOrder(
                    id=o_store_only,
                    store_id=store_allowed,
                    order_no="ORD-STORE-ONLY",
                    ordered_at=now,
                    status="pending",
                    fulfillment="Merchant",
                    warehouse_id=None,
                    refund_amount_minor=Decimal("0.0000"),
                    currency="USD",
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                SalesOrder(
                    id=o_both_ok,
                    store_id=store_allowed,
                    order_no="ORD-BOTH-OK",
                    ordered_at=now,
                    status="shipped",
                    fulfillment="FBM",
                    warehouse_id=wh_allowed,
                    shipped_at=now,
                    refund_amount_minor=Decimal("1.2500"),
                    currency="USD",
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                SalesOrder(
                    id=o_wh_denied,
                    store_id=store_allowed,
                    order_no="ORD-WH-DENIED",
                    ordered_at=now,
                    status="pending",
                    fulfillment="FBM",
                    warehouse_id=wh_denied,
                    refund_amount_minor=Decimal("0.0000"),
                    currency="USD",
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                SalesOrder(
                    id=o_store_denied,
                    store_id=store_denied,
                    order_no="ORD-STORE-DENIED",
                    ordered_at=now,
                    status="pending",
                    fulfillment="FBM",
                    warehouse_id=wh_allowed,
                    refund_amount_minor=Decimal("0.0000"),
                    currency="USD",
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                SalesOrder(
                    id=o_both_denied,
                    store_id=store_denied,
                    order_no="ORD-BOTH-DENIED",
                    ordered_at=now,
                    status="pending",
                    fulfillment="Merchant",
                    warehouse_id=None,
                    refund_amount_minor=Decimal("0.0000"),
                    currency="USD",
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    _switch_principal(json_client, monkeypatch, operator)
    orders_resp = json_client.get("/api/v1/sales/orders")
    assert orders_resp.status_code == 200, orders_resp.text
    order_ids = {item["id"] for item in orders_resp.json()["items"]}
    assert order_ids == {str(o_store_only), str(o_both_ok)}
    assert orders_resp.json()["total"] == 2

    fulfillment_resp = json_client.get("/api/v1/sales/fulfillment")
    assert fulfillment_resp.status_code == 200
    assert {item["id"] for item in fulfillment_resp.json()["items"]} == {
        str(o_store_only),
        str(o_both_ok),
    }

    assert json_client.get(f"/api/v1/sales/orders/{o_store_only}").status_code == 200
    detail_ok = json_client.get(f"/api/v1/sales/orders/{o_both_ok}")
    assert detail_ok.status_code == 200
    assert detail_ok.json()["refund"] == {"amountMinor": 12500, "currency": "USD"}
    assert isinstance(detail_ok.json()["refund"]["amountMinor"], int)

    for forbidden_id in (o_wh_denied, o_store_denied, o_both_denied):
        assert json_client.get(f"/api/v1/sales/orders/{forbidden_id}").status_code == 404

    channels_resp = json_client.get("/api/v1/sales/channels")
    assert channels_resp.status_code == 200, channels_resp.text
    channels = channels_resp.json()["items"]
    assert len(channels) == 1
    assert channels[0]["storeId"] == str(store_allowed)
    assert channels[0]["platform"] == "amazon"
    assert channels[0]["orderCount"] == 3
    assert channels[0]["pendingCount"] == 2
    assert channels[0]["shippedCount"] == 1


def test_sales_empty_scope_and_unimplemented_dimension(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "范围测试店")
    wh_id = _seed_warehouse(api_engine, "范围测试仓")
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    order_no_wh = uuid4()
    order_with_wh = uuid4()
    with Session(api_engine) as session, session.begin():
        session.add_all(
            [
                SalesOrder(
                    id=order_no_wh,
                    store_id=store_id,
                    order_no="ORD-EMPTY-1",
                    ordered_at=now,
                    status="pending",
                    fulfillment="Merchant",
                    warehouse_id=None,
                    refund_amount_minor=Decimal("0.0000"),
                    currency="USD",
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                SalesOrder(
                    id=order_with_wh,
                    store_id=store_id,
                    order_no="ORD-EMPTY-2",
                    ordered_at=now,
                    status="pending",
                    fulfillment="FBM",
                    warehouse_id=wh_id,
                    refund_amount_minor=Decimal("0.0000"),
                    currency="USD",
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    # 1. 空仓库范围 (如 store_operator 角色): 仅允许 warehouse_id IS NULL 的订单
    store_op = _create_principal(api_engine, role="store_operator")
    with Session(api_engine) as session, session.begin():
        session.add(
            UserStoreGrant(
                user_id=store_op.user_id,
                store_id=store_id,
                granted_by=store_op.user_id,
                granted_at=datetime.now(UTC),
            )
        )
    _switch_principal(json_client, monkeypatch, store_op)
    resp_store_op = json_client.get("/api/v1/sales/orders")
    assert resp_store_op.status_code == 200
    assert [item["id"] for item in resp_store_op.json()["items"]] == [str(order_no_wh)]
    assert json_client.get(f"/api/v1/sales/orders/{order_with_wh}").status_code == 404

    # 2. 空店铺范围: 全部不可见
    admin = _create_principal(api_engine, role=Role.ADMIN.value)
    _set_scope_rule(
        api_engine,
        name="empty-store",
        entity="SalesOrder",
        scope_type="storeIds",
        values=[],
        updated_by=admin.user_id,
    )
    _switch_principal(json_client, monkeypatch, admin)
    empty_resp = json_client.get("/api/v1/sales/orders")
    assert empty_resp.status_code == 200
    assert empty_resp.json()["items"] == []
    assert empty_resp.json()["total"] == 0
    assert json_client.get(f"/api/v1/sales/orders/{order_no_wh}").status_code == 404

    # 3. 未实现维度 (如 purchaser 带 purchaseOrder): 4 个接口一律 403 SCOPE_DIMENSION_UNIMPLEMENTED
    purchaser = _create_principal(api_engine, role="purchaser")
    with Session(api_engine) as session, session.begin():
        session.add(
            IamPermissionOverride(
                user_id=purchaser.user_id,
                permission="sales_order:read",
                effect="allow",
                reason="测试未实现维度拦截",
                created_by=admin.user_id,
                created_at=datetime.now(UTC),
            )
        )
    _switch_principal(json_client, monkeypatch, purchaser)
    for path in (
        "/api/v1/sales/orders",
        f"/api/v1/sales/orders/{order_no_wh}",
        "/api/v1/sales/channels",
        "/api/v1/sales/fulfillment",
    ):
        resp = json_client.get(path)
        assert resp.status_code == 403, path
        assert resp.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
        assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"


def test_sales_buyer_contact_field_redaction(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "脱敏店铺")
    order_id = uuid4()
    now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    with Session(api_engine) as session, session.begin():
        session.add(
            SalesOrder(
                id=order_id,
                store_id=store_id,
                order_no="ORD-BUYER-1",
                ordered_at=now,
                status="pending",
                fulfillment="Merchant",
                buyer_name="Alice Buyer",
                buyer_email="alice@example.com",
                refund_amount_minor=Decimal("0.0000"),
                currency="USD",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )

    admin_with_contact = _create_principal(api_engine, role=Role.ADMIN.value)
    _switch_principal(json_client, monkeypatch, admin_with_contact)
    detail_visible = json_client.get(f"/api/v1/sales/orders/{order_id}").json()
    assert detail_visible["buyerName"] == "Alice Buyer"
    assert detail_visible["buyerEmail"] == "alice@example.com"
    list_visible = json_client.get("/api/v1/sales/orders").json()["items"][0]
    assert list_visible["buyerName"] == "Alice Buyer"
    assert list_visible["buyerEmail"] == "alice@example.com"

    admin_without_contact = _create_principal(api_engine, role=Role.ADMIN.value)
    with Session(api_engine) as session, session.begin():
        session.add(
            IamPermissionOverride(
                user_id=admin_without_contact.user_id,
                permission="buyer.contact:read",
                effect="deny",
                reason="测试买家字段裁剪",
                created_by=admin_with_contact.user_id,
                created_at=datetime.now(UTC),
            )
        )
    _switch_principal(json_client, monkeypatch, admin_without_contact)
    detail_redacted = json_client.get(f"/api/v1/sales/orders/{order_id}").json()
    assert "buyerName" not in detail_redacted
    assert "buyerEmail" not in detail_redacted
    list_redacted = json_client.get("/api/v1/sales/orders").json()["items"][0]
    assert "buyerName" not in list_redacted
    assert "buyerEmail" not in list_redacted
    fulfillment_redacted = json_client.get("/api/v1/sales/fulfillment").json()["items"][0]
    assert "buyerName" not in fulfillment_redacted
    assert "buyerEmail" not in fulfillment_redacted


def test_ingest_project_catalog_driven_and_sales_order_projection(api_engine, monkeypatch) -> None:
    catalog = load_catalog()
    expected_commands = {(a.entity, a.id) for a in catalog.actions if a.kind == "命令"}
    assert expected_commands.issubset(set(ingest_project._ACTION_DEFINITIONS))
    assert ("SalesOrder", "IngestBatch.project") in ingest_project._ACTION_DEFINITIONS
    assert ("SalesOrder", "SalesOrder.ingest") in ingest_project._ACTION_DEFINITIONS

    store_id = _seed_store(api_engine, "投射店铺")
    wh_id = _seed_warehouse(api_engine, "投射仓库", kind="FBA")
    other_store = _seed_store(api_engine, "越界店铺")
    now = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)

    with Session(api_engine) as session, session.begin():
        user = create_user(
            session,
            username="proj-sales-admin",
            password="Proj-sales-password-123",
            roles=(Role.ADMIN.value,),
        )
        human_id = user.id
        session.add(
            Sku(
                id=uuid4(),
                store_id=store_id,
                platform_sku="P-KNOWN",
                internal_sku="INT-KNOWN",
                title="已知商品",
                aliases_json=[],
                active=True,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            SkuMapping(
                id=uuid4(),
                store_id=store_id,
                platform_sku="P-MAPPED",
                internal_sku="INT-MAPPED",
                confidence="high",
                source="manual",
                state="confirmed",
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        session.add(
            MappingRule(
                id=uuid4(),
                rule_key="sales-order-ingest",
                rule_version="sales-order-v1",
                kind="order",
                body_json={"projection": {"entity": "SalesOrder", "action": "SalesOrder.ingest"}},
                status="active",
                verified=True,
                created_at=now,
            )
        )
        session.add(
            IamDataScopeRule(
                name="proj-store-scope",
                entity="SalesOrder",
                scope_type="storeIds",
                values=[str(store_id)],
                updated_by=human_id,
                updated_at=now,
            )
        )
        session.add(
            IamDataScopeRule(
                name="proj-wh-scope",
                entity="SalesOrder",
                scope_type="warehouseIds",
                values=[str(wh_id)],
                updated_by=human_id,
                updated_at=now,
            )
        )

    app = create_app(str(api_engine.url.render_as_string(hide_password=False)))
    try:
        with TestClient(app) as client:
            agent = Principal(
                user_id=human_id,
                roles=frozenset({Role.ADMIN.value}),
                actor_type=ActorType.AGENT,
                agent_id="sales-proj-agent",
                on_behalf_of=human_id,
                channel="mcp",
            )
            _switch_principal(client, monkeypatch, agent)

            order_ok_id = uuid4()
            order_exc_id = uuid4()
            batch_ok_id = uuid4()
            with Session(api_engine) as session, session.begin():
                session.add(
                    ImportBatch(
                        id=batch_ok_id,
                        connector_id="generic.mapped",
                        connector_version="1",
                        mapping_rule_version="sales-order-v1",
                        file_name="sales-orders.csv",
                        file_sha256="c" * 64,
                        imported_at=now,
                        row_count=2,
                        landed_count=2,
                        valid_count=2,
                        status="cleansed",
                        error_count=0,
                        created_by=human_id,
                    )
                )
                session.add_all(
                    [
                        RawRow(
                            batch_id=batch_ok_id,
                            row_no=1,
                            payload_json={
                                "id": str(order_ok_id),
                                "storeId": str(store_id),
                                "orderNo": "PROJ-OK-1",
                                "orderedAt": "2026-11-11T10:00:00+00:00",
                                "status": "pending",
                                "fulfillment": "FBA",
                                "warehouseId": str(wh_id),
                                "buyerName": "Bob",
                                "buyerEmail": "bob@example.com",
                                "lines": [
                                    {
                                        "internalSku": "INT-KNOWN",
                                        "title": "已知商品",
                                        "qty": 2,
                                        "unitPrice": {"amountMinor": 150000, "currency": "USD"},
                                    },
                                    {
                                        "internalSku": "INT-MAPPED",
                                        "title": "已映射商品",
                                        "qty": 1,
                                        "unitPrice": {"amountMinor": 80000, "currency": "USD"},
                                    },
                                ],
                            },
                            received_at=now,
                        ),
                        RawRow(
                            batch_id=batch_ok_id,
                            row_no=2,
                            payload_json={
                                "id": str(order_exc_id),
                                "storeId": str(store_id),
                                "orderNo": "PROJ-EXC-1",
                                "orderedAt": "2026-11-11T10:05:00+00:00",
                                "status": "pending",
                                "fulfillment": "UNKNOWN_CARRIER",
                                "expectedTotalQty": 5,
                                "lines": [
                                    {
                                        "internalSku": "INT-UNMAPPED-999",
                                        "title": "未知SKU",
                                        "qty": 2,
                                    }
                                ],
                            },
                            received_at=now,
                        ),
                    ]
                )

            proj_resp = client.post(
                f"/api/v1/ingest/batches/{batch_ok_id}/project",
                headers={"Idempotency-Key": "sales-proj-1"},
            )
            assert proj_resp.status_code == 200, proj_resp.text
            assert proj_resp.json()["projected"] == 2

            # 全新 Session 校验: 不双写 order_line, 生成 OrderException 与审计撤销记录
            with Session(api_engine) as fresh:
                assert fresh.scalar(select(func.count()).select_from(OrderLine)) == 0
                ok_row = fresh.get(SalesOrder, order_ok_id)
                assert ok_row is not None
                assert ok_row.order_no == "PROJ-OK-1"
                assert ok_row.warehouse_id == wh_id
                exc_row = fresh.get(SalesOrder, order_exc_id)
                assert exc_row is not None
                exc_kinds = set(
                    fresh.scalars(
                        select(OrderException.kind).where(OrderException.order_id == order_exc_id)
                    )
                )
                assert exc_kinds == {"sku_unmapped", "qty_mismatch", "fulfillment_unknown"}
                versions = list(
                    fresh.scalars(
                        select(EntityVersion).where(
                            EntityVersion.entity_type == "SalesOrder",
                            EntityVersion.entity_id == str(order_ok_id),
                        )
                    )
                )
                assert len(versions) == 1
                assert versions[0].actor_type == "agent"
                assert versions[0].on_behalf_of == human_id
                assert versions[0].source_batch_id == batch_ok_id
                audits = list(
                    fresh.scalars(
                        select(AuditLog).where(
                            AuditLog.target_type == "SalesOrder",
                            AuditLog.action == "IngestBatch.project",
                        )
                    )
                )
                assert len(audits) == 2
                undo_row = fresh.scalar(
                    select(AgentUndo).where(
                        AgentUndo.entity_type == "SalesOrder",
                        AgentUndo.entity_id == str(order_ok_id),
                    )
                )
                assert undo_row is not None
                undo_id = undo_row.id

            # 越界门店拒绝并回滚 + transit 仓拒绝
            batch_oob_id = uuid4()
            batch_transit_id = uuid4()
            with Session(api_engine) as session, session.begin():
                session.add_all(
                    [
                        ImportBatch(
                            id=batch_oob_id,
                            connector_id="generic.mapped",
                            connector_version="1",
                            mapping_rule_version="sales-order-v1",
                            file_name="oob.csv",
                            file_sha256="d" * 64,
                            imported_at=now,
                            row_count=1,
                            status="cleansed",
                            error_count=0,
                            created_by=human_id,
                        ),
                        RawRow(
                            batch_id=batch_oob_id,
                            row_no=1,
                            payload_json={
                                "id": str(uuid4()),
                                "storeId": str(other_store),
                                "orderNo": "PROJ-OOB",
                            },
                            received_at=now,
                        ),
                        ImportBatch(
                            id=batch_transit_id,
                            connector_id="generic.mapped",
                            connector_version="1",
                            mapping_rule_version="sales-order-v1",
                            file_name="transit.csv",
                            file_sha256="e" * 64,
                            imported_at=now,
                            row_count=1,
                            status="cleansed",
                            error_count=0,
                            created_by=human_id,
                        ),
                        RawRow(
                            batch_id=batch_transit_id,
                            row_no=1,
                            payload_json={
                                "id": str(uuid4()),
                                "storeId": str(store_id),
                                "warehouseId": str(TRANSIT_WAREHOUSE_ID),
                                "orderNo": "PROJ-TRANSIT",
                            },
                            received_at=now,
                        ),
                    ]
                )

            oob_resp = client.post(
                f"/api/v1/ingest/batches/{batch_oob_id}/project",
                headers={"Idempotency-Key": "sales-proj-oob"},
            )
            assert oob_resp.status_code == 403
            assert oob_resp.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

            transit_resp = client.post(
                f"/api/v1/ingest/batches/{batch_transit_id}/project",
                headers={"Idempotency-Key": "sales-proj-transit"},
            )
            assert transit_resp.status_code == 422
            assert transit_resp.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

            # 真人撤销投射新建的 SalesOrder 草稿
            human_principal = Principal(user_id=human_id, roles=frozenset({Role.ADMIN.value}))
            _switch_principal(client, monkeypatch, human_principal)
            undo_resp = client.post(
                f"/api/v1/agent/suggestions/{undo_id}/undo",
                headers={"Idempotency-Key": "sales-undo-1"},
            )
            assert undo_resp.status_code == 200, undo_resp.text
            assert undo_resp.json()["undone"] is True
            with Session(api_engine) as fresh:
                assert fresh.get(SalesOrder, order_ok_id) is None
                assert (
                    fresh.scalar(
                        select(func.count())
                        .select_from(SalesOrderLine)
                        .where(SalesOrderLine.order_id == order_ok_id)
                    )
                    == 0
                )

            # 投射更新已有订单为 partially_refunded 并撤销回退原状态
            batch_update_id = uuid4()
            with Session(api_engine) as session, session.begin():
                session.add(
                    ImportBatch(
                        id=batch_update_id,
                        connector_id="generic.mapped",
                        connector_version="1",
                        mapping_rule_version="sales-order-v1",
                        file_name="sales-refund.csv",
                        file_sha256="f" * 64,
                        imported_at=now,
                        row_count=1,
                        status="cleansed",
                        error_count=0,
                        created_by=human_id,
                    )
                )
                session.add(
                    RawRow(
                        batch_id=batch_update_id,
                        row_no=1,
                        payload_json={
                            "id": str(order_exc_id),
                            "storeId": str(store_id),
                            "orderNo": "PROJ-EXC-1",
                            "status": "partially_refunded",
                            "fulfillment": "Merchant",
                            "refund": {"amountMinor": 250000, "currency": "USD"},
                        },
                        received_at=now,
                    )
                )
            _switch_principal(client, monkeypatch, agent)
            upd_resp = client.post(
                f"/api/v1/ingest/batches/{batch_update_id}/project",
                headers={"Idempotency-Key": "sales-proj-upd"},
            )
            assert upd_resp.status_code == 200, upd_resp.text
            with Session(api_engine) as fresh:
                updated_order = fresh.get(SalesOrder, order_exc_id)
                assert updated_order is not None
                assert updated_order.status == "partially_refunded"
                assert updated_order.refund_amount_minor == Decimal("25.0000")
                upd_undo = fresh.scalar(
                    select(AgentUndo)
                    .where(
                        AgentUndo.entity_type == "SalesOrder",
                        AgentUndo.entity_id == str(order_exc_id),
                    )
                    .order_by(AgentUndo.action_version.desc())
                )
                assert upd_undo is not None
                upd_undo_id = upd_undo.id
            _switch_principal(client, monkeypatch, human_principal)
            undo_upd_resp = client.post(
                f"/api/v1/agent/suggestions/{upd_undo_id}/undo",
                headers={"Idempotency-Key": "sales-undo-upd"},
            )
            assert undo_upd_resp.status_code == 200, undo_upd_resp.text
            with Session(api_engine) as fresh:
                reverted_order = fresh.get(SalesOrder, order_exc_id)
                assert reverted_order is not None
                assert reverted_order.status == "pending"
                assert reverted_order.refund_amount_minor == Decimal("0.0000")
    finally:
        app.state.database_engine.dispose()
