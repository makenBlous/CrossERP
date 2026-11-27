"""P2-01-return: 销售退货登记(medium/可撤销)、退货处置(high/按原出库成本)与范围回放测试."""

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
from crosserp.api.routers.sales_returns import (
    get_sales_returns,
    post_sales_orders_by_id_returns,
    post_sales_returns_by_id_dispose,
)
from crosserp.auth.roles import Role
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    Approval,
    AuditLog,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    SalesReturnLine,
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
    resolved_no = f"ORD-RET-{uuid4().hex[:8]}" if order_no is None else order_no
    resolved_lines = [("SKU-RET-1", 4)] if lines is None else lines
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
                shipped_at=now if status in {"shipped", "partially_refunded"} else None,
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
                    unit_price_amount=Decimal("25.0000"),
                    currency="USD",
                )
            )
    return order_id


def _seed_return(
    engine: Any,
    *,
    order_id: UUID,
    store_id: UUID,
    warehouse_id: UUID | None = None,
    status: str = "received",
    disposition: str | None = None,
    lines: list[tuple[str, int]] | None = None,
    created_at: datetime | None = None,
) -> UUID:
    now = created_at or datetime(2026, 11, 22, 10, 0, tzinfo=UTC)
    return_id = uuid4()
    resolved_lines = [("SKU-RET-1", 2)] if lines is None else lines
    with Session(engine) as session, session.begin():
        session.add(
            SalesReturn(
                id=return_id,
                order_id=order_id,
                store_id=store_id,
                warehouse_id=warehouse_id,
                status=status,
                disposition=disposition,
                disposed_at=now if status == "disposed" else None,
                version=1,
                created_by=None,
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()
        for idx, (sku, qty) in enumerate(resolved_lines, start=1):
            session.add(
                SalesReturnLine(
                    id=uuid4(),
                    return_id=return_id,
                    line_no=idx,
                    internal_sku=sku,
                    qty=qty,
                )
            )
    return return_id


def _create_user_principal(
    engine: Any,
    *,
    role: str = Role.ADMIN.value,
    roles: tuple[str, ...] = (),
    permissions: tuple[tuple[str, str], ...] = (),
    agent: bool = False,
) -> tuple[Principal, str]:
    username = f"ret-{uuid4().hex[:10]}"
    password = "Return-test-password-123"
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
                    reason="return test",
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
                agent_id="return-agent",
                on_behalf_of=user_id,
                delegation_id="dlg-ret-1",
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


def _balance_snapshot(engine: Any, warehouse_id: UUID, internal_sku: str) -> tuple[int, int] | None:
    with Session(engine) as session:
        bal = session.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == warehouse_id,
                StockBalance.internal_sku == internal_sku,
                StockBalance.batch_key == "",
            )
        )
        if bal is None:
            return None
        return bal.on_hand, to_amount_minor(bal.balance_amount_minor)


def test_sales_return_openapi_metadata_csrf_and_input_guards(
    json_client: TestClient, api_engine
) -> None:
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    generated = json_client.app.openapi()["paths"]
    targets = (
        (
            "get",
            "/api/v1/sales/returns",
            get_sales_returns,
            "SalesReturn",
            "SalesReturn.list",
            "sales_order:read",
            "none",
            "none",
        ),
        (
            "post",
            "/api/v1/sales/orders/{id}/returns",
            post_sales_orders_by_id_returns,
            "SalesOrder",
            "SalesOrder.returns",
            "sales_order:write",
            "medium",
            "dispatcher",
        ),
        (
            "post",
            "/api/v1/sales/returns/{id}/dispose",
            post_sales_returns_by_id_dispose,
            "SalesReturn",
            "SalesReturn.dispose",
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

    store_id = _seed_store(api_engine, "退货CSRF测试店")
    wh_id = _seed_warehouse(api_engine, "退货CSRF测试仓")
    order_id = _seed_order(api_engine, store_id=store_id, warehouse_id=wh_id, status="shipped")
    ret_id = _seed_return(api_engine, order_id=order_id, store_id=store_id)
    _, username = _create_user_principal(api_engine, role=Role.ADMIN.value)
    login = json_client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": "Return-test-password-123"},
    )
    assert login.status_code == 200
    csrf_token = str(login.json()["csrfToken"])

    # Cookie 登录缺 CSRF / 错误 CSRF -> 403 CSRF_INVALID
    assert (
        json_client.post(
            f"/api/v1/sales/orders/{order_id}/returns",
            json={"expectedVersion": 1, "lines": [{"internalSku": "SKU-RET-1", "qty": 1}]},
        ).json()["code"]
        == ErrorCode.CSRF_INVALID
    )
    bad_csrf = json_client.post(
        f"/api/v1/sales/returns/{ret_id}/dispose",
        headers={"X-CSRF-Token": "bad-csrf"},
        json={
            "expectedVersion": 1,
            "disposition": "scrap",
            "occurredAt": "2026-11-24T10:00:00Z",
        },
    )
    assert bad_csrf.status_code == 403
    assert bad_csrf.json()["code"] == ErrorCode.CSRF_INVALID

    # extra="forbid" & occurredAt 时区/数字校验
    extra_create = json_client.post(
        f"/api/v1/sales/orders/{order_id}/returns",
        headers={"X-CSRF-Token": csrf_token},
        json={
            "expectedVersion": 1,
            "lines": [{"internalSku": "SKU-RET-1", "qty": 1}],
            "extraProp": 123,
        },
    )
    assert extra_create.status_code == 422

    extra_dispose = json_client.post(
        f"/api/v1/sales/returns/{ret_id}/dispose",
        headers={"X-CSRF-Token": csrf_token},
        json={
            "expectedVersion": 1,
            "disposition": "scrap",
            "occurredAt": "2026-11-24T10:00:00Z",
            "extraProp": True,
        },
    )
    assert extra_dispose.status_code == 422

    for bad_occurred_at in ("2026-11-24T10:00:00", 1732442400):
        bad_ts = json_client.post(
            f"/api/v1/sales/returns/{ret_id}/dispose",
            headers={"X-CSRF-Token": csrf_token},
            json={
                "expectedVersion": 1,
                "disposition": "scrap",
                "occurredAt": bad_occurred_at,
            },
        )
        assert bad_ts.status_code == 422, bad_occurred_at


def test_sales_return_auth_permission_and_not_found(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    missing_id = uuid4()
    create_body = {"expectedVersion": 1, "lines": [{"internalSku": "SKU-1", "qty": 1}]}
    dispose_body = {
        "expectedVersion": 1,
        "disposition": "scrap",
        "occurredAt": "2026-11-24T10:00:00Z",
    }

    # 1. 未登录 401
    assert json_client.get("/api/v1/sales/returns").status_code == 401
    assert (
        json_client.post(f"/api/v1/sales/orders/{missing_id}/returns", json=create_body).status_code
        == 401
    )
    assert (
        json_client.post(
            f"/api/v1/sales/returns/{missing_id}/dispose", json=dispose_body
        ).status_code
        == 401
    )

    # 2. 无权限 -> 404 FORBIDDEN
    no_perm, _ = _create_user_principal(
        api_engine,
        role=Role.ADMIN.value,
        permissions=(
            ("sales_order:read", "deny"),
            ("sales_order:write", "deny"),
            ("delivery_note:submit", "deny"),
        ),
    )
    _switch_principal(json_client, monkeypatch, no_perm)
    for method, path, kwargs in (
        ("get", "/api/v1/sales/returns", {}),
        ("post", f"/api/v1/sales/orders/{missing_id}/returns", {"json": create_body}),
        ("post", f"/api/v1/sales/returns/{missing_id}/dispose", {"json": dispose_body}),
    ):
        resp = getattr(json_client, method)(path, **kwargs)
        assert resp.status_code == 404, (method, path)
        assert resp.json()["code"] == ErrorCode.FORBIDDEN

    # 3. 有权但资源不存在 / 非法 UUID -> 404 NOT_FOUND
    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    _switch_principal(json_client, monkeypatch, admin)
    for raw_id in (str(missing_id), "not-a-uuid"):
        r_create = json_client.post(f"/api/v1/sales/orders/{raw_id}/returns", json=create_body)
        assert r_create.status_code == 404
        assert r_create.json()["code"] == ErrorCode.NOT_FOUND

        r_disp = json_client.post(f"/api/v1/sales/returns/{raw_id}/dispose", json=dispose_body)
        assert r_disp.status_code == 404
        assert r_disp.json()["code"] == ErrorCode.NOT_FOUND


def test_sales_return_dual_scope_list_rules_and_warehouse_checks(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_ok = _seed_store(api_engine, "退货允许店")
    store_bad = _seed_store(api_engine, "退货禁止店")
    wh_ok = _seed_warehouse(api_engine, "退货允许仓")
    wh_bad = _seed_warehouse(api_engine, "退货禁止仓")
    transit_wh = _ensure_transit_warehouse(api_engine)

    ord_ok_none = _seed_order(
        api_engine,
        store_id=store_ok,
        warehouse_id=None,
        status="shipped",
        order_no="ORD-RET-NONE",
        lines=[("SKU-A", 5)],
    )
    ord_ok_wh = _seed_order(
        api_engine,
        store_id=store_ok,
        warehouse_id=wh_ok,
        status="shipped",
        order_no="ORD-RET-WH-OK",
        lines=[("SKU-B", 5)],
    )
    ord_wh_bad = _seed_order(
        api_engine,
        store_id=store_ok,
        warehouse_id=wh_bad,
        status="shipped",
        order_no="ORD-RET-WH-BAD",
        lines=[("SKU-C", 5)],
    )
    ord_store_bad = _seed_order(
        api_engine,
        store_id=store_bad,
        warehouse_id=wh_ok,
        status="shipped",
        order_no="ORD-RET-STORE-BAD",
        lines=[("SKU-D", 5)],
    )

    ret_none_wh = _seed_return(
        api_engine,
        order_id=ord_ok_none,
        store_id=store_ok,
        warehouse_id=None,
        lines=[("SKU-A", 2)],
        created_at=datetime(2026, 11, 22, 8, 0, tzinfo=UTC),
    )
    ret_both_ok = _seed_return(
        api_engine,
        order_id=ord_ok_wh,
        store_id=store_ok,
        warehouse_id=wh_ok,
        status="disposed",
        disposition="restock",
        lines=[("SKU-B", 1)],
        created_at=datetime(2026, 11, 22, 9, 0, tzinfo=UTC),
    )
    ret_wh_bad = _seed_return(
        api_engine,
        order_id=ord_wh_bad,
        store_id=store_ok,
        warehouse_id=wh_bad,
        lines=[("SKU-C", 1)],
    )
    ret_store_bad = _seed_return(
        api_engine,
        order_id=ord_store_bad,
        store_id=store_bad,
        warehouse_id=wh_ok,
        lines=[("SKU-D", 1)],
    )
    ret_order_wh_bad = _seed_return(
        api_engine,
        order_id=ord_wh_bad,
        store_id=store_ok,
        warehouse_id=None,
        lines=[("SKU-C", 1)],
    )

    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    operator, _ = _create_user_principal(
        api_engine,
        roles=("store_operator", "warehouse_logistics"),
        permissions=(("sales_order:write", "allow"), ("delivery_note:submit", "allow")),
    )
    _grant_store_and_warehouse(
        api_engine,
        user_id=operator.user_id,
        store_ids=[store_ok],
        warehouse_ids=[wh_ok],
        granter_id=admin.user_id,
    )

    _switch_principal(json_client, monkeypatch, operator)

    # 1. 列表双维过滤、q、sort 与分页
    listed = json_client.get("/api/v1/sales/returns?sort=createdAt")
    assert listed.status_code == 200, listed.text
    assert {item["id"] for item in listed.json()["items"]} == {
        str(ret_none_wh),
        str(ret_both_ok),
        str(ret_order_wh_bad),
    }
    assert json_client.get("/api/v1/sales/returns?q=ORD-RET-WH-OK").json()["items"][0]["id"] == str(
        ret_both_ok
    )
    assert json_client.get("/api/v1/sales/returns?q=SKU-A").json()["items"][0]["id"] == str(
        ret_none_wh
    )
    assert json_client.get("/api/v1/sales/returns?sort=badField").status_code == 422

    # 2. 越权订单创建退货 -> 403 DATA_SCOPE_DENIED
    for oob_order_id in (ord_wh_bad, ord_store_bad):
        oob_create = json_client.post(
            f"/api/v1/sales/orders/{oob_order_id}/returns",
            json={"expectedVersion": 1, "lines": [{"internalSku": "SKU-C", "qty": 1}]},
        )
        assert oob_create.status_code == 403
        assert oob_create.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

    # 3. dispose 仓库校验与双维范围
    # restock 缺 warehouseId -> 422 WAREHOUSE_REQUIRED
    missing_wh = json_client.post(
        f"/api/v1/sales/returns/{ret_none_wh}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "restock",
            "occurredAt": "2026-11-24T10:00:00Z",
        },
    )
    assert missing_wh.status_code == 422
    assert missing_wh.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert missing_wh.json()["details"]["rule"] == "WAREHOUSE_REQUIRED"

    # restock 目标仓不存在 -> 404 NOT_FOUND
    ghost_wh = json_client.post(
        f"/api/v1/sales/returns/{ret_none_wh}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "restock",
            "occurredAt": "2026-11-24T10:00:00Z",
            "warehouseId": str(uuid4()),
        },
    )
    assert ghost_wh.status_code == 404
    assert ghost_wh.json()["code"] == ErrorCode.NOT_FOUND

    # restock 禁 transit 仓 -> 422 KIND_TRANSIT_FORBIDDEN
    transit_resp = json_client.post(
        f"/api/v1/sales/returns/{ret_none_wh}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "restock",
            "occurredAt": "2026-11-24T10:00:00Z",
            "warehouseId": str(transit_wh),
        },
    )
    assert transit_resp.status_code == 422
    assert transit_resp.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert transit_resp.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

    # restock 目标仓越权 -> 403 DATA_SCOPE_DENIED
    bad_target_wh = json_client.post(
        f"/api/v1/sales/returns/{ret_none_wh}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "restock",
            "occurredAt": "2026-11-24T10:00:00Z",
            "warehouseId": str(wh_bad),
        },
    )
    assert bad_target_wh.status_code == 403
    assert bad_target_wh.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

    # 退货单/关联订单越权 -> 403 DATA_SCOPE_DENIED
    for oob_ret_id in (ret_wh_bad, ret_store_bad, ret_order_wh_bad):
        oob_disp = json_client.post(
            f"/api/v1/sales/returns/{oob_ret_id}/dispose",
            json={
                "expectedVersion": 1,
                "disposition": "scrap",
                "occurredAt": "2026-11-24T10:00:00Z",
            },
        )
        assert oob_disp.status_code == 403
        assert oob_disp.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

    # 4. 空范围 -> 列表空 & 写入 403
    empty_user, _ = _create_user_principal(
        api_engine,
        role="store_operator",
        permissions=(
            ("sales_order:read", "allow"),
            ("sales_order:write", "allow"),
            ("delivery_note:submit", "allow"),
        ),
    )
    _switch_principal(json_client, monkeypatch, empty_user)
    empty_list = json_client.get("/api/v1/sales/returns")
    assert empty_list.status_code == 200
    assert empty_list.json()["items"] == []
    assert empty_list.json()["total"] == 0
    assert (
        json_client.post(
            f"/api/v1/sales/orders/{ord_ok_none}/returns",
            json={"expectedVersion": 1, "lines": [{"internalSku": "SKU-A", "qty": 1}]},
        ).status_code
        == 403
    )

    # 5. 未实现维度 (purchaser 带 purchaseOrder) -> 3 个接口均 403 SCOPE_DIMENSION_UNIMPLEMENTED
    purchaser, _ = _create_user_principal(
        api_engine,
        role="purchaser",
        permissions=(
            ("sales_order:read", "allow"),
            ("sales_order:write", "allow"),
            ("delivery_note:submit", "allow"),
        ),
    )
    _switch_principal(json_client, monkeypatch, purchaser)
    for method, path, kwargs in (
        ("get", "/api/v1/sales/returns", {}),
        (
            "post",
            f"/api/v1/sales/orders/{ord_ok_none}/returns",
            {"json": {"expectedVersion": 1, "lines": [{"internalSku": "SKU-A", "qty": 1}]}},
        ),
        (
            "post",
            f"/api/v1/sales/returns/{ret_none_wh}/dispose",
            {
                "json": {
                    "expectedVersion": 1,
                    "disposition": "scrap",
                    "occurredAt": "2026-11-24T10:00:00Z",
                }
            },
        ),
    ):
        resp = getattr(json_client, method)(path, **kwargs)
        assert resp.status_code == 403, (method, path)
        assert resp.json()["code"] == ErrorCode.DATA_SCOPE_DENIED
        assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"


def test_sales_return_restock_original_cost_scrap_vendor_and_missing_issue(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "成本回溯测试店")
    wh_ship = _seed_warehouse(api_engine, "原发货仓")
    wh_restock_other = _seed_warehouse(api_engine, "高均价退回仓")

    # 1. wh_ship 期初 10 件 @ 10.0000 元 = 1_000_000 万分位
    _seed_stock(
        api_engine,
        warehouse_id=wh_ship,
        internal_sku="SKU-COST",
        qty=10,
        amount_minor=1_000_000,
        posted_at=datetime(2026, 11, 1, 8, 0, tzinfo=UTC),
    )
    # 另造一个只用来验证 round_half_up 舍入的 SKU: 3 件总金额 1_000_000 (单价 33.3333...)
    _seed_stock(
        api_engine,
        warehouse_id=wh_ship,
        internal_sku="SKU-ROUND",
        qty=3,
        amount_minor=1_000_000,
        posted_at=datetime(2026, 11, 1, 8, 0, tzinfo=UTC),
    )

    order_id = _seed_order(
        api_engine,
        store_id=store_id,
        warehouse_id=wh_ship,
        status="pending",
        lines=[("SKU-COST", 4), ("SKU-ROUND", 3)],
    )

    admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    _switch_principal(json_client, monkeypatch, admin)

    # 2. 通过真实发货接口出库: SKU-COST 出 4 件 (-400_000), SKU-ROUND 出 3 件 (-1_000_000)
    ship_resp = json_client.post(
        f"/api/v1/sales/orders/{order_id}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-10T08:00:00Z"},
    )
    assert ship_resp.status_code == 200, ship_resp.text
    assert _balance_snapshot(api_engine, wh_ship, "SKU-COST") == (6, 600_000)

    # 3. 发货后大幅拉高 wh_ship 的当前移动加权均价 (再入库 6 件总价 5_400_000 -> 当前均价 50.0000)
    # 同时 wh_restock_other 入库 1 件总价 9_999_999 (测试跨仓退回仍使用原出库成本, 非目标仓均价)
    _seed_stock(
        api_engine,
        warehouse_id=wh_ship,
        internal_sku="SKU-COST",
        qty=6,
        amount_minor=5_400_000,
        posted_at=datetime(2026, 11, 12, 8, 0, tzinfo=UTC),
    )
    _seed_stock(
        api_engine,
        warehouse_id=wh_restock_other,
        internal_sku="SKU-COST",
        qty=1,
        amount_minor=9_999_999,
        posted_at=datetime(2026, 11, 12, 8, 0, tzinfo=UTC),
    )
    assert _balance_snapshot(api_engine, wh_ship, "SKU-COST") == (12, 6_000_000)

    # 4. 登记部分退货: SKU-COST 退 3 件 (原出库 4 件 400_000 -> 应按 300_000 入库, 绝非当前均价)
    #                 SKU-ROUND 退 1 件 (原出库 3 件 1_000_000 -> (1_000_000*1 + 1)//3 = 333_333)
    create_ret = json_client.post(
        f"/api/v1/sales/orders/{order_id}/returns",
        json={
            "expectedVersion": 2,
            "lines": [
                {"internalSku": "SKU-COST", "qty": 3},
                {"internalSku": "SKU-ROUND", "qty": 1},
            ],
        },
    )
    assert create_ret.status_code == 201, create_ret.text
    ret_id = UUID(create_ret.json()["returnId"])
    assert create_ret.json()["status"] == "received"
    assert create_ret.json()["warehouseId"] is None
    assert create_ret.json()["returnVersion"] == 1
    assert create_ret.json()["orderVersion"] == 3

    # 5. 执行 restock 处置到 wh_ship
    disp_restock = json_client.post(
        f"/api/v1/sales/returns/{ret_id}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "restock",
            "occurredAt": "2026-11-24T12:00:00+08:00",
            "warehouseId": str(wh_ship),
        },
    )
    assert disp_restock.status_code == 200, disp_restock.text
    body = disp_restock.json()
    assert body["applied"] is True
    assert body["status"] == "disposed"
    assert body["disposition"] == "restock"
    assert body["warehouseId"] == str(wh_ship)
    assert body["disposedAt"] == "2026-11-24T04:00:00+00:00"
    assert body["version"] == 2

    with Session(api_engine) as fresh:
        mvs = list(
            fresh.scalars(
                select(StockMovement)
                .where(
                    StockMovement.source_type == "sales_return_dispose",
                    StockMovement.source_id == ret_id,
                )
                .order_by(StockMovement.internal_sku.asc())
            )
        )
        assert len(mvs) == 2
        mv_by_sku = {mv.internal_sku: mv for mv in mvs}
        assert mv_by_sku["SKU-COST"].qty_delta == 3
        assert to_amount_minor(mv_by_sku["SKU-COST"].value_delta_minor) == 300_000
        assert mv_by_sku["SKU-ROUND"].qty_delta == 1
        assert to_amount_minor(mv_by_sku["SKU-ROUND"].value_delta_minor) == 333_333

        evt = fresh.scalar(
            select(EntityEvent).where(
                EntityEvent.entity_type == "SalesReturn",
                EntityEvent.entity_id == str(ret_id),
                EntityEvent.event_type == "sales.return.disposed",
            )
        )
        assert evt is not None
        assert evt.payload_json["disposition"] == "restock"

    assert _balance_snapshot(api_engine, wh_ship, "SKU-COST") == (15, 6_300_000)
    assert _balance_snapshot(api_engine, wh_ship, "SKU-ROUND") == (1, 333_333)

    # 6. scrap 与 vendor 处置: 绝不新增库存流水或修改余额
    order_sv = _seed_order(
        api_engine,
        store_id=store_id,
        warehouse_id=wh_ship,
        status="shipped",
        lines=[("SKU-COST", 2)],
    )
    ret_scrap_id = _seed_return(
        api_engine, order_id=order_sv, store_id=store_id, lines=[("SKU-COST", 1)]
    )
    ret_vendor_id = _seed_return(
        api_engine, order_id=order_sv, store_id=store_id, lines=[("SKU-COST", 1)]
    )
    with Session(api_engine) as fresh:
        mv_count_before = fresh.scalar(select(func.count()).select_from(StockMovement))

    scrap_resp = json_client.post(
        f"/api/v1/sales/returns/{ret_scrap_id}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "scrap",
            "occurredAt": "2026-11-24T10:00:00Z",
        },
    )
    assert scrap_resp.status_code == 200, scrap_resp.text
    assert scrap_resp.json()["disposition"] == "scrap"
    assert scrap_resp.json()["warehouseId"] is None

    vendor_resp = json_client.post(
        f"/api/v1/sales/returns/{ret_vendor_id}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "vendor",
            "occurredAt": "2026-11-24T10:30:00Z",
        },
    )
    assert vendor_resp.status_code == 200, vendor_resp.text
    assert vendor_resp.json()["disposition"] == "vendor"
    assert vendor_resp.json()["warehouseId"] is None

    with Session(api_engine) as fresh:
        mv_count_after = fresh.scalar(select(func.count()).select_from(StockMovement))
        assert mv_count_after == mv_count_before
        disposed_events = list(
            fresh.scalars(
                select(EntityEvent).where(
                    EntityEvent.event_type == "sales.return.disposed",
                    EntityEvent.entity_id.in_([str(ret_scrap_id), str(ret_vendor_id)]),
                )
            )
        )
        assert len(disposed_events) == 2

    # 7. 无原出库流水的订单退货做 restock -> 422 ORIGINAL_ISSUE_MISSING 且库存不变
    order_no_issue = _seed_order(
        api_engine,
        store_id=store_id,
        warehouse_id=wh_ship,
        status="shipped",
        lines=[("SKU-COST", 1)],
    )
    ret_no_issue_id = _seed_return(
        api_engine, order_id=order_no_issue, store_id=store_id, lines=[("SKU-COST", 1)]
    )
    missing_issue = json_client.post(
        f"/api/v1/sales/returns/{ret_no_issue_id}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "restock",
            "occurredAt": "2026-11-24T11:00:00Z",
            "warehouseId": str(wh_ship),
        },
    )
    assert missing_issue.status_code == 422
    assert missing_issue.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert missing_issue.json()["details"]["rule"] == "ORIGINAL_ISSUE_MISSING"
    assert _balance_snapshot(api_engine, wh_ship, "SKU-COST") == (15, 6_300_000)
    with Session(api_engine) as fresh:
        still_received = fresh.get(SalesReturn, ret_no_issue_id)
        assert still_received is not None
        assert still_received.status == "received"


def test_sales_return_validation_state_machine_ai_undo_and_high_approval(
    json_client: TestClient, api_engine, monkeypatch
) -> None:
    store_id = _seed_store(api_engine, "状态机与AI测试店")
    wh_id = _seed_warehouse(api_engine, "状态机与AI测试仓")
    _seed_stock(
        api_engine, warehouse_id=wh_id, internal_sku="SKU-M", qty=10, amount_minor=1_000_000
    )

    pending_order = _seed_order(
        api_engine, store_id=store_id, warehouse_id=wh_id, status="pending", lines=[("SKU-M", 3)]
    )
    shipped_order = _seed_order(
        api_engine, store_id=store_id, warehouse_id=wh_id, status="pending", lines=[("SKU-M", 4)]
    )

    initiator_human, _ = _create_user_principal(
        api_engine,
        role=Role.ADMIN.value,
        permissions=(("agent_suggestion:create", "allow"), ("agent_suggestion:read", "allow")),
    )
    approver_human, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
    agent = Principal(
        user_id=initiator_human.user_id,
        roles=initiator_human.roles,
        actor_type=ActorType.AGENT,
        agent_id="sales-return-agent",
        on_behalf_of=initiator_human.user_id,
        delegation_id="dlg-ret-ai",
        channel="mcp",
    )

    _switch_principal(json_client, monkeypatch, initiator_human)
    # 1. pending 订单禁止登记退货 -> 409 ILLEGAL_TRANSITION
    r_pending = json_client.post(
        f"/api/v1/sales/orders/{pending_order}/returns",
        json={"expectedVersion": 1, "lines": [{"internalSku": "SKU-M", "qty": 1}]},
    )
    assert r_pending.status_code == 409
    assert r_pending.json()["code"] == ErrorCode.ILLEGAL_TRANSITION

    # 先正常发货 shipped_order (version 1 -> 2)
    assert (
        json_client.post(
            f"/api/v1/sales/orders/{shipped_order}/ship",
            json={"expectedVersion": 1, "occurredAt": "2026-11-20T08:00:00Z"},
        ).status_code
        == 200
    )

    # 2. 重复 SKU / 未知 SKU / 版本冲突
    dup_sku = json_client.post(
        f"/api/v1/sales/orders/{shipped_order}/returns",
        json={
            "expectedVersion": 2,
            "lines": [
                {"internalSku": "SKU-M", "qty": 1},
                {"internalSku": "SKU-M", "qty": 1},
            ],
        },
    )
    assert dup_sku.status_code == 422

    unknown_sku = json_client.post(
        f"/api/v1/sales/orders/{shipped_order}/returns",
        json={"expectedVersion": 2, "lines": [{"internalSku": "SKU-UNKNOWN", "qty": 1}]},
    )
    assert unknown_sku.status_code == 422

    bad_ver = json_client.post(
        f"/api/v1/sales/orders/{shipped_order}/returns",
        json={"expectedVersion": 99, "lines": [{"internalSku": "SKU-M", "qty": 1}]},
    )
    assert bad_ver.status_code == 409
    assert bad_ver.json()["code"] == ErrorCode.CONFLICT_VERSION

    # 3. AI (medium) 登记退货 2 件 -> 成功并进每日摘要 & 可 24h 撤销
    _switch_principal(json_client, monkeypatch, agent)
    ai_create = json_client.post(
        f"/api/v1/sales/orders/{shipped_order}/returns",
        headers={"Idempotency-Key": "ai-ret-create-1", "X-Request-ID": "req-ai-ret-1"},
        json={"expectedVersion": 2, "lines": [{"internalSku": "SKU-M", "qty": 2}]},
    )
    assert ai_create.status_code == 201, ai_create.text
    undo_id = ai_create.json()["undoId"]
    cancelled_ret_id = UUID(ai_create.json()["returnId"])
    assert ai_create.json()["orderVersion"] == 3

    _switch_principal(json_client, monkeypatch, initiator_human)
    daily = json_client.get("/api/v1/agent/daily-summary")
    assert daily.status_code == 200
    assert any(item["action"] == "SalesOrder.returns" for item in daily.json()["items"])

    # 撤销退货登记 -> cancelled_ret 置 cancelled, 订单 version -> 4
    undo_resp = json_client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
    assert undo_resp.status_code == 200, undo_resp.text
    assert undo_resp.json()["undone"] is True
    with Session(api_engine) as fresh:
        cancelled_ret = fresh.get(SalesReturn, cancelled_ret_id)
        assert cancelled_ret is not None
        assert cancelled_ret.status == "cancelled"
        assert cancelled_ret.version == 2
        order_row = fresh.get(SalesOrder, shipped_order)
        assert order_row is not None
        assert order_row.version == 4

    # 已取消的退货单不可处置 -> 409 ILLEGAL_TRANSITION
    disp_cancelled = json_client.post(
        f"/api/v1/sales/returns/{cancelled_ret_id}/dispose",
        json={
            "expectedVersion": 2,
            "disposition": "scrap",
            "occurredAt": "2026-11-24T10:00:00Z",
        },
    )
    assert disp_cancelled.status_code == 409
    assert disp_cancelled.json()["code"] == ErrorCode.ILLEGAL_TRANSITION

    # 4. 已撤销数量不计入累计退货, 重新登记 3 件 (version 4 -> 5), 再试超退 2 件 (3+2 > 4) -> 422
    ret_create_2 = json_client.post(
        f"/api/v1/sales/orders/{shipped_order}/returns",
        json={"expectedVersion": 4, "lines": [{"internalSku": "SKU-M", "qty": 3}]},
    )
    assert ret_create_2.status_code == 201, ret_create_2.text
    ret_id = UUID(ret_create_2.json()["returnId"])

    over_ret = json_client.post(
        f"/api/v1/sales/orders/{shipped_order}/returns",
        json={"expectedVersion": 5, "lines": [{"internalSku": "SKU-M", "qty": 2}]},
    )
    assert over_ret.status_code == 422

    # 5. high 审批: 配置 WorkflowRule -> 人发起 & AI 发起均先生成审批, 审批前状态与库存不变
    with Session(api_engine) as session, session.begin():
        session.add(
            WorkflowRule(
                approval_type="salesreturn",
                version=1,
                steps_json=[{"kind": "role", "role": Role.ADMIN.value}],
                enabled=True,
                updated_by=approver_human.user_id,
                updated_at=datetime.now(UTC),
            )
        )

    # 先测版本冲突 409
    disp_bad_ver = json_client.post(
        f"/api/v1/sales/returns/{ret_id}/dispose",
        json={
            "expectedVersion": 99,
            "disposition": "restock",
            "occurredAt": "2026-11-24T10:00:00Z",
            "warehouseId": str(wh_id),
        },
    )
    assert disp_bad_ver.status_code == 409
    assert disp_bad_ver.json()["code"] == ErrorCode.CONFLICT_VERSION

    # AI 发起 -> 待审, 状态与库存不变
    _switch_principal(json_client, monkeypatch, agent)
    ai_disp = json_client.post(
        f"/api/v1/sales/returns/{ret_id}/dispose",
        headers={"Idempotency-Key": "ai-ret-disp-1", "X-Request-ID": "req-ai-disp-1"},
        json={
            "expectedVersion": 1,
            "disposition": "restock",
            "occurredAt": "2026-11-24T10:00:00Z",
            "warehouseId": str(wh_id),
        },
    )
    assert ai_disp.status_code == 200, ai_disp.text
    assert ai_disp.json()["applied"] is False
    first_approval_id = UUID(ai_disp.json()["approvalId"])
    assert _balance_snapshot(api_engine, wh_id, "SKU-M") == (6, 600_000)

    # 驳回后状态与库存仍不变
    _switch_principal(json_client, monkeypatch, approver_human)
    reject_resp = json_client.post(
        f"/api/v1/approvals/{first_approval_id}/decide",
        json={"decision": "reject", "comment": "待复核破损数量"},
    )
    assert reject_resp.status_code == 200, reject_resp.text
    assert _balance_snapshot(api_engine, wh_id, "SKU-M") == (6, 600_000)
    with Session(api_engine) as fresh:
        row = fresh.get(SalesReturn, ret_id)
        assert row is not None
        assert row.status == "received"

    # 再次由真人发起 -> 待审 -> 由另一管理员审批通过后生效并入库 3 件 (+300_000)
    _switch_principal(json_client, monkeypatch, initiator_human)
    human_disp = json_client.post(
        f"/api/v1/sales/returns/{ret_id}/dispose",
        json={
            "expectedVersion": 1,
            "disposition": "restock",
            "occurredAt": "2026-11-24T11:00:00Z",
            "warehouseId": str(wh_id),
        },
    )
    assert human_disp.status_code == 200, human_disp.text
    assert human_disp.json()["applied"] is False
    second_approval_id = UUID(human_disp.json()["approvalId"])

    _switch_principal(json_client, monkeypatch, approver_human)
    approve_resp = json_client.post(
        f"/api/v1/approvals/{second_approval_id}/decide",
        json={"decision": "approve", "comment": "同意退货重上架"},
    )
    assert approve_resp.status_code == 200, approve_resp.text
    assert _balance_snapshot(api_engine, wh_id, "SKU-M") == (9, 900_000)

    with Session(api_engine) as fresh:
        disposed_row = fresh.get(SalesReturn, ret_id)
        assert disposed_row is not None
        assert disposed_row.status == "disposed"
        assert disposed_row.disposition == "restock"
        assert disposed_row.warehouse_id == wh_id
        assert disposed_row.version == 2
        approval_row = fresh.get(Approval, second_approval_id)
        assert approval_row is not None
        assert approval_row.state == "approved"
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityEvent)
                .where(
                    EntityEvent.entity_type == "SalesReturn",
                    EntityEvent.entity_id == str(ret_id),
                    EntityEvent.event_type == "sales.return.disposed",
                )
            )
            == 1
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(AgentUndo)
                .where(AgentUndo.entity_type == "SalesOrder")
            )
            >= 2
        )

    # 已处置单再次处置 -> 409 ILLEGAL_TRANSITION
    re_disp = json_client.post(
        f"/api/v1/sales/returns/{ret_id}/dispose",
        json={
            "expectedVersion": 2,
            "disposition": "scrap",
            "occurredAt": "2026-11-24T12:00:00Z",
        },
    )
    assert re_disp.status_code == 409
    assert re_disp.json()["code"] == ErrorCode.ILLEGAL_TRANSITION


def test_sales_return_idempotency_scope_revoke_replay_and_fresh_session_audit(
    api_database: str, monkeypatch
) -> None:
    app = create_app(api_database)
    api_engine = app.state.database_engine
    try:
        store_id = _seed_store(api_engine, "幂等范围撤权测试店")
        wh_id = _seed_warehouse(api_engine, "幂等范围撤权测试仓")
        _seed_stock(
            api_engine, warehouse_id=wh_id, internal_sku="SKU-IDEM", qty=20, amount_minor=200_000
        )

        order_a = _seed_order(
            api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-IDEM", 4)]
        )
        order_b = _seed_order(
            api_engine, store_id=store_id, warehouse_id=wh_id, lines=[("SKU-IDEM", 4)]
        )

        admin, _ = _create_user_principal(api_engine, role=Role.ADMIN.value)
        user_a, _ = _create_user_principal(
            api_engine,
            roles=("store_operator", "warehouse_logistics"),
            permissions=(("sales_order:write", "allow"), ("delivery_note:submit", "allow")),
        )
        user_b, _ = _create_user_principal(
            api_engine,
            roles=("store_operator", "warehouse_logistics"),
            permissions=(("sales_order:write", "allow"), ("delivery_note:submit", "allow")),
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

        agent_a = Principal(
            user_id=user_a.user_id,
            roles=user_a.roles,
            actor_type=ActorType.AGENT,
            agent_id="ret-agent-a",
            on_behalf_of=user_a.user_id,
            channel="mcp",
        )

        with TestClient(app) as client:
            _switch_principal(client, monkeypatch, admin)
            assert (
                client.post(
                    f"/api/v1/sales/orders/{order_a}/ship",
                    json={"expectedVersion": 1, "occurredAt": "2026-11-20T08:00:00Z"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    f"/api/v1/sales/orders/{order_b}/ship",
                    json={"expectedVersion": 1, "occurredAt": "2026-11-20T08:00:00Z"},
                ).status_code
                == 200
            )

            # A. create_sales_return 幂等 + 收回范围 403 + 收回权限 404
            create_body = {
                "expectedVersion": 2,
                "lines": [{"internalSku": "SKU-IDEM", "qty": 2}],
            }
            req_create_id = f"req-ret-create-{uuid4().hex[:8]}"
            _switch_principal(client, monkeypatch, agent_a)
            c_first = client.post(
                f"/api/v1/sales/orders/{order_a}/returns",
                headers={"Idempotency-Key": "ret-create-idem-1", "X-Request-ID": req_create_id},
                json=create_body,
            )
            assert c_first.status_code == 201, c_first.text
            ret_a_id = UUID(c_first.json()["returnId"])

            c_replay = client.post(
                f"/api/v1/sales/orders/{order_a}/returns",
                headers={"Idempotency-Key": "ret-create-idem-1"},
                json=create_body,
            )
            assert c_replay.status_code == 201
            assert c_replay.json() == c_first.json()

            c_mismatch = client.post(
                f"/api/v1/sales/orders/{order_a}/returns",
                headers={"Idempotency-Key": "ret-create-idem-1"},
                json={"expectedVersion": 2, "lines": [{"internalSku": "SKU-IDEM", "qty": 1}]},
            )
            assert c_mismatch.status_code == 409
            assert c_mismatch.json()["code"] in {
                ErrorCode.IDEMPOTENCY_CONFLICT,
                ErrorCode.IDEMPOTENCY_REPLAY_MISMATCH,
            }

            _switch_principal(client, monkeypatch, user_b)
            c_other = client.post(
                f"/api/v1/sales/orders/{order_b}/returns",
                headers={"Idempotency-Key": "ret-create-idem-1"},
                json=create_body,
            )
            assert c_other.status_code == 201, c_other.text
            ret_b_id = UUID(c_other.json()["returnId"])
            assert ret_b_id != ret_a_id

            # 保留权限点但收回 user_a 店铺授权 -> 同键回放返回 403 DATA_SCOPE_DENIED
            with Session(api_engine) as session, session.begin():
                for sg in session.scalars(
                    select(UserStoreGrant).where(UserStoreGrant.user_id == user_a.user_id)
                ):
                    session.delete(sg)
            _switch_principal(client, monkeypatch, agent_a)
            c_revoked_store = client.post(
                f"/api/v1/sales/orders/{order_a}/returns",
                headers={"Idempotency-Key": "ret-create-idem-1"},
                json=create_body,
            )
            assert c_revoked_store.status_code == 403
            assert c_revoked_store.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

            # 恢复店铺授权, 收回仓库授权 -> 同键回放返回 403 DATA_SCOPE_DENIED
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
            c_revoked_wh = client.post(
                f"/api/v1/sales/orders/{order_a}/returns",
                headers={"Idempotency-Key": "ret-create-idem-1"},
                json=create_body,
            )
            assert c_revoked_wh.status_code == 403
            assert c_revoked_wh.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

            # 恢复仓库授权后测收回权限点 -> 404
            _grant_store_and_warehouse(
                api_engine,
                user_id=user_a.user_id,
                store_ids=[],
                warehouse_ids=[wh_id],
                granter_id=admin.user_id,
            )
            with Session(api_engine) as session, session.begin():
                for ov in session.scalars(
                    select(IamPermissionOverride).where(
                        IamPermissionOverride.user_id == user_a.user_id,
                        IamPermissionOverride.permission == "sales_order:write",
                    )
                ):
                    ov.effect = "deny"
            c_revoked_perm = client.post(
                f"/api/v1/sales/orders/{order_a}/returns",
                headers={"Idempotency-Key": "ret-create-idem-1"},
                json=create_body,
            )
            assert c_revoked_perm.status_code == 404

            # B. dispose_sales_return 幂等 + 收回范围 403 + 收回权限 404
            dispose_body = {
                "expectedVersion": 1,
                "disposition": "restock",
                "occurredAt": "2026-11-24T10:00:00Z",
                "warehouseId": str(wh_id),
            }
            req_disp_id = f"req-ret-disp-{uuid4().hex[:8]}"
            _switch_principal(client, monkeypatch, user_a)
            d_first = client.post(
                f"/api/v1/sales/returns/{ret_a_id}/dispose",
                headers={"Idempotency-Key": "ret-disp-idem-1", "X-Request-ID": req_disp_id},
                json=dispose_body,
            )
            assert d_first.status_code == 200, d_first.text
            assert d_first.json()["status"] == "disposed"

            d_replay = client.post(
                f"/api/v1/sales/returns/{ret_a_id}/dispose",
                headers={"Idempotency-Key": "ret-disp-idem-1"},
                json=dispose_body,
            )
            assert d_replay.status_code == 200
            assert d_replay.json() == d_first.json()

            d_mismatch = client.post(
                f"/api/v1/sales/returns/{ret_a_id}/dispose",
                headers={"Idempotency-Key": "ret-disp-idem-1"},
                json={
                    "expectedVersion": 1,
                    "disposition": "scrap",
                    "occurredAt": "2026-11-24T10:00:00Z",
                },
            )
            assert d_mismatch.status_code == 409

            _switch_principal(client, monkeypatch, user_b)
            d_other = client.post(
                f"/api/v1/sales/returns/{ret_b_id}/dispose",
                headers={"Idempotency-Key": "ret-disp-idem-1"},
                json=dispose_body,
            )
            assert d_other.status_code == 200, d_other.text
            assert d_other.json()["id"] == str(ret_b_id)

            # 保留 delivery_note:submit 权限但收回 user_a 仓库授权 -> 同键回放返回 403
            with Session(api_engine) as session, session.begin():
                for wg in session.scalars(
                    select(UserWarehouseGrant).where(UserWarehouseGrant.user_id == user_a.user_id)
                ):
                    session.delete(wg)
            _switch_principal(client, monkeypatch, user_a)
            d_revoked_wh = client.post(
                f"/api/v1/sales/returns/{ret_a_id}/dispose",
                headers={"Idempotency-Key": "ret-disp-idem-1"},
                json=dispose_body,
            )
            assert d_revoked_wh.status_code == 403
            assert d_revoked_wh.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

            # 保留权限收回店铺授权 -> 同键回放返回 403 DATA_SCOPE_DENIED
            _grant_store_and_warehouse(
                api_engine,
                user_id=user_a.user_id,
                store_ids=[],
                warehouse_ids=[wh_id],
                granter_id=admin.user_id,
            )
            with Session(api_engine) as session, session.begin():
                for sg in session.scalars(
                    select(UserStoreGrant).where(UserStoreGrant.user_id == user_a.user_id)
                ):
                    session.delete(sg)
            d_revoked_store = client.post(
                f"/api/v1/sales/returns/{ret_a_id}/dispose",
                headers={"Idempotency-Key": "ret-disp-idem-1"},
                json=dispose_body,
            )
            assert d_revoked_store.status_code == 403
            assert d_revoked_store.json()["code"] == ErrorCode.DATA_SCOPE_DENIED

            # 收回 delivery_note:submit 权限 -> 同键回放返回 404
            _grant_store_and_warehouse(
                api_engine,
                user_id=user_a.user_id,
                store_ids=[store_id],
                warehouse_ids=[],
                granter_id=admin.user_id,
            )
            with Session(api_engine) as session, session.begin():
                for ov in session.scalars(
                    select(IamPermissionOverride).where(
                        IamPermissionOverride.user_id == user_a.user_id,
                        IamPermissionOverride.permission == "delivery_note:submit",
                    )
                ):
                    ov.effect = "deny"
            d_revoked_perm = client.post(
                f"/api/v1/sales/returns/{ret_a_id}/dispose",
                headers={"Idempotency-Key": "ret-disp-idem-1"},
                json=dispose_body,
            )
            assert d_revoked_perm.status_code == 404

        # 全新 Session 校验 AuditLog, EntityVersion, StockMovement
        with Session(api_engine) as fresh:
            create_audit = fresh.get(AuditLog, UUID(c_first.json()["auditLogId"]))
            assert create_audit is not None
            assert create_audit.action == "SalesOrder.returns"
            assert create_audit.actor_type == "agent"
            assert create_audit.on_behalf_of == str(user_a.user_id)
            assert create_audit.request_id == req_create_id

            disp_audit = fresh.get(AuditLog, UUID(d_first.json()["auditLogId"]))
            assert disp_audit is not None
            assert disp_audit.action == "SalesReturn.dispose"
            assert disp_audit.actor_type == "human"
            assert disp_audit.request_id == req_disp_id

            ret_ver = fresh.scalar(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "SalesReturn",
                    EntityVersion.entity_id == str(ret_a_id),
                    EntityVersion.version == 2,
                )
            )
            assert ret_ver is not None
            assert ret_ver.action_id == "SalesReturn.dispose"

            # 20 期初 - 4 - 4 出库 + 2 + 2 退货入库 = 16
            assert _balance_snapshot(api_engine, wh_id, "SKU-IDEM") == (16, 160_000)
    finally:
        api_engine.dispose()
