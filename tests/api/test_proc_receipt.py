"""P2-02-receipt 采购收货 2 接口、仓库范围、部分/全收分摊、高风险审批与幂等测试。"""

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
from crosserp.api.routers.proc_receipts import (
    get_procurement_receipts,
    post_procurement_receipts,
)
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Approval,
    AuditLog,
    Brand,
    Category,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    Sku,
    StockBalance,
    StockMovement,
    Store,
    Supplier,
    UserRole,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

_RECEIPT_PERMISSIONS = (
    "purchase_receipt:read",
    "purchase_receipt:submit",
    "purchase_order:read",
    "purchase_order:create",
    "purchase_order:submit",
)


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    warehouse_ids: tuple[UUID, ...] = (),
    granter_id: UUID | None = None,
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(session, username=username, password="Receipt-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="receipt api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        if warehouse_ids:
            grant_by = user.id if granter_id is None else granter_id
            for wh_id in warehouse_ids:
                session.add(
                    UserWarehouseGrant(
                        user_id=user.id,
                        warehouse_id=wh_id,
                        granted_by=grant_by,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(client: TestClient, username: str, password: str = "Receipt-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_receipt_fixtures(engine: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    wh_a = uuid4()
    wh_b = uuid4()
    wh_transit = uuid4()
    sup_id = uuid4()
    store_id = uuid4()
    brand_id = uuid4()
    category_id = uuid4()

    with Session(engine) as session, session.begin():
        session.add_all(
            [
                Warehouse(
                    id=wh_a,
                    name="华东收货仓A",
                    kind="domestic",
                    country="CN",
                    owner="ops",
                    status="active",
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Warehouse(
                    id=wh_b,
                    name="华南收货仓B",
                    kind="overseas",
                    country="US",
                    owner="ops",
                    status="active",
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Warehouse(
                    id=wh_transit,
                    name="收货自定义在途仓",
                    kind="transit",
                    country="CN",
                    owner="ops",
                    status="active",
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Supplier(
                    id=sup_id,
                    name="收货测试供应商",
                    currency="USD",
                    status="active",
                    tax_id=None,
                    bank_account=None,
                    aliases_json=[],
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Store(
                    id=store_id,
                    platform="amazon",
                    marketplace="US",
                    name="收货测试店铺",
                    currency="USD",
                ),
                Brand(
                    id=brand_id,
                    name="收货测试品牌",
                    active=True,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Category(
                    id=category_id,
                    name="收货测试类目",
                    active=True,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                Sku(
                    id=uuid4(),
                    store_id=store_id,
                    platform_sku="AMZ-REC-001",
                    internal_sku="SKU-REC-001",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="收货测试商品1",
                    active=True,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store_id,
                    platform_sku="AMZ-REC-002",
                    internal_sku="SKU-REC-002",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="收货测试商品2",
                    active=True,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store_id,
                    platform_sku="AMZ-REC-003",
                    internal_sku="SKU-REC-003",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="收货测试商品3",
                    active=True,
                ),
            ]
        )

    return {
        "wh_a": wh_a,
        "wh_b": wh_b,
        "wh_transit": wh_transit,
        "sup_id": sup_id,
        "sku1": "SKU-REC-001",
        "sku2": "SKU-REC-002",
        "sku3": "SKU-REC-003",
    }


def _create_and_approve_po(
    client: TestClient,
    app: Any,
    principal: Principal,
    *,
    supplier_id: UUID,
    warehouse_id: UUID | None,
    currency: str,
    rate: str | None,
    lines: list[dict[str, Any]],
) -> dict[str, Any]:
    app.dependency_overrides[get_principal] = lambda: principal
    body: dict[str, Any] = {
        "supplierId": str(supplier_id),
        "currency": currency,
        "lines": lines,
    }
    if warehouse_id is not None:
        body["warehouseId"] = str(warehouse_id)
    if rate is not None:
        body["rate"] = rate
    created = client.post("/api/v1/procurement/orders", json=body)
    assert created.status_code == 201, created.text
    po_id = created.json()["id"]
    submitted = client.post(
        f"/api/v1/procurement/orders/{po_id}/submit",
        json={"expectedVersion": 1},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "approved"
    return dict(submitted.json())


def test_proc_receipt_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/procurement/receipts",
            "get",
            get_procurement_receipts,
            "PurchaseReceipt",
            "PurchaseReceipt.list",
            "purchase_receipt:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/procurement/receipts",
            "post",
            post_procurement_receipts,
            "PurchaseReceipt",
            "PurchaseReceipt.create",
            "purchase_receipt:submit",
            "high",
            "dispatcher",
            "200",
        ),
    ]
    for path, method, endpoint, entity, action, permission, risk_tier, idem, status_key in expected:
        actual_x = generated[path][method]["x-crosserp"]
        draft_x = draft_paths[path][method]["x-crosserp"]
        meta = ENDPOINT_METADATA[endpoint]
        assert actual_x["entity"] == entity == draft_x["entity"] == meta.entity
        assert actual_x["action"] == action == draft_x["action"] == meta.action
        assert actual_x["permission"] == permission == draft_x["permission"] == meta.permission
        assert actual_x["riskTier"] == risk_tier == draft_x["riskTier"] == meta.risk_tier
        assert meta.idempotency == idem
        assert status_key in generated[path][method]["responses"]
        assert status_key in draft_paths[path][method]["responses"]
    app.state.database_engine.dispose()


def test_proc_receipt_auth_csrf_permissions_validation_and_transit_rules(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_receipt_fixtures(engine)
    admin_name = f"rec-admin-{uuid4().hex[:8]}"
    viewer_name = f"rec-view-{uuid4().hex[:8]}"
    admin = _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, viewer_name, roles=("external_viewer",))

    with TestClient(app) as client:
        approved_po = _create_and_approve_po(
            client,
            app,
            admin,
            supplier_id=seeded["sup_id"],
            warehouse_id=seeded["wh_a"],
            currency="CNY",
            rate=None,
            lines=[
                {
                    "internalSku": seeded["sku1"],
                    "qty": 3,
                    "unitPrice": "10",
                    "expectedAt": "2026-12-05T00:00:00Z",
                }
            ],
        )
        draft_po = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_id"]),
                "currency": "CNY",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 2,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-05T00:00:00Z",
                    }
                ],
            },
        )
        assert draft_po.status_code == 201
        draft_po_id = draft_po.json()["id"]

        app.dependency_overrides.clear()
        valid_body = {
            "poId": approved_po["id"],
            "warehouseId": str(seeded["wh_a"]),
            "purchaseOrderExpectedVersion": approved_po["version"],
            "occurredAt": "2026-11-28T08:00:00+08:00",
            "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
        }

        # 1. 未登录 401
        assert client.get("/api/v1/procurement/receipts").status_code == 401
        assert client.post("/api/v1/procurement/receipts", json=valid_body).status_code == 401

        # 2. 无权 404
        csrf_viewer = _login(client, viewer_name)
        assert client.get("/api/v1/procurement/receipts").status_code == 404
        assert (
            client.post(
                "/api/v1/procurement/receipts",
                headers={"X-CSRF-Token": csrf_viewer},
                json=valid_body,
            ).status_code
            == 404
        )

        # 3. Cookie 登录缺 CSRF -> 403 CSRF_INVALID
        csrf_admin = _login(client, admin_name)
        no_csrf = client.post("/api/v1/procurement/receipts", json=valid_body)
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "CSRF_INVALID"

        # 4. extra="forbid" / 重复 SKU / 非法时间戳 -> 422
        for bad_body in (
            {**valid_body, "total": {"amountMinor": 100, "currency": "CNY"}},
            {
                **valid_body,
                "lines": [
                    {"internalSku": seeded["sku1"], "qty": 1, "lineAmount": 100},
                ],
            },
            {
                **valid_body,
                "lines": [
                    {"internalSku": seeded["sku1"], "qty": 1},
                    {"internalSku": seeded["sku1"], "qty": 1},
                ],
            },
            {**valid_body, "occurredAt": 1700000000},
            {**valid_body, "occurredAt": "1700000000"},
            {**valid_body, "occurredAt": True},
            {**valid_body, "occurredAt": "2026-11-28T08:00:00"},
        ):
            bad_resp = client.post(
                "/api/v1/procurement/receipts",
                headers={"X-CSRF-Token": csrf_admin},
                json=bad_body,
            )
            assert bad_resp.status_code == 422, bad_resp.text

        # 5. 不存在 PO / 不存在仓库 -> 404
        assert (
            client.post(
                "/api/v1/procurement/receipts",
                headers={"X-CSRF-Token": csrf_admin},
                json={**valid_body, "poId": str(uuid4())},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/procurement/receipts",
                headers={"X-CSRF-Token": csrf_admin},
                json={**valid_body, "warehouseId": str(uuid4())},
            ).status_code
            == 404
        )

        # 6. transit 仓库 -> 422 KIND_TRANSIT_FORBIDDEN
        for transit_id in (TRANSIT_WAREHOUSE_ID, seeded["wh_transit"]):
            tr_resp = client.post(
                "/api/v1/procurement/receipts",
                headers={"X-CSRF-Token": csrf_admin},
                json={**valid_body, "warehouseId": str(transit_id)},
            )
            assert tr_resp.status_code == 422, tr_resp.text
            assert tr_resp.json()["code"] == "VALIDATION_FAILED"
            assert tr_resp.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 7. PO 绑定仓库与收货仓库不一致 -> 422 VALIDATION_FAILED
        mismatch_resp = client.post(
            "/api/v1/procurement/receipts",
            headers={"X-CSRF-Token": csrf_admin},
            json={**valid_body, "warehouseId": str(seeded["wh_b"])},
        )
        assert mismatch_resp.status_code == 422, mismatch_resp.text
        assert mismatch_resp.json()["code"] == "VALIDATION_FAILED"

        # 8. 草稿 PO 不可收货 -> 409 ILLEGAL_TRANSITION; SKU 不在 PO -> 422
        draft_resp = client.post(
            "/api/v1/procurement/receipts",
            headers={"X-CSRF-Token": csrf_admin},
            json={**valid_body, "poId": draft_po_id, "purchaseOrderExpectedVersion": 1},
        )
        assert draft_resp.status_code == 409, draft_resp.text
        assert draft_resp.json()["code"] == "ILLEGAL_TRANSITION"

        unknown_sku_resp = client.post(
            "/api/v1/procurement/receipts",
            headers={"X-CSRF-Token": csrf_admin},
            json={**valid_body, "lines": [{"internalSku": seeded["sku3"], "qty": 1}]},
        )
        assert unknown_sku_resp.status_code == 422, unknown_sku_resp.text
        assert unknown_sku_resp.json()["code"] == "VALIDATION_FAILED"

    engine.dispose()


def test_proc_receipt_unimplemented_dimension_and_warehouse_scope(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_receipt_fixtures(engine)

    admin = _make_user(engine, f"rec-sc-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    purchaser = _make_user(
        engine,
        f"rec-purchaser-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=_RECEIPT_PERMISSIONS,
    )
    dept_user = _make_user(
        engine,
        f"rec-dept-{uuid4().hex[:8]}",
        roles=("operations_manager",),
        permissions=_RECEIPT_PERMISSIONS,
    )
    empty_wh_user = _make_user(
        engine,
        f"rec-empty-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RECEIPT_PERMISSIONS,
    )
    wh_a_user = _make_user(
        engine,
        f"rec-wha-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RECEIPT_PERMISSIONS,
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    wh_b_user = _make_user(
        engine,
        f"rec-whb-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RECEIPT_PERMISSIONS,
        warehouse_ids=(seeded["wh_b"],),
        granter_id=admin.user_id,
    )

    with TestClient(app) as client:
        po_a = _create_and_approve_po(
            client,
            app,
            admin,
            supplier_id=seeded["sup_id"],
            warehouse_id=seeded["wh_a"],
            currency="CNY",
            rate=None,
            lines=[
                {
                    "internalSku": seeded["sku1"],
                    "qty": 2,
                    "unitPrice": "10",
                    "expectedAt": "2026-12-01T00:00:00Z",
                }
            ],
        )
        po_b = _create_and_approve_po(
            client,
            app,
            admin,
            supplier_id=seeded["sup_id"],
            warehouse_id=seeded["wh_b"],
            currency="CNY",
            rate=None,
            lines=[
                {
                    "internalSku": seeded["sku2"],
                    "qty": 2,
                    "unitPrice": "15",
                    "expectedAt": "2026-12-01T00:00:00Z",
                }
            ],
        )
        po_unbound = _create_and_approve_po(
            client,
            app,
            admin,
            supplier_id=seeded["sup_id"],
            warehouse_id=None,
            currency="CNY",
            rate=None,
            lines=[
                {
                    "internalSku": seeded["sku1"],
                    "qty": 2,
                    "unitPrice": "20",
                    "expectedAt": "2026-12-01T00:00:00Z",
                }
            ],
        )

        # 先在 wh_a 与 wh_b 各收一笔用于列表范围过滤验证
        rec_a = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po_a["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_a["version"],
                "occurredAt": "2026-11-28T01:00:00Z",
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert rec_a.status_code == 200, rec_a.text
        rec_b = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po_b["id"],
                "warehouseId": str(seeded["wh_b"]),
                "purchaseOrderExpectedVersion": po_b["version"],
                "occurredAt": "2026-11-28T02:00:00Z",
                "lines": [{"internalSku": seeded["sku2"], "qty": 1}],
            },
        )
        assert rec_b.status_code == 200, rec_b.text

        # 1. 未实现维度 (purchaser / department) -> 403 SCOPE_DIMENSION_UNIMPLEMENTED
        for bad_principal in (purchaser, dept_user):
            app.dependency_overrides[get_principal] = lambda p=bad_principal: p
            g_resp = client.get("/api/v1/procurement/receipts")
            assert g_resp.status_code == 403
            assert g_resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert g_resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

            p_resp = client.post(
                "/api/v1/procurement/receipts",
                json={
                    "poId": po_a["id"],
                    "warehouseId": str(seeded["wh_a"]),
                    "purchaseOrderExpectedVersion": 3,
                    "occurredAt": "2026-11-28T03:00:00Z",
                    "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                },
            )
            assert p_resp.status_code == 403
            assert p_resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert p_resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 2. 空仓范围: 列表为空, 写入 403 DATA_SCOPE_DENIED (即使 PO 未绑仓)
        app.dependency_overrides[get_principal] = lambda: empty_wh_user
        empty_list = client.get("/api/v1/procurement/receipts")
        assert empty_list.status_code == 200
        assert empty_list.json() == {"items": [], "page": 1, "pageSize": 20, "total": 0}

        empty_write = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po_unbound["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_unbound["version"],
                "occurredAt": "2026-11-28T03:00:00Z",
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert empty_write.status_code == 403
        assert empty_write.json()["code"] == "DATA_SCOPE_DENIED"

        # 3. 范围受限用户列表只见授权仓, 跨仓写入返回 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: wh_a_user
        list_a = client.get("/api/v1/procurement/receipts")
        assert list_a.status_code == 200
        assert list_a.json()["total"] == 1
        assert [item["id"] for item in list_a.json()["items"]] == [rec_a.json()["id"]]

        cross_write = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po_b["id"],
                "warehouseId": str(seeded["wh_b"]),
                "purchaseOrderExpectedVersion": 3,
                "occurredAt": "2026-11-28T03:00:00Z",
                "lines": [{"internalSku": seeded["sku2"], "qty": 1}],
            },
        )
        assert cross_write.status_code == 403
        assert cross_write.json()["code"] == "DATA_SCOPE_DENIED"

        app.dependency_overrides[get_principal] = lambda: wh_b_user
        list_b = client.get("/api/v1/procurement/receipts")
        assert list_b.status_code == 200
        assert list_b.json()["total"] == 1
        assert [item["id"] for item in list_b.json()["items"]] == [rec_b.json()["id"]]

        # 全范围用户列表 + q 搜索 + sort 排序
        app.dependency_overrides[get_principal] = lambda: admin
        list_all = client.get("/api/v1/procurement/receipts", params={"sort": "occurredAt"})
        assert list_all.status_code == 200
        assert [item["id"] for item in list_all.json()["items"]] == [
            rec_a.json()["id"],
            rec_b.json()["id"],
        ]
        q_res = client.get("/api/v1/procurement/receipts", params={"q": seeded["sku2"]})
        assert q_res.status_code == 200
        assert [item["id"] for item in q_res.json()["items"]] == [rec_b.json()["id"]]
        assert client.get("/api/v1/procurement/receipts", params={"sort": "bad"}).status_code == 422

    engine.dispose()


def test_proc_receipt_partial_full_round_half_up_over_receipt_and_stock_posting(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_receipt_fixtures(engine)
    admin = _make_user(engine, f"rec-math-admin-{uuid4().hex[:8]}", roles=("owner_manager",))

    with TestClient(app) as client:
        # 1. 外币 USD PO: qty=3, unitPrice="10.0001", rate="7.2"
        # line_amount_minor = 300003; base_line_amount_minor = round_half_up(300003 * 7.2) = 2160022
        # 同 PO 还包含两条同 SKU 行用于校验按行顺序分摊
        po = _create_and_approve_po(
            client,
            app,
            admin,
            supplier_id=seeded["sup_id"],
            warehouse_id=None,
            currency="USD",
            rate="7.2",
            lines=[
                {
                    "internalSku": seeded["sku1"],
                    "qty": 3,
                    "unitPrice": "10.0001",
                    "expectedAt": "2026-12-01T00:00:00Z",
                },
                {
                    "internalSku": seeded["sku1"],
                    "qty": 2,
                    "unitPrice": "5.0000",
                    "expectedAt": "2026-12-02T00:00:00Z",
                },
            ],
        )
        assert po["version"] == 2

        # 2. 第一次部分收货 qty=1:
        # line_minor = round_half_up(300003 * 1 / 3) = 100001
        # base_minor = round_half_up(2160022 * 1 / 3) = 720007
        rec1 = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": 2,
                "occurredAt": "2026-11-28T10:00:00+08:00",
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert rec1.status_code == 200, rec1.text
        r1 = rec1.json()
        assert r1["status"] == "confirmed"
        assert r1["poStatus"] == "partially_received"
        assert r1["poVersion"] == 3
        assert r1["occurredAt"] == "2026-11-28T02:00:00+00:00"
        assert r1["total"] == {"amountMinor": 100001, "currency": "USD"}
        assert r1["baseTotal"] == {"amountMinor": 720007, "currency": "CNY"}
        assert len(r1["lines"]) == 1
        assert r1["lines"][0]["qty"] == 1
        assert r1["lines"][0]["lineAmount"] == {"amountMinor": 100001, "currency": "USD"}
        assert r1["lines"][0]["baseLineAmount"] == {"amountMinor": 720007, "currency": "CNY"}

        with Session(engine) as fresh:
            bal = fresh.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_a"],
                    StockBalance.internal_sku == seeded["sku1"],
                )
            )
            assert bal is not None
            assert bal.on_hand == 1
            assert to_amount_minor(bal.balance_amount_minor) == 720007
            mv = fresh.scalar(
                select(StockMovement).where(
                    StockMovement.source_type == "purchase_receipt",
                    StockMovement.source_id == UUID(r1["id"]),
                )
            )
            assert mv is not None
            assert mv.qty_delta == 1
            assert to_amount_minor(mv.value_delta_minor) == 720007
            assert mv.currency == "CNY"

        # 3. 尝试超收 qty=5 (余量仅 4) -> 422 OVER_RECEIPT 且库存与收货单零变化
        over = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": 3,
                "occurredAt": "2026-11-28T03:00:00Z",
                "lines": [{"internalSku": seeded["sku1"], "qty": 5}],
            },
        )
        assert over.status_code == 422, over.text
        assert over.json()["code"] == "VALIDATION_FAILED"
        assert over.json()["details"]["rule"] == "OVER_RECEIPT"

        with Session(engine) as fresh:
            assert fresh.scalar(select(func.count()).select_from(PurchaseReceipt)) == 1
            assert fresh.scalar(select(func.count()).select_from(StockMovement)) == 1

        # 4. 第二次收货 qty=4 -> 跨第一行余量 2 与第二行 2 分配, 状态变为 received
        # 分配1: qty=2, line_minor=round_half_up(300003*2/3)=200002, base_minor=1440015
        # 分配2: qty=2, line_minor=100000, base_minor=round_half_up(100000*7.2)=720000
        rec2 = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": 3,
                "occurredAt": "2026-11-28T04:00:00Z",
                "lines": [{"internalSku": seeded["sku1"], "qty": 4}],
            },
        )
        assert rec2.status_code == 200, rec2.text
        r2 = rec2.json()
        assert r2["status"] == "confirmed"
        assert r2["poStatus"] == "received"
        assert r2["poVersion"] == 4
        assert r2["total"] == {"amountMinor": 300002, "currency": "USD"}
        assert r2["baseTotal"] == {"amountMinor": 2160015, "currency": "CNY"}
        assert len(r2["lines"]) == 2
        assert r2["lines"][0]["qty"] == 2
        assert r2["lines"][0]["baseLineAmount"] == {"amountMinor": 1440015, "currency": "CNY"}
        assert r2["lines"][1]["qty"] == 2
        assert r2["lines"][1]["baseLineAmount"] == {"amountMinor": 720000, "currency": "CNY"}

        # 已全部收货的 PO 再收货 -> 409 ILLEGAL_TRANSITION
        after_received = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": 4,
                "occurredAt": "2026-11-28T05:00:00Z",
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert after_received.status_code == 409
        assert after_received.json()["code"] == "ILLEGAL_TRANSITION"

        with Session(engine) as fresh:
            bal = fresh.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_a"],
                    StockBalance.internal_sku == seeded["sku1"],
                )
            )
            assert bal is not None
            assert bal.on_hand == 5
            assert to_amount_minor(bal.balance_amount_minor) == 720007 + 1440015 + 720000
            po_row = fresh.get(PurchaseOrder, UUID(po["id"]))
            assert po_row is not None
            assert po_row.status == "received"
            assert po_row.version == 4
            po_lines = list(
                fresh.scalars(
                    select(PurchaseOrderLine)
                    .where(PurchaseOrderLine.po_id == po_row.id)
                    .order_by(PurchaseOrderLine.line_no.asc())
                )
            )
            assert [line.received_qty for line in po_lines] == [3, 2]
            assert fresh.scalar(select(func.count()).select_from(PurchaseReceiptLine)) == 3

    engine.dispose()


def test_proc_receipt_high_risk_approval_version_conflict_idempotency_and_audit(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_receipt_fixtures(engine)

    admin = _make_user(engine, f"rec-hr-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    user_a = _make_user(
        engine,
        f"rec-hr-a-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(*_RECEIPT_PERMISSIONS, "approval:create"),
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    user_b = _make_user(
        engine,
        f"rec-hr-b-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RECEIPT_PERMISSIONS,
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    approver = _make_user(
        engine,
        f"rec-hr-approver-{uuid4().hex[:8]}",
        roles=("admin",),
        permissions=("approval:approve", "approval:read"),
    )
    agent_a = Principal(
        user_id=user_a.user_id,
        roles=user_a.roles,
        actor_type=ActorType.AGENT,
        agent_id="proc-receipt-agent",
        on_behalf_of=user_a.user_id,
        delegation_id="dlg-receipt-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        po = _create_and_approve_po(
            client,
            app,
            admin,
            supplier_id=seeded["sup_id"],
            warehouse_id=seeded["wh_a"],
            currency="CNY",
            rate=None,
            lines=[
                {
                    "internalSku": seeded["sku1"],
                    "qty": 4,
                    "unitPrice": "25.00",
                    "expectedAt": "2026-12-10T00:00:00Z",
                }
            ],
        )

        # 1. purchaseOrderExpectedVersion 冲突 -> 409 CONFLICT_VERSION
        app.dependency_overrides[get_principal] = lambda: user_a
        conflict_ver = client.post(
            "/api/v1/procurement/receipts",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": 99,
                "occurredAt": "2026-11-28T06:00:00Z",
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert conflict_ver.status_code == 409
        assert conflict_ver.json()["code"] == "CONFLICT_VERSION"

        # 2. AI 无审批人时发起 -> awaiting_initiator, 零落库、零库存、PO 不变
        app.dependency_overrides[get_principal] = lambda: agent_a
        ai_req_body = {
            "poId": po["id"],
            "warehouseId": str(seeded["wh_a"]),
            "purchaseOrderExpectedVersion": po["version"],
            "occurredAt": "2026-11-28T06:00:00Z",
            "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
        }
        ai_sub = client.post(
            "/api/v1/procurement/receipts",
            headers={"Idempotency-Key": "rec-ai-1", "X-Request-ID": "req-rec-ai-1"},
            json=ai_req_body,
        )
        assert ai_sub.status_code == 200, ai_sub.text
        assert ai_sub.json()["state"] == "awaiting_initiator"
        assert ai_sub.json()["applied"] is False
        init_approval_id = ai_sub.json()["approvalId"]

        with Session(engine) as fresh:
            assert fresh.scalar(select(func.count()).select_from(PurchaseReceipt)) == 0
            assert fresh.scalar(select(func.count()).select_from(StockMovement)) == 0
            assert fresh.scalar(select(func.count()).select_from(StockBalance)) == 0
            po_row = fresh.get(PurchaseOrder, UUID(po["id"]))
            assert po_row is not None
            assert po_row.status == "approved"
            assert po_row.version == 2
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(EntityEvent)
                    .where(EntityEvent.event_type == "procurement.receipt.confirmed")
                )
                == 0
            )

        # 3. 发起人确认后生效 -> 入库、PO 变 partially_received (version=3)、写事件
        app.dependency_overrides[get_principal] = lambda: user_a
        confirm_resp = client.post(
            f"/api/v1/approvals/{init_approval_id}/initiator-confirm",
            headers={"X-Request-ID": "req-rec-confirm-1"},
            json={},
        )
        assert confirm_resp.status_code == 200, confirm_resp.text
        assert confirm_resp.json()["status"] == "initiator_confirmed"

        with Session(engine) as fresh:
            assert fresh.scalar(select(func.count()).select_from(PurchaseReceipt)) == 1
            bal = fresh.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_a"],
                    StockBalance.internal_sku == seeded["sku1"],
                )
            )
            assert bal is not None
            assert bal.on_hand == 2
            assert to_amount_minor(bal.balance_amount_minor) == 500000
            po_row = fresh.get(PurchaseOrder, UUID(po["id"]))
            assert po_row is not None
            assert po_row.status == "partially_received"
            assert po_row.version == 3

        # 4. 配置 WorkflowRule 审批人后, 人类 user_a 发起高风险收货 -> pending
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="purchasereceipt",
                    version=1,
                    steps_json=[{"kind": "role", "role": "admin"}],
                    enabled=True,
                    updated_at=datetime.now(UTC),
                )
            )

        hum_body = {
            "poId": po["id"],
            "warehouseId": str(seeded["wh_a"]),
            "purchaseOrderExpectedVersion": 3,
            "occurredAt": "2026-11-28T07:00:00Z",
            "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
        }
        app.dependency_overrides[get_principal] = lambda: user_a
        hum_sub = client.post(
            "/api/v1/procurement/receipts",
            headers={"Idempotency-Key": "rec-hum-1", "X-Request-ID": "req-rec-hum-1"},
            json=hum_body,
        )
        assert hum_sub.status_code == 200, hum_sub.text
        assert hum_sub.json()["state"] == "pending"
        assert hum_sub.json()["applied"] is False
        hum_approval_id = hum_sub.json()["approvalId"]

        # 审批通过前仍零新增收货与库存变更
        with Session(engine) as fresh:
            assert fresh.scalar(select(func.count()).select_from(PurchaseReceipt)) == 1
            assert fresh.scalar(select(func.count()).select_from(StockMovement)) == 1

        # 幂等: 同人同键同体回放; 同键不同体 409; 他人同键独立执行
        hum_replay = client.post(
            "/api/v1/procurement/receipts",
            headers={"Idempotency-Key": "rec-hum-1"},
            json=hum_body,
        )
        assert hum_replay.status_code == 200
        assert hum_replay.json() == hum_sub.json()

        hum_conflict = client.post(
            "/api/v1/procurement/receipts",
            headers={"Idempotency-Key": "rec-hum-1"},
            json={**hum_body, "lines": [{"internalSku": seeded["sku1"], "qty": 1}]},
        )
        assert hum_conflict.status_code == 409
        assert hum_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        app.dependency_overrides[get_principal] = lambda: user_b
        other_sub = client.post(
            "/api/v1/procurement/receipts",
            headers={"Idempotency-Key": "rec-hum-1"},
            json=hum_body,
        )
        assert other_sub.status_code == 200
        assert other_sub.json()["approvalId"] != hum_approval_id

        # 5. 审批人通过 user_a 的审批 -> 生效、入库、PO 变 received (version=4)
        app.dependency_overrides[get_principal] = lambda: approver
        decided = client.post(
            f"/api/v1/approvals/{hum_approval_id}/decide",
            headers={"X-Request-ID": "req-rec-decide-1"},
            json={"decision": "approve", "comment": "核验到货通过"},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["status"] == "approved"

        # 6. 撤回 UserWarehouseGrant 后同键回放 -> 403 DATA_SCOPE_DENIED; 撤回权限后回放 -> 404
        with Session(engine) as session, session.begin():
            for grant in session.scalars(
                select(UserWarehouseGrant).where(UserWarehouseGrant.user_id == user_a.user_id)
            ):
                session.delete(grant)

        app.dependency_overrides[get_principal] = lambda: user_a
        revoked_wh = client.post(
            "/api/v1/procurement/receipts",
            headers={"Idempotency-Key": "rec-hum-1"},
            json=hum_body,
        )
        assert revoked_wh.status_code == 403
        assert revoked_wh.json()["code"] == "DATA_SCOPE_DENIED"

        with Session(engine) as session, session.begin():
            for ov in session.scalars(
                select(IamPermissionOverride).where(IamPermissionOverride.user_id == user_a.user_id)
            ):
                session.delete(ov)
            for ur in session.scalars(select(UserRole).where(UserRole.user_id == user_a.user_id)):
                session.delete(ur)
        user_a_no_role = Principal(user_id=user_a.user_id, roles=frozenset())
        app.dependency_overrides[get_principal] = lambda: user_a_no_role

        revoked_perm = client.post(
            "/api/v1/procurement/receipts",
            headers={"Idempotency-Key": "rec-hum-1"},
            json=hum_body,
        )
        assert revoked_perm.status_code == 404

    # 7. 全新 Session 审计、事件、版本与库存核验
    with Session(engine) as fresh:
        assert fresh.scalar(select(func.count()).select_from(PurchaseReceipt)) == 2
        bal = fresh.scalar(
            select(StockBalance).where(
                StockBalance.warehouse_id == seeded["wh_a"],
                StockBalance.internal_sku == seeded["sku1"],
            )
        )
        assert bal is not None
        assert bal.on_hand == 4
        assert to_amount_minor(bal.balance_amount_minor) == 1000000

        po_row = fresh.get(PurchaseOrder, UUID(po["id"]))
        assert po_row is not None
        assert po_row.status == "received"
        assert po_row.version == 4

        ai_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "PurchaseReceipt",
                AuditLog.action == "PurchaseReceipt.create",
                AuditLog.request_id == "req-rec-ai-1",
            )
        )
        assert ai_audit is not None
        assert ai_audit.actor_type == "agent"
        assert ai_audit.on_behalf_of == str(user_a.user_id)

        hum_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "PurchaseReceipt",
                AuditLog.action == "PurchaseReceipt.create",
                AuditLog.request_id == "req-rec-hum-1",
            )
        )
        assert hum_audit is not None
        assert hum_audit.actor_type == "human"
        assert hum_audit.actor_user_id == user_a.user_id

        events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(EntityEvent.entity_type == "PurchaseReceipt")
            )
        )
        assert events.count("procurement.receipt.confirmed") == 2
        assert events.count("purchase_receipt.created") == 2

        approved_count = fresh.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.target_type == "PurchaseReceipt",
                Approval.state.in_(("approved", "initiator_confirmed")),
            )
        )
        assert approved_count == 2

        po_ev_max = fresh.scalar(
            select(func.max(EntityVersion.version)).where(
                EntityVersion.entity_type == "PurchaseOrder",
                EntityVersion.entity_id == po["id"],
            )
        )
        assert po_ev_max == 4

    engine.dispose()
