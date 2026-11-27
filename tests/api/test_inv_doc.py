"""P2-01 库存单据(入库、出库、调拨、红字冲销) 6 个接口全流程验收测试."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.inv_docs import (
    get_inventory_docs,
    get_inventory_docs_by_id,
    post_inventory_docs,
    post_inventory_docs_by_id_post,
    post_inventory_docs_by_id_reverse,
    post_inventory_transfers_by_id_post,
)
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    Approval,
    AuditLog,
    Batch,
    EntityEvent,
    EntityVersion,
    IamDataScopeRule,
    IamPermissionOverride,
    InventoryDoc,
    StockBalance,
    StockMovement,
    UserRole,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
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
        user = create_user(session, username=username, password="Doc-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission, effect in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect=effect,
                    reason="inv doc api test",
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


def _login(client: TestClient, username: str, password: str = "Doc-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_warehouses_and_batches(engine: Any) -> dict[str, UUID]:
    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    wh_a = Warehouse(
        id=uuid4(),
        name="华南A仓",
        kind="domestic",
        country="CN",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    wh_a2 = Warehouse(
        id=uuid4(),
        name="华南A2仓",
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
        name="美西B仓",
        kind="overseas",
        country="US",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    batch_1 = Batch(
        id=uuid4(),
        batch_no="B-DOC-001",
        internal_sku="SKU-DOC-01",
        expires_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add_all([wh_a, wh_a2, wh_b, batch_1])
    return {
        "wh_a": wh_a.id,
        "wh_a2": wh_a2.id,
        "wh_b": wh_b.id,
        "batch_1": batch_1.id,
    }


def _balance_snapshot(
    engine: Any, warehouse_id: UUID, internal_sku: str, batch_id: UUID | None
) -> tuple[int, int]:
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
            return 0, 0
        return bal.on_hand, to_amount_minor(bal.balance_amount_minor)


def test_inv_doc_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/inventory/docs",
            "get",
            get_inventory_docs,
            "InventoryDoc",
            "InventoryDoc.list",
            "stock_entry:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/docs",
            "post",
            post_inventory_docs,
            "InventoryDoc",
            "InventoryDoc.create",
            "stock_entry:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/docs/{id}",
            "get",
            get_inventory_docs_by_id,
            "InventoryDoc",
            "InventoryDoc.get",
            "stock_entry:read",
            "none",
            "none",
        ),
        (
            "/api/v1/inventory/docs/{id}/post",
            "post",
            post_inventory_docs_by_id_post,
            "InventoryDoc",
            "InventoryDoc.post",
            "stock_entry:write",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/transfers/{id}/post",
            "post",
            post_inventory_transfers_by_id_post,
            "InventoryDoc",
            "InventoryDoc.post",
            "stock_entry:write",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/inventory/docs/{id}/reverse",
            "post",
            post_inventory_docs_by_id_reverse,
            "InventoryDoc",
            "InventoryDoc.reverse",
            "stock_entry:cancel",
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


def test_inv_doc_auth_csrf_permissions_and_scopes(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)

    admin = _make_user(engine, f"doc-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    no_perm_name = f"doc-noperm-{uuid4().hex[:8]}"
    _make_user(engine, no_perm_name, roles=("customer_service",))

    wh_a_user = _make_user(
        engine,
        f"doc-wha-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(("stock_entry:cancel", "allow"), ("sku.cost:read", "deny")),
        warehouse_ids=[seeded["wh_a"], seeded["wh_a2"]],
        granter_id=admin.user_id,
    )
    empty_user = _make_user(
        engine,
        f"doc-empty-{uuid4().hex[:8]}",
        roles=("store_operator",),
        permissions=(
            ("stock_entry:read", "allow"),
            ("stock_entry:create", "allow"),
            ("stock_entry:write", "allow"),
            ("stock_entry:cancel", "allow"),
        ),
    )
    unimpl_user = _make_user(
        engine,
        f"doc-unimpl-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=(
            ("stock_entry:read", "allow"),
            ("stock_entry:create", "allow"),
            ("stock_entry:write", "allow"),
            ("stock_entry:cancel", "allow"),
        ),
    )

    in_wh_b_payload = {
        "kind": "in",
        "warehouseId": str(seeded["wh_b"]),
        "lines": [
            {
                "internalSku": "SKU-DOC-01",
                "qty": 5,
                "amount": {"amountMinor": 500_000, "currency": "CNY"},
            }
        ],
    }

    with TestClient(app) as client:
        # 1. 未登录 401
        missing_id = str(uuid4())
        assert client.get("/api/v1/inventory/docs").status_code == 401
        assert client.get(f"/api/v1/inventory/docs/{missing_id}").status_code == 401
        assert client.post("/api/v1/inventory/docs", json=in_wh_b_payload).status_code == 401
        assert client.post(f"/api/v1/inventory/docs/{missing_id}/post").status_code == 401
        assert client.post(f"/api/v1/inventory/transfers/{missing_id}/post").status_code == 401
        assert (
            client.post(
                f"/api/v1/inventory/docs/{missing_id}/reverse",
                json={"expectedVersion": 1, "reason": "未登录测试冲销"},
            ).status_code
            == 401
        )

        # 2. Cookie 登录且无/错 CSRF 被 _write_guard 拒绝 403 CSRF_INVALID
        csrf_no_perm = _login(client, no_perm_name)
        for path, body in (
            ("/api/v1/inventory/docs", in_wh_b_payload),
            (f"/api/v1/inventory/docs/{missing_id}/post", {}),
            (f"/api/v1/inventory/transfers/{missing_id}/post", {}),
            (
                f"/api/v1/inventory/docs/{missing_id}/reverse",
                {"expectedVersion": 1, "reason": "CSRF 缺失拦截测试"},
            ),
        ):
            r = client.post(path, json=body)
            assert r.status_code == 403
            assert r.json()["code"] == "CSRF_INVALID"

        # 3. 带有效 CSRF 但无权返回 404
        assert client.get("/api/v1/inventory/docs").status_code == 404
        assert client.get(f"/api/v1/inventory/docs/{missing_id}").status_code == 404
        for path, body in (
            ("/api/v1/inventory/docs", in_wh_b_payload),
            (f"/api/v1/inventory/docs/{missing_id}/post", {}),
            (f"/api/v1/inventory/transfers/{missing_id}/post", {}),
            (
                f"/api/v1/inventory/docs/{missing_id}/reverse",
                {"expectedVersion": 1, "reason": "无权限请求测试"},
            ),
        ):
            assert (
                client.post(path, headers={"X-CSRF-Token": csrf_no_perm}, json=body).status_code
                == 404
            )

        client.cookies.clear()

        # 4. 管理员创建在 wh_b 的入库单及跨范围调拨单 wh_a -> wh_b
        app.dependency_overrides[get_principal] = lambda: admin
        assert client.get(f"/api/v1/inventory/docs/{missing_id}").status_code == 404

        b_doc = client.post("/api/v1/inventory/docs", json=in_wh_b_payload)
        assert b_doc.status_code == 201, b_doc.text
        b_doc_id = b_doc.json()["id"]

        cross_tr = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "transfer",
                "sourceWarehouseId": str(seeded["wh_a"]),
                "destinationWarehouseId": str(seeded["wh_b"]),
                "lines": [{"internalSku": "SKU-DOC-01", "qty": 2, "batchId": "unbatched"}],
            },
        )
        assert cross_tr.status_code == 201, cross_tr.text
        cross_tr_id = cross_tr.json()["id"]

        # 系统在途仓直接建单拦截 422 KIND_TRANSIT_FORBIDDEN
        transit_in = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(TRANSIT_WAREHOUSE_ID),
                "lines": [
                    {
                        "internalSku": "SKU-DOC-01",
                        "qty": 1,
                        "amount": {"amountMinor": 100_000, "currency": "CNY"},
                    }
                ],
            },
        )
        assert transit_in.status_code == 422
        assert transit_in.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        transit_tr = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "transfer",
                "sourceWarehouseId": str(seeded["wh_a"]),
                "destinationWarehouseId": str(TRANSIT_WAREHOUSE_ID),
                "lines": [{"internalSku": "SKU-DOC-01", "qty": 1, "batchId": "unbatched"}],
            },
        )
        assert transit_tr.status_code == 422
        assert transit_tr.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 5. 部分仓库范围用户 (仅授权 wh_a, wh_a2, 且无 sku.cost:read)
        app.dependency_overrides[get_principal] = lambda: wh_a_user
        # 范围外写 -> 403 DATA_SCOPE_DENIED
        assert client.post("/api/v1/inventory/docs", json=in_wh_b_payload).status_code == 403
        # 调拨双仓缺一维即拒 -> 403 DATA_SCOPE_DENIED
        denied_tr = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "transfer",
                "sourceWarehouseId": str(seeded["wh_a"]),
                "destinationWarehouseId": str(seeded["wh_b"]),
                "lines": [{"internalSku": "SKU-DOC-01", "qty": 1, "batchId": "unbatched"}],
            },
        )
        assert denied_tr.status_code == 403
        assert denied_tr.json()["code"] == "DATA_SCOPE_DENIED"
        assert client.post(f"/api/v1/inventory/docs/{b_doc_id}/post").status_code == 403
        assert client.post(f"/api/v1/inventory/transfers/{cross_tr_id}/post").status_code == 403
        assert (
            client.post(
                f"/api/v1/inventory/docs/{b_doc_id}/reverse",
                json={"expectedVersion": 1, "reason": "越权冲销拦截验证"},
            ).status_code
            == 403
        )

        # 范围外单条读 -> 404
        assert client.get(f"/api/v1/inventory/docs/{b_doc_id}").status_code == 404
        assert client.get(f"/api/v1/inventory/docs/{cross_tr_id}").status_code == 404

        # 范围内创建 wh_a 入库与 wh_a -> wh_a2 调拨, 列表过滤 & sku.cost:read 裁剪
        a_in = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-DOC-01",
                        "qty": 5,
                        "amount": {"amountMinor": 500_000, "currency": "CNY"},
                    }
                ],
            },
        )
        assert a_in.status_code == 201
        a_in_id = a_in.json()["id"]
        assert "amount" not in a_in.json()["lines"][0]

        a_tr = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "transfer",
                "sourceWarehouseId": str(seeded["wh_a"]),
                "destinationWarehouseId": str(seeded["wh_a2"]),
                "lines": [{"internalSku": "SKU-DOC-01", "qty": 2, "batchId": "unbatched"}],
            },
        )
        assert a_tr.status_code == 201
        a_tr_id = a_tr.json()["id"]

        listed = client.get("/api/v1/inventory/docs")
        assert listed.status_code == 200
        assert listed.json()["total"] == 2
        assert {item["id"] for item in listed.json()["items"]} == {a_in_id, a_tr_id}
        detail_no_cost = client.get(f"/api/v1/inventory/docs/{a_in_id}").json()
        assert "amount" not in detail_no_cost["lines"][0]

        # 管理员拥有 sku.cost:read -> 详情返回 amount (万分位整数 CNY)
        app.dependency_overrides[get_principal] = lambda: admin
        detail_with_cost = client.get(f"/api/v1/inventory/docs/{a_in_id}").json()
        assert detail_with_cost["lines"][0]["amount"] == {"amountMinor": 500_000, "currency": "CNY"}

        # 6. 空仓库范围用户: 列表空、读 404、写 403
        app.dependency_overrides[get_principal] = lambda: empty_user
        empty_list = client.get("/api/v1/inventory/docs")
        assert empty_list.status_code == 200
        assert empty_list.json()["items"] == []
        assert empty_list.json()["total"] == 0
        assert client.get(f"/api/v1/inventory/docs/{a_in_id}").status_code == 404
        assert (
            client.post(
                "/api/v1/inventory/docs",
                json={
                    "kind": "in",
                    "warehouseId": str(seeded["wh_a"]),
                    "lines": [
                        {
                            "internalSku": "SKU-DOC-01",
                            "qty": 1,
                            "amount": {"amountMinor": 10_000, "currency": "CNY"},
                        }
                    ],
                },
            ).status_code
            == 403
        )

        # 7. 未实现维度 -> 403 SCOPE_DIMENSION_UNIMPLEMENTED
        app.dependency_overrides[get_principal] = lambda: unimpl_user
        for call in (
            lambda: client.get("/api/v1/inventory/docs"),
            lambda: client.get(f"/api/v1/inventory/docs/{a_in_id}"),
            lambda: client.post("/api/v1/inventory/docs", json=in_wh_b_payload),
            lambda: client.post(f"/api/v1/inventory/docs/{a_in_id}/post"),
            lambda: client.post(f"/api/v1/inventory/transfers/{a_tr_id}/post"),
            lambda: client.post(
                f"/api/v1/inventory/docs/{a_in_id}/reverse",
                json={"expectedVersion": 1, "reason": "未实现维度冲销检查"},
            ),
        ):
            res = call()
            assert res.status_code == 403
            assert res.json()["code"] == "DATA_SCOPE_DENIED"
            assert res.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"
    engine.dispose()


def test_inv_doc_inbound_outbound_moving_avg_and_negative_stock(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)
    admin = _make_user(engine, f"doc-io-{uuid4().hex[:8]}", roles=("owner_manager",))

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin

        # 1. 行结构校验: 入库缺 amount / 非 CNY / 出库带 amount / 出库缺 batchId
        missing_amt = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [{"internalSku": "SKU-A51", "qty": 10}],
            },
        )
        assert missing_amt.status_code == 422
        assert missing_amt.json()["details"]["rule"] == "AMOUNT_REQUIRED"

        bad_ccy = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-A51",
                        "qty": 10,
                        "amount": {"amountMinor": 100_000, "currency": "USD"},
                    }
                ],
            },
        )
        assert bad_ccy.status_code == 422

        out_with_amt = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "out",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-A51",
                        "qty": 4,
                        "batchId": "unbatched",
                        "amount": {"amountMinor": 100_000, "currency": "CNY"},
                    }
                ],
            },
        )
        assert out_with_amt.status_code == 422
        assert out_with_amt.json()["details"]["rule"] == "AMOUNT_NOT_ACCEPTED"

        out_no_batch = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "out",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [{"internalSku": "SKU-A51", "qty": 4}],
            },
        )
        assert out_no_batch.status_code == 422

        # 2. 07 A-5.1 算例: 入库 10 件 7,850,001 -> 过账
        in_resp = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-A51",
                        "qty": 10,
                        "amount": {"amountMinor": 7_850_001, "currency": "CNY"},
                    }
                ],
            },
        )
        assert in_resp.status_code == 201
        in_doc_id = in_resp.json()["id"]

        post_in = client.post(f"/api/v1/inventory/docs/{in_doc_id}/post")
        assert post_in.status_code == 200, post_in.text
        assert post_in.json()["status"] == "posted"
        assert post_in.json()["version"] == 2
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-A51", None) == (10, 7_850_001)

        # 重复过账已过账单据 -> 409 ILLEGAL_TRANSITION
        re_post = client.post(f"/api/v1/inventory/docs/{in_doc_id}/post")
        assert re_post.status_code == 409
        assert re_post.json()["code"] == "ILLEGAL_TRANSITION"

        # 3. 出库 4 件 -> 过账 (移动加权出库金额 3,140,000, 结存 6 件 4,710,001)
        out_resp = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "out",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [{"internalSku": "SKU-A51", "qty": 4, "batchId": "unbatched"}],
            },
        )
        assert out_resp.status_code == 201
        out_doc_id = out_resp.json()["id"]

        post_out = client.post(f"/api/v1/inventory/docs/{out_doc_id}/post")
        assert post_out.status_code == 200, post_out.text
        assert post_out.json()["status"] == "posted"
        assert post_out.json()["version"] == 2
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-A51", None) == (6, 4_710_001)

        out_detail = client.get(f"/api/v1/inventory/docs/{out_doc_id}").json()
        assert out_detail["lines"][0]["amount"] == {"amountMinor": 3_140_000, "currency": "CNY"}

        # 4. 负库存出库拦截 -> 422 NEGATIVE_STOCK_DENIED, 单据保持 draft, 结存保持 6 件
        over_out = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "out",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [{"internalSku": "SKU-A51", "qty": 7, "batchId": "unbatched"}],
            },
        )
        assert over_out.status_code == 201
        over_out_id = over_out.json()["id"]

        post_over = client.post(f"/api/v1/inventory/docs/{over_out_id}/post")
        assert post_over.status_code == 422
        assert post_over.json()["details"]["rule"] == "NEGATIVE_STOCK_DENIED"
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-A51", None) == (6, 4_710_001)
        with Session(engine) as fresh:
            row = fresh.get(InventoryDoc, UUID(over_out_id))
            assert row is not None and row.status == "draft" and row.version == 1
    engine.dispose()


def test_inv_doc_two_stage_transfer_and_conservation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)
    admin = _make_user(engine, f"doc-tr-{uuid4().hex[:8]}", roles=("owner_manager",))

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin

        # 先入库 10 件 batch_1 到 wh_a, 金额 7,850,001
        in_doc = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-DOC-01",
                        "qty": 10,
                        "batchId": str(seeded["batch_1"]),
                        "amount": {"amountMinor": 7_850_001, "currency": "CNY"},
                    }
                ],
            },
        ).json()
        assert client.post(f"/api/v1/inventory/docs/{in_doc['id']}/post").status_code == 200

        # 创建调拨单 wh_a -> wh_b, 4 件 batch_1
        tr_doc = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "transfer",
                "sourceWarehouseId": str(seeded["wh_a"]),
                "destinationWarehouseId": str(seeded["wh_b"]),
                "lines": [
                    {
                        "internalSku": "SKU-DOC-01",
                        "qty": 4,
                        "batchId": str(seeded["batch_1"]),
                    }
                ],
            },
        )
        assert tr_doc.status_code == 201, tr_doc.text
        tr_id = tr_doc.json()["id"]

        # 错走 /docs/{id}/post -> 422 TRANSFER_PATH_REQUIRED
        wrong_path = client.post(f"/api/v1/inventory/docs/{tr_id}/post")
        assert wrong_path.status_code == 422
        assert wrong_path.json()["details"]["rule"] == "TRANSFER_PATH_REQUIRED"

        # 非调拨单错走 /transfers/{id}/post -> 422
        wrong_in_path = client.post(f"/api/v1/inventory/transfers/{in_doc['id']}/post")
        assert wrong_in_path.status_code == 422

        # 第 1 次调拨过账: draft -> in_transit
        stage1 = client.post(
            f"/api/v1/inventory/transfers/{tr_id}/post",
            json={"expectedVersion": 1},
        )
        assert stage1.status_code == 200, stage1.text
        assert stage1.json()["status"] == "in_transit"
        assert stage1.json()["version"] == 2

        wh_a_bal = _balance_snapshot(engine, seeded["wh_a"], "SKU-DOC-01", seeded["batch_1"])
        transit_bal = _balance_snapshot(
            engine, TRANSIT_WAREHOUSE_ID, "SKU-DOC-01", seeded["batch_1"]
        )
        wh_b_bal = _balance_snapshot(engine, seeded["wh_b"], "SKU-DOC-01", seeded["batch_1"])
        assert wh_a_bal == (6, 4_710_001)
        assert transit_bal == (4, 3_140_000)
        assert wh_b_bal == (0, 0)
        assert wh_a_bal[0] + transit_bal[0] + wh_b_bal[0] == 10
        assert wh_a_bal[1] + transit_bal[1] + wh_b_bal[1] == 7_850_001

        # 第 2 次调拨过账: in_transit -> posted
        stage2 = client.post(
            f"/api/v1/inventory/transfers/{tr_id}/post",
            json={"expectedVersion": 2},
        )
        assert stage2.status_code == 200, stage2.text
        assert stage2.json()["status"] == "posted"
        assert stage2.json()["version"] == 3

        wh_a_bal2 = _balance_snapshot(engine, seeded["wh_a"], "SKU-DOC-01", seeded["batch_1"])
        transit_bal2 = _balance_snapshot(
            engine, TRANSIT_WAREHOUSE_ID, "SKU-DOC-01", seeded["batch_1"]
        )
        wh_b_bal2 = _balance_snapshot(engine, seeded["wh_b"], "SKU-DOC-01", seeded["batch_1"])
        assert wh_a_bal2 == (6, 4_710_001)
        assert transit_bal2 == (0, 0)
        assert wh_b_bal2 == (4, 3_140_000)
        assert wh_a_bal2[0] + transit_bal2[0] + wh_b_bal2[0] == 10
        assert wh_a_bal2[1] + transit_bal2[1] + wh_b_bal2[1] == 7_850_001

        # 第 3 次调拨过账 -> 409 ILLEGAL_TRANSITION
        stage3 = client.post(f"/api/v1/inventory/transfers/{tr_id}/post")
        assert stage3.status_code == 409
        assert stage3.json()["code"] == "ILLEGAL_TRANSITION"

        # 验证流水 source_type 准确记录
        with Session(engine) as fresh:
            mvs = list(
                fresh.scalars(
                    select(StockMovement)
                    .where(StockMovement.source_id == UUID(tr_id))
                    .order_by(StockMovement.posted_at.asc())
                )
            )
            assert {mv.source_type for mv in mvs} == {
                "inventory_doc_transfer_depart",
                "inventory_doc_transfer_in_transit",
                "inventory_doc_transfer_transit_out",
                "inventory_doc_transfer_arrive",
            }
    engine.dispose()


def test_inv_doc_reverse_full_order_only_and_rollback(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)
    admin = _make_user(engine, f"doc-rev-{uuid4().hex[:8]}", roles=("owner_manager",))

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin

        # 入库 10 件 7,850,001 -> 过账
        in_doc = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-DOC-01",
                        "qty": 10,
                        "batchId": str(seeded["batch_1"]),
                        "amount": {"amountMinor": 7_850_001, "currency": "CNY"},
                    }
                ],
            },
        ).json()
        assert client.post(f"/api/v1/inventory/docs/{in_doc['id']}/post").status_code == 200

        # 调拨 4 件 (金额 3,140,000) 到 wh_b 并完成两段过账
        tr_doc = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "transfer",
                "sourceWarehouseId": str(seeded["wh_a"]),
                "destinationWarehouseId": str(seeded["wh_b"]),
                "lines": [
                    {
                        "internalSku": "SKU-DOC-01",
                        "qty": 4,
                        "batchId": str(seeded["batch_1"]),
                    }
                ],
            },
        ).json()
        tr_id = tr_doc["id"]
        assert client.post(f"/api/v1/inventory/transfers/{tr_id}/post").status_code == 200
        assert client.post(f"/api/v1/inventory/transfers/{tr_id}/post").status_code == 200

        # 1. 拒绝部分冲销 (传入 lines) -> 422 PARTIAL_REVERSE_FORBIDDEN
        partial = client.post(
            f"/api/v1/inventory/docs/{tr_id}/reverse",
            json={
                "expectedVersion": 3,
                "reason": "尝试部分冲销拦截",
                "lines": [{"internalSku": "SKU-DOC-01", "qty": 2}],
            },
        )
        assert partial.status_code == 422
        assert partial.json()["details"]["rule"] == "PARTIAL_REVERSE_FORBIDDEN"

        # 2. 版本冲突 -> 409 CONFLICT_VERSION
        conflict = client.post(
            f"/api/v1/inventory/docs/{tr_id}/reverse",
            json={"expectedVersion": 2, "reason": "版本号冲突测试"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "CONFLICT_VERSION"

        # 3. 即使 wh_a 后来又入库了不同单价, 红字冲销仍按原单金额 3,140,000 全额反向
        in2 = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-DOC-01",
                        "qty": 2,
                        "batchId": str(seeded["batch_1"]),
                        "amount": {"amountMinor": 4_000_000, "currency": "CNY"},
                    }
                ],
            },
        ).json()
        assert client.post(f"/api/v1/inventory/docs/{in2['id']}/post").status_code == 200
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-DOC-01", seeded["batch_1"]) == (
            8,
            8_710_001,
        )

        rev_tr = client.post(
            f"/api/v1/inventory/docs/{tr_id}/reverse",
            json={"expectedVersion": 3, "reason": "调拨错误整单红字冲回"},
        )
        assert rev_tr.status_code == 200, rev_tr.text
        assert rev_tr.json()["status"] == "reversed"
        assert rev_tr.json()["version"] == 4
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-DOC-01", seeded["batch_1"]) == (
            12,
            11_850_001,
        )
        assert _balance_snapshot(engine, TRANSIT_WAREHOUSE_ID, "SKU-DOC-01", seeded["batch_1"]) == (
            0,
            0,
        )
        assert _balance_snapshot(engine, seeded["wh_b"], "SKU-DOC-01", seeded["batch_1"]) == (0, 0)

        # 重复冲销 -> 409 ILLEGAL_TRANSITION
        re_rev = client.post(
            f"/api/v1/inventory/docs/{tr_id}/reverse",
            json={"expectedVersion": 4, "reason": "重复冲销拦截测试"},
        )
        assert re_rev.status_code == 409
        assert re_rev.json()["code"] == "ILLEGAL_TRANSITION"

        # 4. 冲销致负库存拒绝并完整回滚: in2 (2件) 先被全部出库, 再冲销 in2 必须拒绝
        out_consume = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "out",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-DOC-01",
                        "qty": 11,
                        "batchId": str(seeded["batch_1"]),
                    }
                ],
            },
        ).json()
        assert client.post(f"/api/v1/inventory/docs/{out_consume['id']}/post").status_code == 200
        before_neg_bal = _balance_snapshot(engine, seeded["wh_a"], "SKU-DOC-01", seeded["batch_1"])
        assert before_neg_bal[0] == 1

        # 冲销 in2 (2件 > 剩余 1件) -> 422 NEGATIVE_STOCK_DENIED 且全部回滚
        rev_fail = client.post(
            f"/api/v1/inventory/docs/{in2['id']}/reverse",
            json={"expectedVersion": 2, "reason": "余额不足时冲销必须拒绝"},
        )
        assert rev_fail.status_code == 422
        assert rev_fail.json()["details"]["rule"] == "NEGATIVE_STOCK_DENIED"
        assert (
            _balance_snapshot(engine, seeded["wh_a"], "SKU-DOC-01", seeded["batch_1"])
            == before_neg_bal
        )
        with Session(engine) as fresh:
            in2_row = fresh.get(InventoryDoc, UUID(in2["id"]))
            assert in2_row is not None and in2_row.status == "posted" and in2_row.version == 2
            rev_count = fresh.scalar(
                select(func.count())
                .select_from(StockMovement)
                .where(
                    StockMovement.source_id == UUID(in2["id"]),
                    StockMovement.source_type == "inventory_doc_reverse",
                )
            )
            assert rev_count == 0
    engine.dispose()


def test_inv_doc_ai_medium_undo_and_high_approval_flow(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)

    admin = _make_user(engine, f"doc-ap-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    approver = _make_user(
        engine,
        f"doc-ap-fin-{uuid4().hex[:8]}",
        roles=("finance",),
        permissions=(("approval:approve", "allow"),),
    )
    human_wh = _make_user(
        engine,
        f"doc-ap-wh-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(
            ("stock_entry:cancel", "allow"),
            ("agent_suggestion:create", "allow"),
            ("agent_suggestion:read", "allow"),
        ),
        warehouse_ids=[seeded["wh_a"]],
        granter_id=admin.user_id,
    )
    agent = Principal(
        user_id=human_wh.user_id,
        roles=human_wh.roles,
        actor_type=ActorType.AGENT,
        agent_id="invdoc-agent",
        on_behalf_of=human_wh.user_id,
        delegation_id="dlg-doc-1",
        channel="mcp",
    )

    # 配置 InventoryDoc 高风险审批规则
    with Session(engine) as session, session.begin():
        session.add(
            WorkflowRule(
                approval_type="inventorydoc",
                version=1,
                steps_json=[{"kind": "role", "role": "finance"}],
                enabled=True,
                updated_by=admin.user_id,
                updated_at=datetime.now(UTC),
            )
        )

    with TestClient(app) as client:
        # 1. InventoryDoc.create (medium): AI 自动执行并可用 undo 撤销草稿
        app.dependency_overrides[get_principal] = lambda: agent
        undo_target_create = client.post(
            "/api/v1/inventory/docs",
            headers={"Idempotency-Key": "ag-doc-c-undo", "X-Request-ID": "req-doc-c-undo"},
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-AI-01",
                        "qty": 3,
                        "amount": {"amountMinor": 300_000, "currency": "CNY"},
                    }
                ],
            },
        )
        assert undo_target_create.status_code == 201, undo_target_create.text
        undo_doc_id = UUID(undo_target_create.json()["id"])
        undo_id = undo_target_create.json()["undoId"]

        # 创建另一张用于审批过账/冲销的入库单
        post_target_create = client.post(
            "/api/v1/inventory/docs",
            headers={"Idempotency-Key": "ag-doc-c-post", "X-Request-ID": "req-doc-c-post"},
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-AI-01",
                        "qty": 5,
                        "amount": {"amountMinor": 500_000, "currency": "CNY"},
                    }
                ],
            },
        )
        assert post_target_create.status_code == 201
        post_doc_id = UUID(post_target_create.json()["id"])
        post_doc_undo_id = post_target_create.json()["undoId"]

        # 真人查看每日摘要并撤销第一张草稿
        app.dependency_overrides[get_principal] = lambda: human_wh
        summary = client.get("/api/v1/agent/daily-summary")
        assert summary.status_code == 200
        assert summary.json()["count"] == 2

        undone = client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
        assert undone.status_code == 200, undone.text
        assert undone.json()["undone"] is True
        with Session(engine) as fresh:
            row = fresh.get(InventoryDoc, undo_doc_id)
            assert row is not None and row.status == "cancelled" and row.version == 2

        # 2. InventoryDoc.post (high): AI 发起进待审, 审批前业务单据与库存结存保持不变
        app.dependency_overrides[get_principal] = lambda: agent
        post_submit = client.post(
            f"/api/v1/inventory/docs/{post_doc_id}/post",
            headers={"Idempotency-Key": "ag-doc-post-1", "X-Request-ID": "req-doc-post-1"},
            json={"expectedVersion": 1, "comment": "AI提请过账"},
        )
        assert post_submit.status_code == 200, post_submit.text
        assert post_submit.json()["applied"] is False
        assert post_submit.json()["status"] == "pending"
        post_approval_id = post_submit.json()["approvalId"]

        # 审批前验证单据仍是 draft 且库存为 0
        with Session(engine) as fresh:
            row = fresh.get(InventoryDoc, post_doc_id)
            assert row is not None and row.status == "draft" and row.version == 1
            assert _balance_snapshot(engine, seeded["wh_a"], "SKU-AI-01", None) == (0, 0)

        # 审批人审批通过 -> 生效并记账
        app.dependency_overrides[get_principal] = lambda: approver
        decided_post = client.post(
            f"/api/v1/approvals/{post_approval_id}/decide",
            headers={"Idempotency-Key": "ap-decide-post-1", "X-Request-ID": "req-ap-post-1"},
            json={"decision": "approve", "comment": "准予过账"},
        )
        assert decided_post.status_code == 200, decided_post.text
        assert decided_post.json()["status"] == "approved"
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-AI-01", None) == (5, 500_000)
        with Session(engine) as fresh:
            row = fresh.get(InventoryDoc, post_doc_id)
            assert row is not None and row.status == "posted" and row.version == 2
            # 单据已过账升版后, 原 create 的 undoId 撤销被版本冲突拒绝 409
            app.dependency_overrides[get_principal] = lambda: human_wh
            assert (
                client.post(f"/api/v1/agent/suggestions/{post_doc_undo_id}/undo").status_code == 409
            )

        # 3. InventoryDoc.reverse (high): AI 发起红字冲销进待审, 审批前不变, 审批通过后冲销
        app.dependency_overrides[get_principal] = lambda: agent
        rev_submit = client.post(
            f"/api/v1/inventory/docs/{post_doc_id}/reverse",
            headers={"Idempotency-Key": "ag-doc-rev-1", "X-Request-ID": "req-doc-rev-1"},
            json={"expectedVersion": 2, "reason": "AI 申请红字冲销该入库单"},
        )
        assert rev_submit.status_code == 200, rev_submit.text
        assert rev_submit.json()["applied"] is False
        assert rev_submit.json()["status"] == "pending"
        rev_approval_id = rev_submit.json()["approvalId"]

        with Session(engine) as fresh:
            row = fresh.get(InventoryDoc, post_doc_id)
            assert row is not None and row.status == "posted" and row.version == 2
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-AI-01", None) == (5, 500_000)

        app.dependency_overrides[get_principal] = lambda: approver
        decided_rev = client.post(
            f"/api/v1/approvals/{rev_approval_id}/decide",
            headers={"Idempotency-Key": "ap-decide-rev-1", "X-Request-ID": "req-ap-rev-1"},
            json={"decision": "approve", "comment": "准予红字冲销"},
        )
        assert decided_rev.status_code == 200, decided_rev.text
        assert decided_rev.json()["status"] == "approved"
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-AI-01", None) == (0, 0)

        # 4. boundVersion 冲突回滚校验: 单据在库内升版后, decide 拒绝 409 且审批单保持 pending
        app.dependency_overrides[get_principal] = lambda: agent
        stale_doc = client.post(
            "/api/v1/inventory/docs",
            json={
                "kind": "in",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": "SKU-AI-01",
                        "qty": 2,
                        "amount": {"amountMinor": 200_000, "currency": "CNY"},
                    }
                ],
            },
        ).json()
        stale_submit = client.post(
            f"/api/v1/inventory/docs/{stale_doc['id']}/post",
            json={"expectedVersion": 1},
        ).json()
        with Session(engine) as session, session.begin():
            s_row = session.get(InventoryDoc, UUID(stale_doc["id"]))
            assert s_row is not None
            s_row.version = 99
        app.dependency_overrides[get_principal] = lambda: approver
        stale_decide = client.post(
            f"/api/v1/approvals/{stale_submit['approvalId']}/decide",
            json={"decision": "approve", "comment": "版本已漂移"},
        )
        assert stale_decide.status_code == 409
        assert stale_decide.json()["code"] == "CONFLICT_VERSION"
        with Session(engine) as fresh:
            ap = fresh.get(Approval, UUID(stale_submit["approvalId"]))
            assert ap is not None and ap.state == "pending"

    # 5. 全新 Session 校验审计、版本、事件与撤销记录
    with Session(engine) as fresh:
        row = fresh.get(InventoryDoc, post_doc_id)
        assert row is not None and row.status == "reversed" and row.version == 3
        create_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.action == "InventoryDoc.create",
                AuditLog.request_id == "req-doc-c-post",
            )
        )
        assert create_audit is not None
        assert create_audit.actor_type == "agent"
        assert create_audit.on_behalf_of == str(human_wh.user_id)
        assert create_audit.request_id == "req-doc-c-post"

        post_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.action == "InventoryDoc.post",
                AuditLog.approval_id == UUID(post_approval_id),
            )
        )
        assert post_audit is not None
        assert post_audit.actor_type == "agent"
        assert post_audit.on_behalf_of == str(human_wh.user_id)

        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityVersion)
                .where(
                    EntityVersion.entity_type == "InventoryDoc",
                    EntityVersion.entity_id == str(post_doc_id),
                )
            )
            == 3
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(EntityEvent)
                .where(
                    EntityEvent.entity_type == "InventoryDoc",
                    EntityEvent.entity_id == str(post_doc_id),
                    EntityEvent.event_type == "approval.decided",
                )
            )
            == 2
        )
        assert (
            fresh.scalar(
                select(func.count())
                .select_from(AgentUndo)
                .where(AgentUndo.entity_type == "InventoryDoc")
            )
            == 3
        )
    engine.dispose()


def test_inv_doc_idempotency_isolation_conflict_and_permission_revoke(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_warehouses_and_batches(engine)
    now = datetime.now(UTC)

    user_a = _make_user(
        engine,
        f"doc-idem-a-{uuid4().hex[:8]}",
        permissions=(
            ("stock_entry:read", "allow"),
            ("stock_entry:create", "allow"),
            ("stock_entry:write", "allow"),
            ("stock_entry:cancel", "allow"),
        ),
    )
    user_b = _make_user(
        engine,
        f"doc-idem-b-{uuid4().hex[:8]}",
        permissions=(
            ("stock_entry:read", "allow"),
            ("stock_entry:create", "allow"),
            ("stock_entry:write", "allow"),
            ("stock_entry:cancel", "allow"),
        ),
    )
    with Session(engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                name="doc-idem-all-wh",
                entity="*",
                scope_type="all",
                values=[],
                updated_at=now,
            )
        )

    create_body = {
        "kind": "in",
        "warehouseId": str(seeded["wh_a"]),
        "lines": [
            {
                "internalSku": "SKU-IDEM-01",
                "qty": 5,
                "amount": {"amountMinor": 500_000, "currency": "CNY"},
            }
        ],
    }

    with TestClient(app) as client:
        # 1. A 创建单据 & 同键同体回放
        app.dependency_overrides[get_principal] = lambda: user_a
        c1 = client.post(
            "/api/v1/inventory/docs",
            headers={"Idempotency-Key": "doc-create-k1"},
            json=create_body,
        )
        assert c1.status_code == 201, c1.text
        c_replay = client.post(
            "/api/v1/inventory/docs",
            headers={"Idempotency-Key": "doc-create-k1"},
            json=create_body,
        )
        assert c_replay.status_code == 201
        assert c_replay.json() == c1.json()

        # 2. A 同键不同体 -> 409
        c_mismatch = client.post(
            "/api/v1/inventory/docs",
            headers={"Idempotency-Key": "doc-create-k1"},
            json={
                **create_body,
                "lines": [
                    {
                        "internalSku": "SKU-IDEM-02",
                        "qty": 5,
                        "amount": {"amountMinor": 500_000, "currency": "CNY"},
                    }
                ],
            },
        )
        assert c_mismatch.status_code == 409
        assert c_mismatch.json()["code"] in {"IDEMPOTENCY_CONFLICT", "IDEMPOTENCY_REPLAY_MISMATCH"}

        # 3. B 使用相同键独立执行, 不回放 A 的 id
        app.dependency_overrides[get_principal] = lambda: user_b
        c_other = client.post(
            "/api/v1/inventory/docs",
            headers={"Idempotency-Key": "doc-create-k1"},
            json=create_body,
        )
        assert c_other.status_code == 201
        assert c_other.json()["id"] != c1.json()["id"]

        # 4. A 过账 & 冲销幂等回放
        app.dependency_overrides[get_principal] = lambda: user_a
        doc_a_id = c1.json()["id"]
        p1 = client.post(
            f"/api/v1/inventory/docs/{doc_a_id}/post",
            headers={"Idempotency-Key": "doc-post-k1"},
            json={"expectedVersion": 1},
        )
        assert p1.status_code == 200
        p_replay = client.post(
            f"/api/v1/inventory/docs/{doc_a_id}/post",
            headers={"Idempotency-Key": "doc-post-k1"},
            json={"expectedVersion": 1},
        )
        assert p_replay.status_code == 200
        assert p_replay.json() == p1.json()
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-IDEM-01", None) == (5, 500_000)

        rev_body = {"expectedVersion": 2, "reason": "幂等冲销回放测试"}
        r1 = client.post(
            f"/api/v1/inventory/docs/{doc_a_id}/reverse",
            headers={"Idempotency-Key": "doc-rev-k1"},
            json=rev_body,
        )
        assert r1.status_code == 200
        r_replay = client.post(
            f"/api/v1/inventory/docs/{doc_a_id}/reverse",
            headers={"Idempotency-Key": "doc-rev-k1"},
            json=rev_body,
        )
        assert r_replay.status_code == 200
        assert r_replay.json() == r1.json()
        assert _balance_snapshot(engine, seeded["wh_a"], "SKU-IDEM-01", None) == (0, 0)

        # 5. 收回 A 权限后回放 -> 404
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

        assert (
            client.post(
                "/api/v1/inventory/docs",
                headers={"Idempotency-Key": "doc-create-k1"},
                json=create_body,
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/inventory/docs/{doc_a_id}/post",
                headers={"Idempotency-Key": "doc-post-k1"},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/inventory/docs/{doc_a_id}/reverse",
                headers={"Idempotency-Key": "doc-rev-k1"},
                json=rev_body,
            ).status_code
            == 404
        )
    engine.dispose()
