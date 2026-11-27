"""P2-01-ship: 销售订单单笔/批量发货、FBA 仓、双维范围、移动加权扣库、审批与幂等测试."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.errors import ErrorCode
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.sales_shipping import (
    post_sales_orders_by_id_ship,
    post_sales_orders_ship,
)
from crosserp.auth.roles import Role
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Approval,
    AuditLog,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    SalesOrder,
    SalesOrderLine,
    StockBalance,
    StockMovement,
    Store,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _seed_store(engine: Any, name: str) -> UUID:
    store_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Store(
                id=store_id,
                platform="amazon",
                marketplace="Amazon.com",
                name=name,
                currency="USD",
                version=1,
            )
        )
    return store_id


def _seed_warehouse(engine: Any, name: str, *, kind: str = "domestic") -> UUID:
    warehouse_id = uuid4()
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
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


def _ensure_transit_warehouse(engine: Any) -> UUID:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        existing = session.get(Warehouse, TRANSIT_WAREHOUSE_ID)
        if existing is None:
            session.add(
                Warehouse(
                    id=TRANSIT_WAREHOUSE_ID,
                    name="系统在途仓",
                    kind="transit",
                    country="CN",
                    owner="system",
                    status="active",
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
    return TRANSIT_WAREHOUSE_ID


def _seed_stock(
    engine: Any,
    *,
    warehouse_id: UUID,
    internal_sku: str,
    qty: int,
    amount_minor: int,
    posted_at: datetime | None = None,
) -> None:
    ts = posted_at or datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        post_stock_movement(
            session,
            warehouse_id=warehouse_id,
            internal_sku=internal_sku,
            batch_id=None,
            qty_delta=qty,
            value_delta_minor=amount_minor,
            source_type="seed_in",
            source_id=uuid4(),
            posted_at=ts,
        )


def _seed_order(
    engine: Any,
    *,
    store_id: UUID,
    warehouse_id: UUID | None,
    fulfillment: str = "FBM",
    status: str = "pending",
    version: int = 1,
    lines: list[tuple[str, int]] | None = None,
    order_no: str | None = None,
) -> UUID:
    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    order_id = uuid4()
    resolved_no = f"ORD-SHIP-{uuid4().hex[:8]}" if order_no is None else order_no
    resolved_lines = [("SKU-DEFAULT", 2)] if lines is None else lines
    with Session(engine) as session, session.begin():
        session.add(
            SalesOrder(
                id=order_id,
                store_id=store_id,
                order_no=resolved_no,
                ordered_at=now,
                status=status,
                fulfillment=fulfillment,
                warehouse_id=warehouse_id,
                refund_amount_minor=Decimal("0.0000"),
                currency="USD",
                provenance_json={},
                version=version,
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        for idx, (sku, qty) in enumerate(resolved_lines, start=1):
            session.add(
                SalesOrderLine(
                    id=uuid4(),
                    order_id=order_id,
                    line_no=idx,
                    internal_sku=sku,
                    title=f"Item {sku}",
                    qty=qty,
                    unit_price_amount=Decimal("10.0000"),
                    currency="USD",
                )
            )
    return order_id


def _create_user_principal(
    engine: Any,
    *,
    role: str = Role.ADMIN.value,
    roles: tuple[str, ...] = (),
    permissions: tuple[tuple[str, str], ...] = (),
    agent: bool = False,
) -> tuple[Principal, str]:
    username = f"ship-{uuid4().hex[:10]}"
    password = "Ship-test-password-123"
    now = datetime.now(UTC)
    assigned_roles = roles if roles else (role,)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password=password, roles=())
        for assigned_role in assigned_roles:
            session.add(UserRole(user_id=user.id, role=assigned_role, granted_at=now))
        for perm, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect=effect,
                    reason="ship test",
                    created_by=user.id,
                    created_at=now,
                )
            )
        user_id = user.id
    if agent:
        return (
            Principal(
                user_id=user_id,
                roles=frozenset(assigned_roles),
                actor_type=ActorType.AGENT,
                agent_id="ship-agent",
                on_behalf_of=user_id,
                delegation_id="dlg-ship-1",
                channel="mcp",
            ),
            username,
        )
    return Principal(user_id=user_id, roles=frozenset(assigned_roles)), username


def _grant_store_and_warehouse(
    engine: Any,
    *,
    user_id: UUID,
    store_ids: list[UUID],
    warehouse_ids: list[UUID],
    granter_id: UUID,
) -> None:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        for sid in store_ids:
            session.add(
                UserStoreGrant(
                    user_id=user_id,
                    store_id=sid,
                    granted_by=granter_id,
                    granted_at=now,
                )
            )
        for wid in warehouse_ids:
            session.add(
                UserWarehouseGrant(
                    user_id=user_id,
                    warehouse_id=wid,
                    granted_by=granter_id,
                    granted_at=now,
                )
            )


def _switch_principal(client: TestClient, monkeypatch: Any, principal: Principal) -> None:
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _balance_snapshot(engine: Any, warehouse_id: UUID, sku: str) -> tuple[int, int]:
    with Session(engine) as session:
        bal = session.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == warehouse_id,
                StockBalance.internal_sku == sku,
                StockBalance.batch_key == "",
            )
        )
        if bal is None:
            return (0, 0)
        return (bal.on_hand, to_amount_minor(bal.balance_amount_minor))


def test_sales_ship_openapi_metadata_csrf_and_schema_guards(
    json_client: TestClient, api_engine
) -> None:
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    generated = json_client.app.openapi()["paths"]
    targets = (
        (
            "post",
            "/api/v1/sales/orders/{id}/ship",
            post_sales_orders_by_id_ship,
            "SalesOrder",
            "SalesOrder.ship",
            "delivery_note:submit",
            "high",
            "dispatcher",
        ),
        (
            "post",
            "/api/v1/sales/orders/ship",
            post_sales_orders_ship,
            "SalesOrder",
            "SalesOrder.ship",
            "delivery_note:submit",
            "high",
            "dispatcher",
        ),
    )
    for method, path, endpoint, entity, action, permission, risk_tier, idem in targets:
        actual = generated[path][method]["x-crosserp"]
        draft = spec["paths"][path][method]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert actual["entity"] == draft["entity"] == entity == meta.entity
        assert actual["action"] == draft["action"] == action == meta.action
        assert actual["permission"] == draft["permission"] == permission == meta.permission
        assert actual["riskTier"] == draft["riskTier"] == risk_tier == meta.risk_tier
        assert meta.idempotency == idem

    store_id = _seed_store(api_engine, "CSRF发货测试店")
    wh_id = _seed_warehouse(api_engine, "CSRF发货测试仓")
    order_id = _seed_order(api_engine, store_id=store_id, warehouse_id=wh_id)

    # Cookie 登录下未带 / 错误 CSRF Token -> 403 CSRF_INVALID
    _, username = _create_user_principal(api_engine, role=Role.ADMIN.value)
    login = json_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": "Ship-test-password-123"},
    )
    assert login.status_code == 200
    csrf_token = login.json()["csrfToken"]

    no_csrf = json_client.post(
        f"/api/v1/sales/orders/{order_id}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert no_csrf.status_code == 403
    assert no_csrf.json()["code"] == ErrorCode.CSRF_INVALID

    bad_csrf_batch = json_client.post(
        "/api/v1/sales/orders/ship",
        headers={"X-CSRF-Token": "wrong-token"},
        json={
            "orders": [{"id": str(order_id), "expectedVersion": 1}],
            "occurredAt": "2026-11-20T12:00:00Z",
        },
    )
    assert bad_csrf_batch.status_code == 403
    assert bad_csrf_batch.json()["code"] == ErrorCode.CSRF_INVALID

    # extra="forbid" / 无时区 / 数字时间戳 / 布尔或负 version / 重复订单 -> 422
    extra_single = json_client.post(
        f"/api/v1/sales/orders/{order_id}/ship",
        headers={"X-CSRF-Token": csrf_token},
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z", "extra": 1},
    )
    assert extra_single.status_code == 422

    naive_dt = json_client.post(
        f"/api/v1/sales/orders/{order_id}/ship",
        headers={"X-CSRF-Token": csrf_token},
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00"},
    )
    assert naive_dt.status_code == 422
    assert naive_dt.json()["code"] == ErrorCode.VALIDATION_FAILED

    numeric_dt = json_client.post(
        f"/api/v1/sales/orders/{order_id}/ship",
        headers={"X-CSRF-Token": csrf_token},
        json={"expectedVersion": 1, "occurredAt": 1700000000},
    )
    assert numeric_dt.status_code == 422
    assert numeric_dt.json()["code"] == ErrorCode.VALIDATION_FAILED

    bool_ver = json_client.post(
        f"/api/v1/sales/orders/{order_id}/ship",
        headers={"X-CSRF-Token": csrf_token},
        json={"expectedVersion": True, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert bool_ver.status_code == 422

    dup_batch = json_client.post(
        "/api/v1/sales/orders/ship",
        headers={"X-CSRF-Token": csrf_token},
        json={
            "orders": [
                {"id": str(order_id), "expectedVersion": 1},
                {"id": str(order_id), "expectedVersion": 1},
            ],
            "occurredAt": "2026-11-20T12:00:00Z",
        },
    )
    assert dup_batch.status_code == 422
    assert dup_batch.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert dup_batch.json()["details"]["orderId"] == str(order_id)

    empty_batch = json_client.post(
        "/api/v1/sales/orders/ship",
        headers={"X-CSRF-Token": csrf_token},
        json={"orders": [], "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert empty_batch.status_code == 422


def test_sales_ship_auth_permissions_and_dual_scope_rules(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_a = _seed_store(api_engine, "发货范围店A")
    store_b = _seed_store(api_engine, "发货范围店B")
    wh_dom_a = _seed_warehouse(api_engine, "国内仓A", kind="domestic")
    wh_dom_b = _seed_warehouse(api_engine, "国内仓B", kind="domestic")
    wh_fba = _seed_warehouse(api_engine, "FBA仓A", kind="FBA")
    wh_transit = _ensure_transit_warehouse(api_engine)

    _seed_stock(
        api_engine, warehouse_id=wh_dom_a, internal_sku="SKU-S1", qty=20, amount_minor=200_000
    )
    _seed_stock(
        api_engine, warehouse_id=wh_fba, internal_sku="SKU-FBA", qty=10, amount_minor=500_000
    )

    order_no_wh = _seed_order(
        api_engine,
        store_id=store_a,
        warehouse_id=None,
        fulfillment="Merchant",
        lines=[("SKU-S1", 1)],
    )
    order_transit = _seed_order(
        api_engine,
        store_id=store_a,
        warehouse_id=wh_transit,
        fulfillment="FBM",
        lines=[("SKU-S1", 1)],
    )
    order_fba_wrong_wh = _seed_order(
        api_engine,
        store_id=store_a,
        warehouse_id=wh_dom_a,
        fulfillment="FBA",
        lines=[("SKU-S1", 1)],
    )
    order_fba_ok = _seed_order(
        api_engine, store_id=store_a, warehouse_id=wh_fba, fulfillment="FBA", lines=[("SKU-FBA", 4)]
    )
    order_bad_store = _seed_order(
        api_engine,
        store_id=store_b,
        warehouse_id=wh_dom_a,
        fulfillment="FBM",
        lines=[("SKU-S1", 1)],
    )
    order_bad_wh = _seed_order(
        api_engine,
        store_id=store_a,
        warehouse_id=wh_dom_b,
        fulfillment="FBM",
        lines=[("SKU-S1", 1)],
    )
    order_shipped = _seed_order(
        api_engine,
        store_id=store_a,
        warehouse_id=wh_dom_a,
        status="shipped",
        lines=[("SKU-S1", 1)],
    )
    order_no_lines = _seed_order(api_engine, store_id=store_a, warehouse_id=wh_dom_a, lines=[])

    # 1. 未登录 -> 401
    unauth = json_client.post(
        f"/api/v1/sales/orders/{order_fba_ok}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert unauth.status_code == 401

    # 2. 无 delivery_note:submit 权限 -> 404
    no_perm_user, _ = _create_user_principal(api_engine, role=Role.VIEWER.value)
    _switch_principal(json_client, monkeypatch, no_perm_user)
    assert (
        json_client.post(
            f"/api/v1/sales/orders/{order_fba_ok}/ship",
            json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/sales/orders/{uuid4()}/ship",
            json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
        ).status_code
        == 404
    )

    # 3. 授权用户: 仅授予 store_a + wh_dom_a + wh_fba
    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    operator, _ = _create_user_principal(
        api_engine,
        roles=("store_operator", "warehouse_logistics"),
    )
    _grant_store_and_warehouse(
        api_engine,
        user_id=operator.user_id,
        store_ids=[store_a],
        warehouse_ids=[wh_dom_a, wh_fba],
        granter_id=admin.user_id,
    )
    _switch_principal(json_client, monkeypatch, operator)

    # 不存在订单 -> 404
    missing_id = str(uuid4())
    missing_resp = json_client.post(
        f"/api/v1/sales/orders/{missing_id}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert missing_resp.status_code == 404
    assert missing_resp.json()["details"]["orderId"] == missing_id

    # 缺履约仓 -> 422 WAREHOUSE_REQUIRED
    no_wh_resp = json_client.post(
        f"/api/v1/sales/orders/{order_no_wh}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert no_wh_resp.status_code == 422
    assert no_wh_resp.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert no_wh_resp.json()["details"]["rule"] == "WAREHOUSE_REQUIRED"
    assert no_wh_resp.json()["details"]["orderId"] == str(order_no_wh)

    # 店铺不在范围内(含 warehouse_id=None 的订单) -> 403 DATA_SCOPE_DENIED
    order_no_wh_bad_store = _seed_order(
        api_engine,
        store_id=store_b,
        warehouse_id=None,
        fulfillment="Merchant",
        lines=[("SKU-S1", 1)],
    )
    bad_store_no_wh = json_client.post(
        f"/api/v1/sales/orders/{order_no_wh_bad_store}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert bad_store_no_wh.status_code == 403
    assert bad_store_no_wh.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
    assert bad_store_no_wh.json()["details"]["orderId"] == str(order_no_wh_bad_store)

    # 店铺越权 / 仓库越权 -> 403 DATA_SCOPE_DENIED
    resp_bad_store = json_client.post(
        f"/api/v1/sales/orders/{order_bad_store}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_bad_store.status_code == 403
    assert resp_bad_store.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
    assert resp_bad_store.json()["details"]["orderId"] == str(order_bad_store)

    resp_bad_wh = json_client.post(
        f"/api/v1/sales/orders/{order_bad_wh}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_bad_wh.status_code == 403
    assert resp_bad_wh.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
    assert resp_bad_wh.json()["details"]["orderId"] == str(order_bad_wh)

    # 系统在途仓 -> 422 KIND_TRANSIT_FORBIDDEN (先切换到 admin 以免被 wh_transit 范围拦截)
    _switch_principal(json_client, monkeypatch, admin)
    resp_transit = json_client.post(
        f"/api/v1/sales/orders/{order_transit}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_transit.status_code == 422
    assert resp_transit.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert resp_transit.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"
    assert resp_transit.json()["details"]["orderId"] == str(order_transit)

    _switch_principal(json_client, monkeypatch, operator)
    # FBA 错配非 FBA 仓 -> 422 VALIDATION_FAILED
    resp_fba_wrong = json_client.post(
        f"/api/v1/sales/orders/{order_fba_wrong_wh}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_fba_wrong.status_code == 422
    assert resp_fba_wrong.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert resp_fba_wrong.json()["details"]["orderId"] == str(order_fba_wrong_wh)

    # FBA 匹配 kind=="FBA" 仓 -> 200 并真实扣减 FBA 仓库存
    resp_fba_ok = json_client.post(
        f"/api/v1/sales/orders/{order_fba_ok}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_fba_ok.status_code == 200, resp_fba_ok.text
    assert resp_fba_ok.json()["status"] == "shipped"
    assert resp_fba_ok.json()["version"] == 2
    assert _balance_snapshot(api_engine, wh_fba, "SKU-FBA") == (6, 300_000)

    # 非 pending 状态 -> 409 ILLEGAL_TRANSITION
    resp_shipped = json_client.post(
        f"/api/v1/sales/orders/{order_shipped}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_shipped.status_code == 409
    assert resp_shipped.json()["code"] == ErrorCode.ILLEGAL_TRANSITION
    assert resp_shipped.json()["details"]["orderId"] == str(order_shipped)

    # 版本冲突 -> 409 CONFLICT_VERSION
    order_ver_test = _seed_order(
        api_engine, store_id=store_a, warehouse_id=wh_dom_a, lines=[("SKU-S1", 1)]
    )
    resp_conflict = json_client.post(
        f"/api/v1/sales/orders/{order_ver_test}/ship",
        json={"expectedVersion": 9, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_conflict.status_code == 409
    assert resp_conflict.json()["code"] == ErrorCode.CONFLICT_VERSION
    assert resp_conflict.json()["details"]["orderId"] == str(order_ver_test)

    # 空行订单 -> 422 VALIDATION_FAILED
    resp_empty_lines = json_client.post(
        f"/api/v1/sales/orders/{order_no_lines}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_empty_lines.status_code == 422
    assert resp_empty_lines.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert resp_empty_lines.json()["details"]["orderId"] == str(order_no_lines)

    # 4. 未实现数据范围维度 (purchaseOrder) -> 403 SCOPE_DIMENSION_UNIMPLEMENTED
    unimpl_user, _ = _create_user_principal(
        api_engine,
        role="purchaser",
        permissions=(("delivery_note:submit", "allow"),),
    )
    _switch_principal(json_client, monkeypatch, unimpl_user)
    resp_unimpl = json_client.post(
        f"/api/v1/sales/orders/{order_ver_test}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-20T12:00:00Z"},
    )
    assert resp_unimpl.status_code == 403
    assert resp_unimpl.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
    assert resp_unimpl.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"


def test_sales_ship_moving_average_and_negative_stock(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "移动加权测试店")
    wh_id = _seed_warehouse(api_engine, "移动加权测试仓")
    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    _switch_principal(json_client, monkeypatch, admin)

    # 结存 3 件总金额 10_000 (1.0000 元), 发货 2 件按 A-5.1 round_half_up(10000 * 2 / 3) = 6_667
    _seed_stock(api_engine, warehouse_id=wh_id, internal_sku="SKU-MA", qty=3, amount_minor=10_000)
    order_ok = _seed_order(api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-MA", 2)])
    occurred_str = "2026-11-21T18:30:00+08:00"
    resp = json_client.post(
        f"/api/v1/sales/orders/{order_ok}/ship",
        json={"expectedVersion": 1, "occurredAt": occurred_str},
    )
    assert resp.status_code == 200, resp.text
    assert _balance_snapshot(api_engine, wh_id, "SKU-MA") == (1, 3_333)

    with Session(api_engine) as fresh:
        mv = fresh.scalar(
            select(StockMovement).where(
                StockMovement.source_type == "sales_order_ship",
                StockMovement.source_id == order_ok,
            )
        )
        assert mv is not None
        assert mv.qty_delta == -2
        assert to_amount_minor(mv.value_delta_minor) == -6_667
        assert mv.balance_qty == 1
        assert to_amount_minor(mv.balance_value_minor) == 3_333
        assert mv.posted_at.astimezone(UTC) == datetime(2026, 11, 21, 10, 30, tzinfo=UTC)

        order_row = fresh.get(SalesOrder, order_ok)
        assert order_row is not None
        assert order_row.status == "shipped"
        assert order_row.version == 2
        assert order_row.shipped_at is not None
        assert order_row.shipped_at.astimezone(UTC) == datetime(2026, 11, 21, 10, 30, tzinfo=UTC)

        ev = fresh.scalar(
            select(EntityEvent).where(
                EntityEvent.event_type == "sales.order.shipped",
                EntityEvent.entity_type == "SalesOrder",
                EntityEvent.entity_id == str(order_ok),
            )
        )
        assert ev is not None

    # 负库存拒绝: 剩余 1 件尝试发货 2 件 -> 422 NEGATIVE_STOCK_DENIED 且库存/流水/订单不变
    order_neg = _seed_order(
        api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-MA", 2)]
    )
    mv_count_before = Session(api_engine).scalar(select(func.count()).select_from(StockMovement))
    neg_resp = json_client.post(
        f"/api/v1/sales/orders/{order_neg}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-21T11:00:00Z"},
    )
    assert neg_resp.status_code == 422
    assert neg_resp.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert neg_resp.json()["details"]["rule"] == "NEGATIVE_STOCK_DENIED"
    assert neg_resp.json()["details"]["orderId"] == str(order_neg)

    assert _balance_snapshot(api_engine, wh_id, "SKU-MA") == (1, 3_333)
    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(StockMovement)) == mv_count_before
        neg_row = fresh.get(SalesOrder, order_neg)
        assert neg_row is not None and neg_row.status == "pending" and neg_row.version == 1


def test_sales_ship_batch_atomic_rollback(json_client: TestClient, api_engine, monkeypatch) -> None:
    store_a = _seed_store(api_engine, "批量回滚测试店A")
    store_b = _seed_store(api_engine, "批量回滚测试店B")
    wh_a = _seed_warehouse(api_engine, "批量回滚仓A")

    _seed_stock(api_engine, warehouse_id=wh_a, internal_sku="SKU-B1", qty=5, amount_minor=500_000)
    _seed_stock(api_engine, warehouse_id=wh_a, internal_sku="SKU-B2", qty=2, amount_minor=200_000)

    order1 = _seed_order(api_engine, store_id=store_a, warehouse_id=wh_a, lines=[("SKU-B1", 2)])
    order2_ver_bad = _seed_order(
        api_engine, store_id=store_a, warehouse_id=wh_a, version=2, lines=[("SKU-B2", 1)]
    )
    order2_scope_bad = _seed_order(
        api_engine, store_id=store_b, warehouse_id=wh_a, lines=[("SKU-B2", 1)]
    )
    order2_no_wh = _seed_order(
        api_engine,
        store_id=store_a,
        warehouse_id=None,
        fulfillment="Merchant",
        lines=[("SKU-B2", 1)],
    )
    order2_no_stock = _seed_order(
        api_engine, store_id=store_a, warehouse_id=wh_a, lines=[("SKU-B2", 10)]
    )
    order2_ok = _seed_order(api_engine, store_id=store_a, warehouse_id=wh_a, lines=[("SKU-B2", 1)])

    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    operator, _ = _create_user_principal(
        api_engine,
        roles=("store_operator", "warehouse_logistics"),
    )
    _grant_store_and_warehouse(
        api_engine,
        user_id=operator.user_id,
        store_ids=[store_a],
        warehouse_ids=[wh_a],
        granter_id=admin.user_id,
    )
    _switch_principal(json_client, monkeypatch, operator)

    def _assert_order1_unchanged() -> None:
        assert _balance_snapshot(api_engine, wh_a, "SKU-B1") == (5, 500_000)
        assert _balance_snapshot(api_engine, wh_a, "SKU-B2") == (2, 200_000)
        with Session(api_engine) as fresh:
            row1 = fresh.get(SalesOrder, order1)
            assert row1 is not None and row1.status == "pending" and row1.version == 1

    # 1. 第 2 笔版本冲突 (409) -> 整批回滚
    r1 = json_client.post(
        "/api/v1/sales/orders/ship",
        json={
            "orders": [
                {"id": str(order1), "expectedVersion": 1},
                {"id": str(order2_ver_bad), "expectedVersion": 1},
            ],
            "occurredAt": "2026-11-22T10:00:00Z",
        },
    )
    assert r1.status_code == 409
    assert r1.json()["code"] == ErrorCode.CONFLICT_VERSION
    assert r1.json()["details"]["orderId"] == str(order2_ver_bad)
    _assert_order1_unchanged()

    # 2. 第 2 笔越权 (403) -> 整批回滚
    r2 = json_client.post(
        "/api/v1/sales/orders/ship",
        json={
            "orders": [
                {"id": str(order1), "expectedVersion": 1},
                {"id": str(order2_scope_bad), "expectedVersion": 1},
            ],
            "occurredAt": "2026-11-22T10:00:00Z",
        },
    )
    assert r2.status_code == 403
    assert r2.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
    assert r2.json()["details"]["orderId"] == str(order2_scope_bad)
    _assert_order1_unchanged()

    # 3. 第 2 笔缺履约仓 (422) -> 整批回滚
    r3 = json_client.post(
        "/api/v1/sales/orders/ship",
        json={
            "orders": [
                {"id": str(order1), "expectedVersion": 1},
                {"id": str(order2_no_wh), "expectedVersion": 1},
            ],
            "occurredAt": "2026-11-22T10:00:00Z",
        },
    )
    assert r3.status_code == 422
    assert r3.json()["details"]["rule"] == "WAREHOUSE_REQUIRED"
    assert r3.json()["details"]["orderId"] == str(order2_no_wh)
    _assert_order1_unchanged()

    # 4. 第 2 笔库存不足 (422) -> 第 1 笔库存与状态完整回滚
    r4 = json_client.post(
        "/api/v1/sales/orders/ship",
        json={
            "orders": [
                {"id": str(order1), "expectedVersion": 1},
                {"id": str(order2_no_stock), "expectedVersion": 1},
            ],
            "occurredAt": "2026-11-22T10:00:00Z",
        },
    )
    assert r4.status_code == 422
    assert r4.json()["details"]["rule"] == "NEGATIVE_STOCK_DENIED"
    assert r4.json()["details"]["orderId"] == str(order2_no_stock)
    _assert_order1_unchanged()

    # 5. 两笔均合法 -> 整批发货成功, 写齐版本、审计与事件
    r_ok = json_client.post(
        "/api/v1/sales/orders/ship",
        headers={"X-Request-ID": "req-batch-ok"},
        json={
            "orders": [
                {"id": str(order1), "expectedVersion": 1},
                {"id": str(order2_ok), "expectedVersion": 1},
            ],
            "occurredAt": "2026-11-22T10:00:00Z",
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["status"] == "shipped"
    assert r_ok.json()["shippedOrderIds"] == [str(order1), str(order2_ok)]
    assert _balance_snapshot(api_engine, wh_a, "SKU-B1") == (3, 300_000)
    assert _balance_snapshot(api_engine, wh_a, "SKU-B2") == (1, 100_000)

    with Session(api_engine) as fresh:
        for oid in (order1, order2_ok):
            row = fresh.get(SalesOrder, oid)
            assert row is not None and row.status == "shipped" and row.version == 2
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(EntityVersion)
                    .where(
                        EntityVersion.entity_type == "SalesOrder",
                        EntityVersion.entity_id == str(oid),
                    )
                )
                == 2
            )
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(EntityEvent)
                    .where(
                        EntityEvent.entity_type == "SalesOrder",
                        EntityEvent.entity_id == str(oid),
                        EntityEvent.event_type == "sales.order.shipped",
                    )
                )
                == 1
            )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.action == "SalesOrder.ship",
                    AuditLog.request_id == "req-batch-ok",
                )
            )
            == 2
        )


def test_sales_ship_ai_high_risk_approval_and_version_conflict(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "AI审批发货测试店")
    wh_id = _seed_warehouse(api_engine, "AI审批发货测试仓")
    _seed_stock(
        api_engine, warehouse_id=wh_id, internal_sku="SKU-AI", qty=10, amount_minor=1_000_000
    )

    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    approver, _ = _create_user_principal(
        api_engine,
        role=Role.FINANCE.value,
        permissions=(("approval:approve", "allow"),),
    )
    human_op, _ = _create_user_principal(
        api_engine,
        roles=("store_operator", "warehouse_logistics"),
    )
    _grant_store_and_warehouse(
        api_engine,
        user_id=human_op.user_id,
        store_ids=[store_id],
        warehouse_ids=[wh_id],
        granter_id=admin.user_id,
    )
    agent = Principal(
        user_id=human_op.user_id,
        roles=human_op.roles,
        actor_type=ActorType.AGENT,
        agent_id="sales-ship-agent",
        on_behalf_of=human_op.user_id,
        delegation_id="dlg-ship-ai",
        channel="mcp",
    )

    with Session(api_engine) as session, session.begin():
        session.add(
            WorkflowRule(
                approval_type="salesorder",
                version=1,
                steps_json=[{"kind": "role", "role": "finance"}],
                enabled=True,
                updated_by=admin.user_id,
                updated_at=datetime.now(UTC),
            )
        )

    order_single = _seed_order(
        api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-AI", 3)]
    )
    order_b1 = _seed_order(api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-AI", 2)])
    order_b2 = _seed_order(api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-AI", 2)])
    order_stale1 = _seed_order(
        api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-AI", 1)]
    )
    order_stale2 = _seed_order(
        api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-AI", 1)]
    )

    # 1. AI 单笔提交 -> 进待审, 审批前状态与库存不变
    _switch_principal(json_client, monkeypatch, agent)
    single_sub = json_client.post(
        f"/api/v1/sales/orders/{order_single}/ship",
        headers={"Idempotency-Key": "ai-ship-single-1", "X-Request-ID": "req-ai-single-1"},
        json={"expectedVersion": 1, "occurredAt": "2026-11-23T10:00:00Z"},
    )
    assert single_sub.status_code == 200, single_sub.text
    assert single_sub.json()["applied"] is False
    assert single_sub.json()["status"] == "pending"
    single_approval_id = single_sub.json()["approvalId"]

    assert _balance_snapshot(api_engine, wh_id, "SKU-AI") == (10, 1_000_000)
    with Session(api_engine) as fresh:
        row_s = fresh.get(SalesOrder, order_single)
        assert row_s is not None and row_s.status == "pending" and row_s.version == 1

    # 审批人批准单笔 -> 生效、扣库、发事件
    _switch_principal(json_client, monkeypatch, approver)
    dec_single = json_client.post(
        f"/api/v1/approvals/{single_approval_id}/decide",
        headers={"X-Request-ID": "req-ap-single-1"},
        json={"decision": "approve", "comment": "单笔准予发货"},
    )
    assert dec_single.status_code == 200, dec_single.text
    assert dec_single.json()["status"] == "approved"
    assert _balance_snapshot(api_engine, wh_id, "SKU-AI") == (7, 700_000)

    # 2. AI 批量提交 -> 进待审, 审批前整批订单均 pending 且库存未扣
    _switch_principal(json_client, monkeypatch, agent)
    batch_sub = json_client.post(
        "/api/v1/sales/orders/ship",
        headers={"Idempotency-Key": "ai-ship-batch-1", "X-Request-ID": "req-ai-batch-1"},
        json={
            "orders": [
                {"id": str(order_b1), "expectedVersion": 1},
                {"id": str(order_b2), "expectedVersion": 1},
            ],
            "occurredAt": "2026-11-23T11:00:00Z",
        },
    )
    assert batch_sub.status_code == 200, batch_sub.text
    assert batch_sub.json()["applied"] is False
    assert batch_sub.json()["status"] == "pending"
    batch_approval_id = batch_sub.json()["approvalId"]

    assert _balance_snapshot(api_engine, wh_id, "SKU-AI") == (7, 700_000)
    with Session(api_engine) as fresh:
        for oid in (order_b1, order_b2):
            r = fresh.get(SalesOrder, oid)
            assert r is not None and r.status == "pending" and r.version == 1

    # 审批人批准批量 -> 2 笔全部生效、扣库、发事件、写审计
    _switch_principal(json_client, monkeypatch, approver)
    dec_batch = json_client.post(
        f"/api/v1/approvals/{batch_approval_id}/decide",
        headers={"X-Request-ID": "req-ap-batch-1"},
        json={"decision": "approve", "comment": "批量准予发货"},
    )
    assert dec_batch.status_code == 200, dec_batch.text
    assert dec_batch.json()["status"] == "approved"
    assert _balance_snapshot(api_engine, wh_id, "SKU-AI") == (3, 300_000)

    with Session(api_engine) as fresh:
        for oid in (order_single, order_b1, order_b2):
            r = fresh.get(SalesOrder, oid)
            assert r is not None and r.status == "shipped" and r.version == 2
            ev = fresh.scalar(
                select(EntityEvent).where(
                    EntityEvent.event_type == "sales.order.shipped",
                    EntityEvent.entity_type == "SalesOrder",
                    EntityEvent.entity_id == str(oid),
                )
            )
            assert ev is not None

    # 3. 审批前第 2 笔被并发改版 -> decide 报 409 CONFLICT_VERSION 且第 1 笔/库存/审批单全部回滚
    _switch_principal(json_client, monkeypatch, agent)
    stale_sub = json_client.post(
        "/api/v1/sales/orders/ship",
        headers={"Idempotency-Key": "ai-ship-stale-1"},
        json={
            "orders": [
                {"id": str(order_stale1), "expectedVersion": 1},
                {"id": str(order_stale2), "expectedVersion": 1},
            ],
            "occurredAt": "2026-11-23T12:00:00Z",
        },
    )
    assert stale_sub.status_code == 200
    stale_approval_id = stale_sub.json()["approvalId"]

    with Session(api_engine) as session, session.begin():
        row_s2 = session.get(SalesOrder, order_stale2)
        assert row_s2 is not None
        row_s2.version = 99

    _switch_principal(json_client, monkeypatch, approver)
    stale_decide = json_client.post(
        f"/api/v1/approvals/{stale_approval_id}/decide",
        json={"decision": "approve", "comment": "第2笔版本已漂移"},
    )
    assert stale_decide.status_code == 409
    assert stale_decide.json()["code"] == ErrorCode.CONFLICT_VERSION
    assert stale_decide.json()["details"]["orderId"] == str(order_stale2)

    assert _balance_snapshot(api_engine, wh_id, "SKU-AI") == (3, 300_000)
    with Session(api_engine) as fresh:
        r_s1 = fresh.get(SalesOrder, order_stale1)
        assert r_s1 is not None and r_s1.status == "pending" and r_s1.version == 1
        ap = fresh.get(Approval, UUID(stale_approval_id))
        assert ap is not None and ap.state == "pending"


def test_sales_ship_idempotency_isolation_conflict_revoke_and_fresh_session(
    api_database: str, monkeypatch
) -> None:
    app = create_app(api_database)
    api_engine = app.state.database_engine
    try:
        store_id = _seed_store(api_engine, "幂等隔离测试店")
        wh_id = _seed_warehouse(api_engine, "幂等隔离测试仓")
        _seed_stock(
            api_engine, warehouse_id=wh_id, internal_sku="SKU-IDEM", qty=20, amount_minor=200_000
        )

        order_a = _seed_order(
            api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-IDEM", 2)]
        )
        order_b = _seed_order(
            api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-IDEM", 3)]
        )
        order_batch_1 = _seed_order(
            api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-IDEM", 2)]
        )
        order_batch_2 = _seed_order(
            api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-IDEM", 1)]
        )

        admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
        user_a, _ = _create_user_principal(
            api_engine,
            roles=("store_operator", "warehouse_logistics"),
        )
        user_b, _ = _create_user_principal(
            api_engine,
            roles=("store_operator", "warehouse_logistics"),
        )
        _grant_store_and_warehouse(
            api_engine,
            user_id=user_a.user_id,
            store_ids=[store_id],
            warehouse_ids=[wh_id],
            granter_id=admin.user_id,
        )
        _grant_store_and_warehouse(
            api_engine,
            user_id=user_b.user_id,
            store_ids=[store_id],
            warehouse_ids=[wh_id],
            granter_id=admin.user_id,
        )

        # 测试真人直接发货幂等 + AI 代表身份隔离
        agent_a = Principal(
            user_id=user_a.user_id,
            roles=user_a.roles,
            actor_type=ActorType.AGENT,
            agent_id="ship-agent-a",
            on_behalf_of=user_a.user_id,
            channel="mcp",
        )
        req_id = f"req-ship-{uuid4().hex[:8]}"
        body_a = {"expectedVersion": 1, "occurredAt": "2026-11-24T10:00:00Z"}

        with TestClient(app) as client:
            # 1. 同人(user_a)同键同体回放
            _switch_principal(client, monkeypatch, user_a)
            first = client.post(
                f"/api/v1/sales/orders/{order_a}/ship",
                headers={"Idempotency-Key": "ship-idem-1", "X-Request-ID": req_id},
                json=body_a,
            )
            assert first.status_code == 200, first.text
            assert first.json()["status"] == "shipped"
            replay = client.post(
                f"/api/v1/sales/orders/{order_a}/ship",
                headers={"Idempotency-Key": "ship-idem-1"},
                json=body_a,
            )
            assert replay.status_code == 200
            assert replay.json() == first.json()

            # 2. 同人同键不同体 -> 409 冲突
            mismatch = client.post(
                f"/api/v1/sales/orders/{order_a}/ship",
                headers={"Idempotency-Key": "ship-idem-1"},
                json={"expectedVersion": 1, "occurredAt": "2026-11-24T11:00:00Z"},
            )
            assert mismatch.status_code == 409
            assert mismatch.json()["code"] in {
                ErrorCode.IDEMPOTENCY_CONFLICT,
                ErrorCode.IDEMPOTENCY_REPLAY_MISMATCH,
            }

            # 3. 他人(user_b)同键各自独立执行
            _switch_principal(client, monkeypatch, user_b)
            other = client.post(
                f"/api/v1/sales/orders/{order_b}/ship",
                headers={"Idempotency-Key": "ship-idem-1", "X-Request-ID": "req-ship-b"},
                json=body_a,
            )
            assert other.status_code == 200, other.text
            assert other.json()["id"] == str(order_b)
            assert other.json()["id"] != first.json()["id"]

            # 4. 保留权限点但收回数据范围 -> 相同键回放拒绝 403 DATA_SCOPE_DENIED
            with Session(api_engine) as session, session.begin():
                for sg in session.scalars(
                    select(UserStoreGrant).where(UserStoreGrant.user_id == user_a.user_id)
                ):
                    session.delete(sg)
            _switch_principal(client, monkeypatch, user_a)
            revoked_store = client.post(
                f"/api/v1/sales/orders/{order_a}/ship",
                headers={"Idempotency-Key": "ship-idem-1"},
                json=body_a,
            )
            assert revoked_store.status_code == 403
            assert revoked_store.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
            assert revoked_store.json()["details"]["orderId"] == str(order_a)

            # 恢复店铺范围、收回仓库范围 -> 相同 Idempotency-Key 回放仍拒绝 403 DATA_SCOPE_DENIED
            _grant_store_and_warehouse(
                api_engine,
                user_id=user_a.user_id,
                store_ids=[store_id],
                warehouse_ids=[],
                granter_id=admin.user_id,
            )
            with Session(api_engine) as session, session.begin():
                for wg in session.scalars(
                    select(UserWarehouseGrant).where(UserWarehouseGrant.user_id == user_a.user_id)
                ):
                    session.delete(wg)
            revoked_wh = client.post(
                f"/api/v1/sales/orders/{order_a}/ship",
                headers={"Idempotency-Key": "ship-idem-1"},
                json=body_a,
            )
            assert revoked_wh.status_code == 403
            assert revoked_wh.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
            assert revoked_wh.json()["details"]["orderId"] == str(order_a)

            # 恢复仓库范围后继续测试撤权回放 404
            _grant_store_and_warehouse(
                api_engine,
                user_id=user_a.user_id,
                store_ids=[],
                warehouse_ids=[wh_id],
                granter_id=admin.user_id,
            )

            # 5. 撤销操作权限点后同键回放 -> 404
            with Session(api_engine) as session, session.begin():
                session.add(
                    IamPermissionOverride(
                        user_id=user_a.user_id,
                        permission="delivery_note:submit",
                        effect="deny",
                        reason="revoke for replay check",
                        created_by=admin.user_id,
                        created_at=datetime.now(UTC),
                    )
                )
            _switch_principal(client, monkeypatch, user_a)
            revoked = client.post(
                f"/api/v1/sales/orders/{order_a}/ship",
                headers={"Idempotency-Key": "ship-idem-1"},
                json=body_a,
            )
            assert revoked.status_code == 404

            # 6. 恢复权限后测试批量接口同键同体回放、同键不同体 409 与范围撤权回放 403
            with Session(api_engine) as session, session.begin():
                overrides = list(
                    session.scalars(
                        select(IamPermissionOverride).where(
                            IamPermissionOverride.user_id == user_a.user_id,
                            IamPermissionOverride.permission == "delivery_note:submit",
                        )
                    )
                )
                for ov in overrides:
                    session.delete(ov)

            batch_body = {
                "orders": [
                    {"id": str(order_batch_1), "expectedVersion": 1},
                    {"id": str(order_batch_2), "expectedVersion": 1},
                ],
                "occurredAt": "2026-11-24T12:00:00Z",
            }
            batch_first = client.post(
                "/api/v1/sales/orders/ship",
                headers={"Idempotency-Key": "ship-batch-idem-1", "X-Request-ID": "req-ship-batch"},
                json=batch_body,
            )
            assert batch_first.status_code == 200, batch_first.text
            assert batch_first.json()["status"] == "shipped"
            assert batch_first.json()["shippedOrderIds"] == [
                str(order_batch_1),
                str(order_batch_2),
            ]
            batch_replay = client.post(
                "/api/v1/sales/orders/ship",
                headers={"Idempotency-Key": "ship-batch-idem-1"},
                json=batch_body,
            )
            assert batch_replay.status_code == 200
            assert batch_replay.json() == batch_first.json()

            batch_mismatch = client.post(
                "/api/v1/sales/orders/ship",
                headers={"Idempotency-Key": "ship-batch-idem-1"},
                json={
                    "orders": [
                        {"id": str(order_batch_1), "expectedVersion": 1},
                        {"id": str(order_batch_2), "expectedVersion": 1},
                    ],
                    "occurredAt": "2026-11-24T13:00:00Z",
                },
            )
            assert batch_mismatch.status_code == 409
            assert batch_mismatch.json()["code"] in {
                ErrorCode.IDEMPOTENCY_CONFLICT,
                ErrorCode.IDEMPOTENCY_REPLAY_MISMATCH,
            }

            with Session(api_engine) as session, session.begin():
                for wg in session.scalars(
                    select(UserWarehouseGrant).where(UserWarehouseGrant.user_id == user_a.user_id)
                ):
                    session.delete(wg)
            batch_revoked_scope = client.post(
                "/api/v1/sales/orders/ship",
                headers={"Idempotency-Key": "ship-batch-idem-1"},
                json=batch_body,
            )
            assert batch_revoked_scope.status_code == 403
            assert batch_revoked_scope.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
            assert batch_revoked_scope.json()["details"]["orderId"] == str(order_batch_1)

            _grant_store_and_warehouse(
                api_engine,
                user_id=user_a.user_id,
                store_ids=[],
                warehouse_ids=[wh_id],
                granter_id=admin.user_id,
            )

            # AI 提交审批时的 AuditLog (actor_type / on_behalf_of / request_id)
            _switch_principal(client, monkeypatch, agent_a)
            order_c = _seed_order(
                api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-IDEM", 1)]
            )
            ai_req_id = f"req-ai-ship-{uuid4().hex[:8]}"
            ai_resp = client.post(
                f"/api/v1/sales/orders/{order_c}/ship",
                headers={"Idempotency-Key": "ship-idem-ai", "X-Request-ID": ai_req_id},
                json=body_a,
            )
            assert ai_resp.status_code == 200, ai_resp.text
            assert ai_resp.json()["applied"] is False
            assert ai_resp.json()["status"] == "awaiting_initiator"

        # 7. 全新 Session 校验 AuditLog 与 StockMovement
        with Session(api_engine) as fresh:
            human_audit = fresh.get(AuditLog, UUID(first.json()["auditLogId"]))
            assert human_audit is not None
            assert human_audit.action == "SalesOrder.ship"
            assert human_audit.actor_type == "human"
            assert human_audit.request_id == req_id

            ai_audit = fresh.scalar(
                select(AuditLog).where(
                    AuditLog.action == "SalesOrder.ship",
                    AuditLog.request_id == ai_req_id,
                )
            )
            assert ai_audit is not None
            assert ai_audit.actor_type == "agent"
            assert ai_audit.on_behalf_of == str(user_a.user_id)
            assert ai_audit.request_id == ai_req_id

            mv_a = fresh.scalar(
                select(StockMovement).where(
                    StockMovement.source_type == "sales_order_ship",
                    StockMovement.source_id == order_a,
                )
            )
            assert mv_a is not None
            assert mv_a.qty_delta == -2
            assert _balance_snapshot(api_engine, wh_id, "SKU-IDEM") == (12, 120_000)
    finally:
        api_engine.dispose()
