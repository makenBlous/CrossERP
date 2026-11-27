"""P2-01 库存台账、结存、流水与批次 5 个只读接口契约、权限、范围与字段脱敏测试。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.inv_stockledger import (
    get_inventory_balances,
    get_inventory_batches,
    get_inventory_movements,
    get_inventory_on_hand,
    get_inventory_stock_ledger,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Batch,
    IamPermissionOverride,
    StockBalance,
    UserRole,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[tuple[str, str], ...] = (),
    warehouse_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Sl-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect=effect,
                    reason="stockledger api test",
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


def _seed_inventory_data(engine: Any) -> dict[str, Any]:
    now = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    wh1 = Warehouse(
        id=uuid4(),
        name="深圳仓",
        kind="domestic",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh2 = Warehouse(
        id=uuid4(),
        name="美西仓",
        kind="overseas",
        country="US",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    batch1 = Batch(
        id=uuid4(),
        batch_no="B-202611-01",
        internal_sku="SKU-001",
        expires_at=date(2027, 5, 1),
        version=1,
        created_at=now,
        updated_at=now,
    )
    batch2 = Batch(
        id=uuid4(),
        batch_no="B-202611-02",
        internal_sku="SKU-001",
        expires_at=date(2027, 6, 1),
        version=1,
        created_at=now,
        updated_at=now,
    )
    batch_wh2 = Batch(
        id=uuid4(),
        batch_no="B-WH2-01",
        internal_sku="SKU-002",
        expires_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([wh1, wh2, batch1, batch2, batch_wh2])
        session.flush()

        # wh1 两个可售批次 + 一个不可售无批次行 + 一次出库 (07 A-5.1 算例)
        post_stock_movement(
            session,
            warehouse_id=wh1.id,
            internal_sku="SKU-001",
            batch_id=batch1.id,
            qty_delta=10,
            value_delta_minor=7_850_001,
            source_type="purchase_receipt",
            source_id=uuid4(),
            posted_at=now,
        )
        post_stock_movement(
            session,
            warehouse_id=wh1.id,
            internal_sku="SKU-001",
            batch_id=batch1.id,
            qty_delta=-4,
            value_delta_minor=None,
            source_type="sales_order",
            source_id=uuid4(),
            posted_at=now.replace(minute=5),
        )
        post_stock_movement(
            session,
            warehouse_id=wh1.id,
            internal_sku="SKU-001",
            batch_id=batch2.id,
            qty_delta=5,
            value_delta_minor=4_000_000,
            source_type="purchase_receipt",
            source_id=uuid4(),
            posted_at=now.replace(minute=10),
        )
        # 在 wh1 对 batch1 预留 2 件
        bal_b1 = (
            session.query(StockBalance).filter_by(warehouse_id=wh1.id, batch_id=batch1.id).one()
        )
        bal_b1.reserved = 2

        # wh1 不可售残次品行
        post_stock_movement(
            session,
            warehouse_id=wh1.id,
            internal_sku="SKU-BAD",
            batch_id=None,
            qty_delta=3,
            value_delta_minor=300_000,
            source_type="inventory_doc",
            source_id=uuid4(),
            posted_at=now.replace(minute=12),
            is_sellable=False,
        )

        # wh2 库存
        post_stock_movement(
            session,
            warehouse_id=wh2.id,
            internal_sku="SKU-002",
            batch_id=batch_wh2.id,
            qty_delta=8,
            value_delta_minor=1_600_000,
            source_type="purchase_receipt",
            source_id=uuid4(),
            posted_at=now.replace(minute=15),
        )

        # 系统在途仓 TRANSIT_WAREHOUSE_ID 行
        post_stock_movement(
            session,
            warehouse_id=TRANSIT_WAREHOUSE_ID,
            internal_sku="SKU-001",
            batch_id=None,
            qty_delta=7,
            value_delta_minor=5_495_000,
            source_type="shipment",
            source_id=uuid4(),
            posted_at=now.replace(minute=20),
        )

    return {
        "wh1": wh1.id,
        "wh2": wh2.id,
        "transit": TRANSIT_WAREHOUSE_ID,
        "batch1": batch1.id,
        "batch2": batch2.id,
        "batch_wh2": batch_wh2.id,
    }


def test_stockledger_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/inventory/on-hand",
            get_inventory_on_hand,
            "InventoryPosition",
            "InventoryPosition.list",
            "stock_ledger:read",
        ),
        (
            "/api/v1/inventory/balances",
            get_inventory_balances,
            "InventoryPosition",
            "InventoryPosition.list",
            "stock_ledger:read",
        ),
        (
            "/api/v1/inventory/movements",
            get_inventory_movements,
            "StockMovement",
            "StockMovement.list",
            "stock_ledger:read",
        ),
        (
            "/api/v1/inventory/stock-ledger",
            get_inventory_stock_ledger,
            "StockMovement",
            "StockMovement.list",
            "stock_ledger:read",
        ),
        (
            "/api/v1/inventory/batches",
            get_inventory_batches,
            "Batch",
            "Batch.list",
            "batch:read",
        ),
    ]
    for path, endpoint, entity, action, permission in expected:
        actual_x = generated[path]["get"]["x-crosserp"]
        draft_x = draft_paths[path]["get"]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert actual_x["entity"] == entity == draft_x["entity"] == meta.entity
        assert actual_x["action"] == action == draft_x["action"] == meta.action
        assert actual_x["permission"] == permission == draft_x["permission"] == meta.permission
        assert actual_x["riskTier"] == "none" == draft_x["riskTier"] == meta.risk_tier
        assert meta.idempotency == "none"
    app.state.database_engine.dispose()


def test_stockledger_auth_permissions_and_scopes(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_inventory_data(engine)

    admin = _make_user(engine, f"sl-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    no_perm = _make_user(engine, f"sl-noperm-{uuid4().hex[:8]}", roles=("customer_service",))
    # 仅有 batch:read 但无 stock_ledger:read
    batch_only = _make_user(
        engine,
        f"sl-batch-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(("stock_ledger:read", "deny"),),
    )
    # 仓库范围限制到 wh1 的用户
    wh1_scoped = _make_user(
        engine,
        f"sl-wh1-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(("sku.cost:read", "allow"),),
        warehouse_ids=[seeded["wh1"]],
    )
    # 空仓库范围用户 (store_operator 默认空仓库范围, 补授读权限)
    empty_scoped = _make_user(
        engine,
        f"sl-empty-{uuid4().hex[:8]}",
        roles=("store_operator",),
        permissions=(("stock_ledger:read", "allow"), ("batch:read", "allow")),
    )
    # 未实现维度角色 (purchaser 含 purchaseOrder)
    unimpl_scoped = _make_user(
        engine,
        f"sl-unimpl-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=(("stock_ledger:read", "allow"), ("batch:read", "allow")),
    )

    paths = [
        "/api/v1/inventory/on-hand",
        "/api/v1/inventory/balances",
        "/api/v1/inventory/movements",
        "/api/v1/inventory/stock-ledger",
        "/api/v1/inventory/batches",
    ]
    with TestClient(app) as client:
        # 1. 未登录 401
        for path in paths:
            assert client.get(path).status_code == 401

        # 2. 无权 404
        app.dependency_overrides[get_principal] = lambda: no_perm
        for path in paths:
            assert client.get(path).status_code == 404

        app.dependency_overrides[get_principal] = lambda: batch_only
        for path in paths[:4]:
            assert client.get(path).status_code == 404
        assert client.get("/api/v1/inventory/batches").status_code == 200

        # 3. 未实现维度 -> 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: unimpl_scoped
        for path in paths:
            resp = client.get(path)
            assert resp.status_code == 403
            body = resp.json()
            assert body["code"] == "DATA_SCOPE_DENIED"
            assert body["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 4. 空仓库范围 -> 200 空列表
        app.dependency_overrides[get_principal] = lambda: empty_scoped
        for path in paths:
            resp = client.get(path)
            assert resp.status_code == 200
            body = resp.json()
            assert body["items"] == []
            assert body["total"] == 0

        # 5. 指定仓库范围 wh1 -> 仅返回 wh1 关联数据
        app.dependency_overrides[get_principal] = lambda: wh1_scoped
        on_hand = client.get("/api/v1/inventory/on-hand").json()
        assert on_hand["total"] == 1
        assert on_hand["items"] == [
            {
                "warehouseId": str(seeded["wh1"]),
                "internalSku": "SKU-001",
                "onHand": 11,
                "reserved": 2,
                "available": 9,
            }
        ]

        balances = client.get("/api/v1/inventory/balances").json()
        assert balances["total"] == 3
        assert {row["warehouseId"] for row in balances["items"]} == {str(seeded["wh1"])}

        movements = client.get("/api/v1/inventory/movements").json()
        assert movements["total"] == 4
        assert {row["warehouseId"] for row in movements["items"]} == {str(seeded["wh1"])}

        batches = client.get("/api/v1/inventory/batches").json()
        assert batches["total"] == 2
        assert {row["id"] for row in batches["items"]} == {
            str(seeded["batch1"]),
            str(seeded["batch2"]),
        }

        # 6. AllWarehouses 管理员见全量 (含在途仓与不可售)
        app.dependency_overrides[get_principal] = lambda: admin
        all_on_hand = client.get("/api/v1/inventory/on-hand").json()
        assert all_on_hand["total"] == 2
        for row in all_on_hand["items"]:
            assert "inTransit" not in row
            assert row["warehouseId"] != str(seeded["transit"])
            assert row["internalSku"] != "SKU-BAD"
            assert row["available"] == row["onHand"] - row["reserved"]

        all_balances = client.get("/api/v1/inventory/balances").json()
        assert all_balances["total"] == 5
        transit_rows = [
            row for row in all_balances["items"] if row["warehouseId"] == str(seeded["transit"])
        ]
        assert len(transit_rows) == 1
        assert transit_rows[0]["warehouseKind"] == "transit"
        assert transit_rows[0]["batchId"] == "unbatched"
        assert transit_rows[0]["balanceQty"] == 7

        all_batches = client.get("/api/v1/inventory/batches").json()
        assert all_batches["total"] == 3


def test_stockledger_cost_field_permission_and_utc_format(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    _seed_inventory_data(engine)

    with_cost = _make_user(
        engine,
        f"sl-cost-yes-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=(("sku.cost:read", "allow"),),
    )
    without_cost = _make_user(
        engine,
        f"sl-cost-no-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=(("sku.cost:read", "deny"),),
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: with_cost
        bal_yes = client.get("/api/v1/inventory/balances").json()
        assert bal_yes["items"]
        for row in bal_yes["items"]:
            assert "balanceValue" in row
            assert "movingAverageUnitCost" in row
            assert isinstance(row["balanceValue"]["amountMinor"], int)
            assert row["balanceValue"]["currency"] == "CNY"
            assert isinstance(row["movingAverageUnitCost"], str)

        for endpoint in ("/api/v1/inventory/movements", "/api/v1/inventory/stock-ledger"):
            res = client.get(endpoint).json()
            assert res["items"]
            for row in res["items"]:
                assert "valueDelta" in row
                assert "balanceValue" in row
                assert "movingAverageUnitCost" in row
                assert "refType" in row
                assert "refId" in row
                parsed_dt = datetime.fromisoformat(row["postedAt"])
                assert parsed_dt.utcoffset() == UTC.utcoffset(parsed_dt)

        # 无 sku.cost:read 时绝对不返回成本字段
        app.dependency_overrides[get_principal] = lambda: without_cost
        bal_no = client.get("/api/v1/inventory/balances").json()
        assert bal_no["items"]
        for row in bal_no["items"]:
            assert "balanceValue" not in row
            assert "movingAverageUnitCost" not in row

        for endpoint in ("/api/v1/inventory/movements", "/api/v1/inventory/stock-ledger"):
            res = client.get(endpoint).json()
            assert res["items"]
            for row in res["items"]:
                assert "valueDelta" not in row
                assert "balanceValue" not in row
                assert "movingAverageUnitCost" not in row
