"""P2-02-preturn 采购退货 3 接口、仓库范围、可退余量、24h 撤销、高风险审批与 A-5.1 扣减测试."""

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
from crosserp.api.routers.proc_returns import (
    get_procurement_returns,
    post_procurement_returns,
    post_procurement_returns_by_id_confirm,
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
    PurchaseReturn,
    PurchaseReturnLine,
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
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

_RETURN_PERMISSIONS = (
    "purchase_order:read",
    "purchase_order:create",
    "purchase_order:write",
    "purchase_order:submit",
    "purchase_receipt:read",
    "purchase_receipt:submit",
    "agent_suggestion:create",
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
        user = create_user(session, username=username, password="Return-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="return api test",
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


def _login(client: TestClient, username: str, password: str = "Return-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_return_fixtures(engine: Any) -> dict[str, Any]:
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
                    name="华东退货仓A",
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
                    name="华南退货仓B",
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
                    name="退货自定义在途仓",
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
                    name="退货测试供应商",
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
                    name="退货测试店铺",
                    currency="USD",
                ),
                Brand(
                    id=brand_id,
                    name="退货测试品牌",
                    active=True,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Category(
                    id=category_id,
                    name="退货测试类目",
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
                    platform_sku="AMZ-RET-001",
                    internal_sku="SKU-RET-001",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="退货测试商品1",
                    active=True,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store_id,
                    platform_sku="AMZ-RET-002",
                    internal_sku="SKU-RET-002",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="退货测试商品2",
                    active=True,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store_id,
                    platform_sku="AMZ-RET-003",
                    internal_sku="SKU-RET-003",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="退货测试商品3",
                    active=True,
                ),
            ]
        )

    return {
        "wh_a": wh_a,
        "wh_b": wh_b,
        "wh_transit": wh_transit,
        "sup_id": sup_id,
        "sku1": "SKU-RET-001",
        "sku2": "SKU-RET-002",
        "sku3": "SKU-RET-003",
    }


def _create_approved_po(
    client: TestClient,
    app: Any,
    admin: Principal,
    *,
    supplier_id: UUID,
    warehouse_id: UUID | None,
    currency: str,
    rate: str | None,
    lines: list[dict[str, Any]],
) -> dict[str, Any]:
    app.dependency_overrides[get_principal] = lambda: admin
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


def _receive_po(
    client: TestClient,
    app: Any,
    admin: Principal,
    *,
    po_id: str,
    warehouse_id: UUID,
    po_version: int,
    lines: list[dict[str, Any]],
    occurred_at: str = "2026-11-28T01:00:00Z",
) -> dict[str, Any]:
    app.dependency_overrides[get_principal] = lambda: admin
    resp = client.post(
        "/api/v1/procurement/receipts",
        json={
            "poId": po_id,
            "warehouseId": str(warehouse_id),
            "purchaseOrderExpectedVersion": po_version,
            "occurredAt": occurred_at,
            "lines": lines,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "confirmed"
    return dict(resp.json())


def test_proc_preturn_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/procurement/returns",
            "get",
            get_procurement_returns,
            "PurchaseReturn",
            "PurchaseReturn.list",
            "purchase_order:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/procurement/returns",
            "post",
            post_procurement_returns,
            "PurchaseReturn",
            "PurchaseReturn.create",
            "purchase_order:create",
            "medium",
            "dispatcher",
            "201",
        ),
        (
            "/api/v1/procurement/returns/{id}/confirm",
            "post",
            post_procurement_returns_by_id_confirm,
            "PurchaseReturn",
            "PurchaseReturn.confirm",
            "purchase_order:write",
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


def test_proc_preturn_auth_csrf_permissions_validation_and_transit_rules(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_return_fixtures(engine)
    admin_name = f"ret-admin-{uuid4().hex[:8]}"
    viewer_name = f"ret-view-{uuid4().hex[:8]}"
    admin = _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, viewer_name, roles=("external_viewer",))

    with TestClient(app) as client:
        po = _create_approved_po(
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
                    "unitPrice": "10",
                    "expectedAt": "2026-12-05T00:00:00Z",
                }
            ],
        )
        rec = _receive_po(
            client,
            app,
            admin,
            po_id=po["id"],
            warehouse_id=seeded["wh_a"],
            po_version=po["version"],
            lines=[{"internalSku": seeded["sku1"], "qty": 3}],
        )
        po_ver = rec["poVersion"]

        # 建一张合法草稿用于测试 confirm 接口前置校验
        seed_ret = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_ver,
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert seed_ret.status_code == 201, seed_ret.text
        seed_ret_id = seed_ret.json()["id"]

        app.dependency_overrides.clear()
        valid_body = {
            "poId": po["id"],
            "warehouseId": str(seeded["wh_a"]),
            "purchaseOrderExpectedVersion": po_ver,
            "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
        }

        # 1. 未登录 401
        assert client.get("/api/v1/procurement/returns").status_code == 401
        assert client.post("/api/v1/procurement/returns", json=valid_body).status_code == 401
        assert (
            client.post(
                f"/api/v1/procurement/returns/{seed_ret_id}/confirm",
                json={"expectedVersion": 1},
            ).status_code
            == 401
        )

        # 2. 无权 404
        csrf_viewer = _login(client, viewer_name)
        assert client.get("/api/v1/procurement/returns").status_code == 404
        assert (
            client.post(
                "/api/v1/procurement/returns",
                headers={"X-CSRF-Token": csrf_viewer},
                json=valid_body,
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/returns/{seed_ret_id}/confirm",
                headers={"X-CSRF-Token": csrf_viewer},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )

        # 3. Cookie 登录缺 CSRF -> 403 CSRF_INVALID
        csrf_admin = _login(client, admin_name)
        no_csrf_create = client.post("/api/v1/procurement/returns", json=valid_body)
        assert no_csrf_create.status_code == 403
        assert no_csrf_create.json()["code"] == "CSRF_INVALID"
        no_csrf_confirm = client.post(
            f"/api/v1/procurement/returns/{seed_ret_id}/confirm",
            json={"expectedVersion": 1},
        )
        assert no_csrf_confirm.status_code == 403
        assert no_csrf_confirm.json()["code"] == "CSRF_INVALID"

        # 4. extra="forbid" / 重复 SKU -> 422
        for bad_body in (
            {**valid_body, "totalAmount": {"amountMinor": 100, "currency": "CNY"}},
            {
                **valid_body,
                "lines": [{"internalSku": seeded["sku1"], "qty": 1, "lineAmount": 100}],
            },
            {
                **valid_body,
                "lines": [
                    {"internalSku": seeded["sku1"], "qty": 1},
                    {"internalSku": seeded["sku1"], "qty": 1},
                ],
            },
        ):
            bad_resp = client.post(
                "/api/v1/procurement/returns",
                headers={"X-CSRF-Token": csrf_admin},
                json=bad_body,
            )
            assert bad_resp.status_code == 422, bad_resp.text
            assert bad_resp.json()["code"] == "VALIDATION_ERROR"

        # confirm 缺少 expectedVersion / 非法 expectedVersion / extra="forbid" -> 422
        for bad_confirm in (
            {},
            {"comment": "only comment"},
            {"expectedVersion": -1},
            {"expectedVersion": "1"},
            {"expectedVersion": 1, "extraField": "forbidden"},
        ):
            bad_cf = client.post(
                f"/api/v1/procurement/returns/{seed_ret_id}/confirm",
                headers={"X-CSRF-Token": csrf_admin},
                json=bad_confirm,
            )
            assert bad_cf.status_code == 422, bad_cf.text
            assert bad_cf.json()["code"] == "VALIDATION_ERROR"

        # 5. 不存在 PO / 不存在仓库 / 不存在退货单 -> 404
        assert (
            client.post(
                "/api/v1/procurement/returns",
                headers={"X-CSRF-Token": csrf_admin},
                json={**valid_body, "poId": str(uuid4())},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/procurement/returns",
                headers={"X-CSRF-Token": csrf_admin},
                json={**valid_body, "warehouseId": str(uuid4())},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/returns/{uuid4()}/confirm",
                headers={"X-CSRF-Token": csrf_admin},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/procurement/returns/not-a-uuid/confirm",
                headers={"X-CSRF-Token": csrf_admin},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )

        # 6. transit 仓库 -> 422 KIND_TRANSIT_FORBIDDEN
        for transit_id in (TRANSIT_WAREHOUSE_ID, seeded["wh_transit"]):
            tr_resp = client.post(
                "/api/v1/procurement/returns",
                headers={"X-CSRF-Token": csrf_admin},
                json={**valid_body, "warehouseId": str(transit_id)},
            )
            assert tr_resp.status_code == 422, tr_resp.text
            assert tr_resp.json()["code"] == "VALIDATION_FAILED"
            assert tr_resp.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        # 7. PO 绑定仓库与退货仓库不一致 -> 422 VALIDATION_FAILED
        mismatch_resp = client.post(
            "/api/v1/procurement/returns",
            headers={"X-CSRF-Token": csrf_admin},
            json={**valid_body, "warehouseId": str(seeded["wh_b"])},
        )
        assert mismatch_resp.status_code == 422, mismatch_resp.text
        assert mismatch_resp.json()["code"] == "VALIDATION_FAILED"

    engine.dispose()


def test_proc_preturn_unimplemented_dimension_and_warehouse_scope(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_return_fixtures(engine)

    admin = _make_user(engine, f"ret-sc-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    purchaser = _make_user(
        engine,
        f"ret-purchaser-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=_RETURN_PERMISSIONS,
    )
    dept_user = _make_user(
        engine,
        f"ret-dept-{uuid4().hex[:8]}",
        roles=("operations_manager",),
        permissions=_RETURN_PERMISSIONS,
    )
    empty_wh_user = _make_user(
        engine,
        f"ret-empty-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RETURN_PERMISSIONS,
    )
    wh_a_user = _make_user(
        engine,
        f"ret-wha-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RETURN_PERMISSIONS,
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    wh_b_user = _make_user(
        engine,
        f"ret-whb-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RETURN_PERMISSIONS,
        warehouse_ids=(seeded["wh_b"],),
        granter_id=admin.user_id,
    )

    with TestClient(app) as client:
        po_a = _create_approved_po(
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
                    "expectedAt": "2026-12-01T00:00:00Z",
                }
            ],
        )
        po_b = _create_approved_po(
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
                    "qty": 3,
                    "unitPrice": "15",
                    "expectedAt": "2026-12-01T00:00:00Z",
                }
            ],
        )
        po_unbound = _create_approved_po(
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
                    "qty": 3,
                    "unitPrice": "20",
                    "expectedAt": "2026-12-01T00:00:00Z",
                }
            ],
        )
        rec_a = _receive_po(
            client,
            app,
            admin,
            po_id=po_a["id"],
            warehouse_id=seeded["wh_a"],
            po_version=po_a["version"],
            lines=[{"internalSku": seeded["sku1"], "qty": 3}],
        )
        rec_b = _receive_po(
            client,
            app,
            admin,
            po_id=po_b["id"],
            warehouse_id=seeded["wh_b"],
            po_version=po_b["version"],
            lines=[{"internalSku": seeded["sku2"], "qty": 3}],
        )
        rec_unbound = _receive_po(
            client,
            app,
            admin,
            po_id=po_unbound["id"],
            warehouse_id=seeded["wh_a"],
            po_version=po_unbound["version"],
            lines=[{"internalSku": seeded["sku1"], "qty": 2}],
        )

        # wh_a 和 wh_b 各建一条草稿退货单用于列表过滤、confirm 范围校验
        ret_a = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po_a["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": rec_a["poVersion"],
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert ret_a.status_code == 201, ret_a.text
        ret_b = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po_b["id"],
                "warehouseId": str(seeded["wh_b"]),
                "purchaseOrderExpectedVersion": rec_b["poVersion"],
                "lines": [{"internalSku": seeded["sku2"], "qty": 1}],
            },
        )
        assert ret_b.status_code == 201, ret_b.text
        ret_a_id = ret_a.json()["id"]
        ret_b_id = ret_b.json()["id"]

        # 1. 未实现维度 (purchaser / operations_manager) 3 接口均 403 SCOPE_DIMENSION_UNIMPLEMENTED
        for bad_principal in (purchaser, dept_user):
            app.dependency_overrides[get_principal] = lambda p=bad_principal: p
            g_resp = client.get("/api/v1/procurement/returns")
            assert g_resp.status_code == 403
            assert g_resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert g_resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

            c_resp = client.post(
                "/api/v1/procurement/returns",
                json={
                    "poId": po_a["id"],
                    "warehouseId": str(seeded["wh_a"]),
                    "purchaseOrderExpectedVersion": rec_a["poVersion"],
                    "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                },
            )
            assert c_resp.status_code == 403
            assert c_resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert c_resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

            cf_resp = client.post(
                f"/api/v1/procurement/returns/{ret_a_id}/confirm",
                json={"expectedVersion": 1},
            )
            assert cf_resp.status_code == 403
            assert cf_resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert cf_resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 2. 空仓范围: 列表空, 创建与确认均 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: empty_wh_user
        empty_list = client.get("/api/v1/procurement/returns")
        assert empty_list.status_code == 200
        assert empty_list.json() == {"items": [], "page": 1, "pageSize": 20, "total": 0}

        empty_create = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po_unbound["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": rec_unbound["poVersion"],
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert empty_create.status_code == 403
        assert empty_create.json()["code"] == "DATA_SCOPE_DENIED"

        empty_confirm = client.post(
            f"/api/v1/procurement/returns/{ret_a_id}/confirm",
            json={"expectedVersion": 1},
        )
        assert empty_confirm.status_code == 403
        assert empty_confirm.json()["code"] == "DATA_SCOPE_DENIED"

        # 3. 单仓范围用户: 列表只见授权仓, 跨仓创建/确认 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: wh_a_user
        list_a = client.get("/api/v1/procurement/returns")
        assert list_a.status_code == 200
        assert list_a.json()["total"] == 1
        assert [item["id"] for item in list_a.json()["items"]] == [ret_a_id]

        cross_create = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po_b["id"],
                "warehouseId": str(seeded["wh_b"]),
                "purchaseOrderExpectedVersion": rec_b["poVersion"],
                "lines": [{"internalSku": seeded["sku2"], "qty": 1}],
            },
        )
        assert cross_create.status_code == 403
        assert cross_create.json()["code"] == "DATA_SCOPE_DENIED"

        cross_confirm = client.post(
            f"/api/v1/procurement/returns/{ret_b_id}/confirm",
            json={"expectedVersion": 1},
        )
        assert cross_confirm.status_code == 403
        assert cross_confirm.json()["code"] == "DATA_SCOPE_DENIED"

        app.dependency_overrides[get_principal] = lambda: wh_b_user
        list_b = client.get("/api/v1/procurement/returns")
        assert list_b.status_code == 200
        assert list_b.json()["total"] == 1
        assert [item["id"] for item in list_b.json()["items"]] == [ret_b_id]

        # 全范围用户列表 + q 搜索 + sort 排序 + 非法 sort 422
        app.dependency_overrides[get_principal] = lambda: admin
        list_all = client.get("/api/v1/procurement/returns", params={"sort": "warehouseId"})
        assert list_all.status_code == 200
        assert list_all.json()["total"] == 2
        q_res = client.get("/api/v1/procurement/returns", params={"q": seeded["sku2"]})
        assert q_res.status_code == 200
        assert [item["id"] for item in q_res.json()["items"]] == [ret_b_id]
        assert client.get("/api/v1/procurement/returns", params={"sort": "bad"}).status_code == 422

    engine.dispose()


def test_proc_preturn_business_validation_math_and_24h_undo(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_return_fixtures(engine)

    admin = _make_user(engine, f"ret-math-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    wh_a_user = _make_user(
        engine,
        f"ret-math-wha-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(*_RETURN_PERMISSIONS, "approval:create"),
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    empty_wh_user = _make_user(
        engine,
        f"ret-math-empty-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RETURN_PERMISSIONS,
    )
    agent_a = Principal(
        user_id=wh_a_user.user_id,
        roles=wh_a_user.roles,
        actor_type=ActorType.AGENT,
        agent_id="proc-return-agent",
        on_behalf_of=wh_a_user.user_id,
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. 未收货 PO (draft 与 approved 未收货) 建退货 -> 409 ILLEGAL_TRANSITION
        app.dependency_overrides[get_principal] = lambda: admin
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
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        )
        assert draft_po.status_code == 201
        approved_unreceived = _create_approved_po(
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
        for bad_po, bad_ver in (
            (draft_po.json()["id"], 1),
            (approved_unreceived["id"], approved_unreceived["version"]),
        ):
            r_unrec = client.post(
                "/api/v1/procurement/returns",
                json={
                    "poId": bad_po,
                    "warehouseId": str(seeded["wh_a"]),
                    "purchaseOrderExpectedVersion": bad_ver,
                    "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                },
            )
            assert r_unrec.status_code == 409, r_unrec.text
            assert r_unrec.json()["code"] == "ILLEGAL_TRANSITION"

        # 2. 外币 USD PO (无绑仓): 两行同 SKU, rate="7.2"
        # line1: qty=3, unitPrice="10.0001" -> line_minor=300003, base_minor=2160022
        # line2: qty=2, unitPrice="5.0000"  -> line_minor=100000, base_minor=720000
        # 仓A 收货 4 件 (line1=3, line2=1), 仓B 收货 1 件 (line2=1)
        po = _create_approved_po(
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
        rec_a = _receive_po(
            client,
            app,
            admin,
            po_id=po["id"],
            warehouse_id=seeded["wh_a"],
            po_version=po["version"],
            lines=[{"internalSku": seeded["sku1"], "qty": 4}],
        )
        rec_b = _receive_po(
            client,
            app,
            admin,
            po_id=po["id"],
            warehouse_id=seeded["wh_b"],
            po_version=rec_a["poVersion"],
            lines=[{"internalSku": seeded["sku1"], "qty": 1}],
            occurred_at="2026-11-28T02:00:00Z",
        )
        po_ver = rec_b["poVersion"]

        # PO 版本冲突 -> 409 CONFLICT_VERSION
        ver_conflict = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_ver + 10,
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert ver_conflict.status_code == 409
        assert ver_conflict.json()["code"] == "CONFLICT_VERSION"

        # SKU 不在 PO 行 -> 422 VALIDATION_FAILED
        bad_sku = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_ver,
                "lines": [{"internalSku": seeded["sku3"], "qty": 1}],
            },
        )
        assert bad_sku.status_code == 422
        assert bad_sku.json()["code"] == "VALIDATION_FAILED"

        # 仓B 只收货 1 件, 尝试从仓B 退货 2 件 -> 422 VALIDATION_FAILED (超该仓收货净量)
        over_wh_b = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_b"]),
                "purchaseOrderExpectedVersion": po_ver,
                "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
            },
        )
        assert over_wh_b.status_code == 422, over_wh_b.text
        assert over_wh_b.json()["code"] == "VALIDATION_FAILED"

        # 3. 仓A 建退货草稿 qty=4 (跨越 line1=3 与 line2=1):
        # 分配1: qty=3 -> lineAmount=300003, baseLineAmount=2160022
        # 分配2: qty=1 -> lineAmount=round_half_up(100000*1/2)=50000, baseLineAmount=360000
        # totalAmount=350003, baseTotalAmount=2520022
        app.dependency_overrides[get_principal] = lambda: agent_a
        ret_draft = client.post(
            "/api/v1/procurement/returns",
            headers={"Idempotency-Key": "ret-create-1", "X-Request-ID": "req-ret-create-1"},
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_ver,
                "lines": [{"internalSku": seeded["sku1"], "qty": 4}],
            },
        )
        assert ret_draft.status_code == 201, ret_draft.text
        rd = ret_draft.json()
        assert rd["status"] == "draft"
        assert "confirmedAt" not in rd
        assert rd["version"] == 1
        assert rd["totalAmount"] == {"amountMinor": 350003, "currency": "USD"}
        assert rd["baseTotalAmount"] == {"amountMinor": 2520022, "currency": "CNY"}
        assert len(rd["lines"]) == 2
        assert rd["lines"][0]["qty"] == 3
        assert rd["lines"][0]["lineAmount"] == {"amountMinor": 300003, "currency": "USD"}
        assert rd["lines"][0]["baseLineAmount"] == {"amountMinor": 2160022, "currency": "CNY"}
        assert rd["lines"][1]["qty"] == 1
        assert rd["lines"][1]["lineAmount"] == {"amountMinor": 50000, "currency": "USD"}
        assert rd["lines"][1]["baseLineAmount"] == {"amountMinor": 360000, "currency": "CNY"}
        undo_id = rd["undoId"]

        # 草稿阶段库存未扣、PO returned_qty 未改、PO version 未变
        with Session(engine) as fresh:
            bal_a = fresh.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_a"],
                    StockBalance.internal_sku == seeded["sku1"],
                )
            )
            assert bal_a is not None
            assert bal_a.on_hand == 4
            po_row = fresh.get(PurchaseOrder, UUID(po["id"]))
            assert po_row is not None
            assert po_row.version == po_ver
            po_lines = list(
                fresh.scalars(select(PurchaseOrderLine).where(PurchaseOrderLine.po_id == po_row.id))
            )
            assert all(line.returned_qty == 0 for line in po_lines)

        # 草稿占用校验: 仓A 已占 4 件, 再创建仓A退货 1 件 -> 422 OVER_RETURN
        over_after_draft = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_ver,
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
            },
        )
        assert over_after_draft.status_code == 422
        assert over_after_draft.json()["code"] == "VALIDATION_FAILED"

        # 4. 空仓范围用户撤销 -> 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: empty_wh_user
        undo_empty_denied = client.post(f"/api/v1/agent/suggestions/{undo_id}/undo")
        assert undo_empty_denied.status_code == 403
        assert undo_empty_denied.json()["code"] == "DATA_SCOPE_DENIED"

        # 5. 授权用户 24h 撤销成功 -> 删除退货单及明细行, 并释放占用
        app.dependency_overrides[get_principal] = lambda: wh_a_user
        undo_ok = client.post(
            f"/api/v1/agent/suggestions/{undo_id}/undo",
            headers={"X-Request-ID": "req-ret-undo-1"},
        )
        assert undo_ok.status_code == 200, undo_ok.text
        assert undo_ok.json()["undone"] is True

        with Session(engine) as fresh:
            assert fresh.get(PurchaseReturn, UUID(rd["id"])) is None
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(PurchaseReturnLine)
                    .where(PurchaseReturnLine.return_id == UUID(rd["id"]))
                )
                == 0
            )

        # 释放后可再次创建草稿; 若进入未决 confirm 审批则不可撤销 (409 ILLEGAL_TRANSITION)
        app.dependency_overrides[get_principal] = lambda: agent_a
        ret_draft2 = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_ver,
                "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
            },
        )
        assert ret_draft2.status_code == 201, ret_draft2.text
        ret2_id = ret_draft2.json()["id"]
        undo2_id = ret_draft2.json()["undoId"]

        pending_cf = client.post(
            f"/api/v1/procurement/returns/{ret2_id}/confirm",
            json={"expectedVersion": 1},
        )
        assert pending_cf.status_code == 200
        assert pending_cf.json()["state"] == "awaiting_initiator"

        app.dependency_overrides[get_principal] = lambda: wh_a_user
        undo_pending = client.post(f"/api/v1/agent/suggestions/{undo2_id}/undo")
        assert undo_pending.status_code == 409
        assert undo_pending.json()["code"] == "ILLEGAL_TRANSITION"

        # 发起人确认后变为 confirmed -> 撤销同样报 409 (或 409 CONFLICT_VERSION)
        cf_exec = client.post(
            f"/api/v1/approvals/{pending_cf.json()['approvalId']}/initiator-confirm",
            json={},
        )
        assert cf_exec.status_code == 200, cf_exec.text
        undo_confirmed = client.post(f"/api/v1/agent/suggestions/{undo2_id}/undo")
        assert undo_confirmed.status_code == 409

    engine.dispose()


def test_proc_preturn_high_risk_confirm_a51_rollback_idempotency_and_audit(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_return_fixtures(engine)

    admin = _make_user(engine, f"ret-hr-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    user_a = _make_user(
        engine,
        f"ret-hr-a-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(*_RETURN_PERMISSIONS, "approval:create"),
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    user_b = _make_user(
        engine,
        f"ret-hr-b-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RETURN_PERMISSIONS,
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    approver = _make_user(
        engine,
        f"ret-hr-approver-{uuid4().hex[:8]}",
        roles=("admin",),
        permissions=("approval:approve", "approval:read"),
    )
    agent_a = Principal(
        user_id=user_a.user_id,
        roles=user_a.roles,
        actor_type=ActorType.AGENT,
        agent_id="proc-return-hr-agent",
        on_behalf_of=user_a.user_id,
        delegation_id="dlg-return-1",
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. PO: 4 件 sku1 (单价 10.00 -> 400000) + 2 件 sku2 (单价 20.00 -> 400000)
        po = _create_approved_po(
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
                    "unitPrice": "10.00",
                    "expectedAt": "2026-12-10T00:00:00Z",
                },
                {
                    "internalSku": seeded["sku2"],
                    "qty": 2,
                    "unitPrice": "20.00",
                    "expectedAt": "2026-12-10T00:00:00Z",
                },
            ],
        )
        rec = _receive_po(
            client,
            app,
            admin,
            po_id=po["id"],
            warehouse_id=seeded["wh_a"],
            po_version=po["version"],
            lines=[
                {"internalSku": seeded["sku1"], "qty": 4},
                {"internalSku": seeded["sku2"], "qty": 2},
            ],
        )
        po_ver = rec["poVersion"]

        # 额外入库 1 件 sku1 成本 25.00 (250000 minor) -> 结存 5 件 / 650000 minor (均价 13.00)
        # 验证退货按 07 A-5.1 移动加权扣减 (650000 * 2 / 5 = 260000) 而非退货单面值 (200000)
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_a"],
                internal_sku=seeded["sku1"],
                batch_id=None,
                qty_delta=1,
                value_delta_minor=250000,
                source_type="manual_adjust",
                source_id=uuid4(),
                posted_at=datetime(2026, 11, 28, 2, 0, tzinfo=UTC),
                currency="CNY",
                is_sellable=True,
            )

        # 创建第一张退货单 (sku1 qty=2)
        app.dependency_overrides[get_principal] = lambda: user_a
        r1_resp = client.post(
            "/api/v1/procurement/returns",
            headers={"Idempotency-Key": "ret-c1", "X-Request-ID": "req-ret-c1"},
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_ver,
                "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
            },
        )
        assert r1_resp.status_code == 201, r1_resp.text
        r1_id = r1_resp.json()["id"]

        # confirm 版本冲突 -> 409 CONFLICT_VERSION
        cf_conflict = client.post(
            f"/api/v1/procurement/returns/{r1_id}/confirm",
            json={"expectedVersion": 99},
        )
        assert cf_conflict.status_code == 409
        assert cf_conflict.json()["code"] == "CONFLICT_VERSION"

        # 2. AI 无审批人时发起 confirm -> awaiting_initiator, 审批前退货单/库存/PO 零变化
        app.dependency_overrides[get_principal] = lambda: agent_a
        ai_cf = client.post(
            f"/api/v1/procurement/returns/{r1_id}/confirm",
            headers={"Idempotency-Key": "ret-ai-cf-1", "X-Request-ID": "req-ret-ai-cf-1"},
            json={"expectedVersion": 1, "comment": "AI 申请确认退货"},
        )
        assert ai_cf.status_code == 200, ai_cf.text
        assert ai_cf.json()["state"] == "awaiting_initiator"
        assert ai_cf.json()["applied"] is False
        init_approval_id = ai_cf.json()["approvalId"]

        # 未决审批存在时重复无幂等键 confirm -> 409 ILLEGAL_TRANSITION
        dup_cf = client.post(
            f"/api/v1/procurement/returns/{r1_id}/confirm",
            json={"expectedVersion": 1},
        )
        assert dup_cf.status_code == 409
        assert dup_cf.json()["code"] == "ILLEGAL_TRANSITION"

        with Session(engine) as fresh:
            ret_row = fresh.get(PurchaseReturn, UUID(r1_id))
            assert ret_row is not None
            assert ret_row.status == "draft"
            assert ret_row.confirmed_at is None
            assert ret_row.version == 1
            bal1 = fresh.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_a"],
                    StockBalance.internal_sku == seeded["sku1"],
                )
            )
            assert bal1 is not None
            assert bal1.on_hand == 5
            assert to_amount_minor(bal1.balance_amount_minor) == 650000
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(StockMovement)
                    .where(StockMovement.source_type == "purchase_return")
                )
                == 0
            )
            po_line1 = fresh.scalar(
                select(PurchaseOrderLine).where(
                    PurchaseOrderLine.po_id == UUID(po["id"]),
                    PurchaseOrderLine.internal_sku == seeded["sku1"],
                )
            )
            assert po_line1 is not None
            assert po_line1.returned_qty == 0

        # 3. 发起人确认生效 -> A-5.1 扣 2 件 (-260000), 结存 3 件 / 390000, PO version+1
        app.dependency_overrides[get_principal] = lambda: user_a
        init_ok = client.post(
            f"/api/v1/approvals/{init_approval_id}/initiator-confirm",
            headers={"X-Request-ID": "req-ret-init-confirm-1"},
            json={},
        )
        assert init_ok.status_code == 200, init_ok.text
        assert init_ok.json()["status"] == "initiator_confirmed"

        with Session(engine) as fresh:
            ret_row = fresh.get(PurchaseReturn, UUID(r1_id))
            assert ret_row is not None
            assert ret_row.status == "confirmed"
            assert ret_row.confirmed_at is not None
            assert ret_row.confirmed_at.tzinfo is not None
            assert ret_row.version == 2
            bal1 = fresh.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_a"],
                    StockBalance.internal_sku == seeded["sku1"],
                )
            )
            assert bal1 is not None
            assert bal1.on_hand == 3
            assert to_amount_minor(bal1.balance_amount_minor) == 390000
            mv1 = fresh.scalar(
                select(StockMovement).where(
                    StockMovement.source_type == "purchase_return",
                    StockMovement.source_id == UUID(r1_id),
                )
            )
            assert mv1 is not None
            assert mv1.qty_delta == -2
            assert to_amount_minor(mv1.value_delta_minor) == -260000
            po_row = fresh.get(PurchaseOrder, UUID(po["id"]))
            assert po_row is not None
            assert po_row.version == po_ver + 1
            po_line1 = fresh.scalar(
                select(PurchaseOrderLine).where(
                    PurchaseOrderLine.po_id == UUID(po["id"]),
                    PurchaseOrderLine.internal_sku == seeded["sku1"],
                )
            )
            assert po_line1 is not None
            assert po_line1.returned_qty == 2

        # 已确认退货单再 confirm -> 409 ILLEGAL_TRANSITION
        re_cf = client.post(
            f"/api/v1/procurement/returns/{r1_id}/confirm",
            json={"expectedVersion": 2},
        )
        assert re_cf.status_code == 409
        assert re_cf.json()["code"] == "ILLEGAL_TRANSITION"

        # 4. 配置 WorkflowRule 后, 人类发起第二张退货单 (sku1 qty=1, sku2 qty=2) confirm -> pending
        # 同时测试幂等回放、冲突、他人隔离及审批人通过
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="purchasereturn",
                    version=1,
                    steps_json=[{"kind": "role", "role": "admin"}],
                    enabled=True,
                    updated_at=datetime.now(UTC),
                )
            )

        r2_resp = client.post(
            "/api/v1/procurement/returns",
            json={
                "poId": po["id"],
                "warehouseId": str(seeded["wh_a"]),
                "purchaseOrderExpectedVersion": po_ver + 1,
                "lines": [
                    {"internalSku": seeded["sku1"], "qty": 1},
                    {"internalSku": seeded["sku2"], "qty": 2},
                ],
            },
        )
        assert r2_resp.status_code == 201, r2_resp.text
        r2_id = r2_resp.json()["id"]

        # 耗尽 sku2 库存 (2 -> 0) 测试多行退货第二行不足 -> 422 NEGATIVE_STOCK_DENIED 整单回滚
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_a"],
                internal_sku=seeded["sku2"],
                batch_id=None,
                qty_delta=-2,
                value_delta_minor=None,
                source_type="manual_adjust",
                source_id=uuid4(),
                posted_at=datetime(2026, 11, 28, 3, 0, tzinfo=UTC),
                currency="CNY",
                is_sellable=True,
            )

        hum_cf_body = {"expectedVersion": 1, "reason": "质量不良退回供应商"}
        app.dependency_overrides[get_principal] = lambda: user_a
        hum_cf = client.post(
            f"/api/v1/procurement/returns/{r2_id}/confirm",
            headers={"Idempotency-Key": "ret-hum-cf-1", "X-Request-ID": "req-ret-hum-cf-1"},
            json=hum_cf_body,
        )
        assert hum_cf.status_code == 200, hum_cf.text
        assert hum_cf.json()["state"] == "pending"
        assert hum_cf.json()["applied"] is False
        hum_approval_id = hum_cf.json()["approvalId"]

        # 幂等回放 / 冲突 / 他人隔离
        hum_replay = client.post(
            f"/api/v1/procurement/returns/{r2_id}/confirm",
            headers={"Idempotency-Key": "ret-hum-cf-1"},
            json=hum_cf_body,
        )
        assert hum_replay.status_code == 200
        assert hum_replay.json() == hum_cf.json()

        hum_conflict = client.post(
            f"/api/v1/procurement/returns/{r2_id}/confirm",
            headers={"Idempotency-Key": "ret-hum-cf-1"},
            json={"expectedVersion": 1, "reason": "变更原因"},
        )
        assert hum_conflict.status_code == 409
        assert hum_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        app.dependency_overrides[get_principal] = lambda: user_b
        other_cf = client.post(
            f"/api/v1/procurement/returns/{r2_id}/confirm",
            headers={"Idempotency-Key": "ret-hum-cf-1"},
            json=hum_cf_body,
        )
        # user_a 的未决审批已在, user_b 独立执行命中 409 ILLEGAL_TRANSITION (绝非回放 user_a)
        assert other_cf.status_code == 409
        assert other_cf.json()["code"] == "ILLEGAL_TRANSITION"

        # 审批通过时第二行 sku2 不足 -> 422 NEGATIVE_STOCK_DENIED, 第一行与审批/退货单/PO 整单回滚
        app.dependency_overrides[get_principal] = lambda: approver
        neg_decide = client.post(
            f"/api/v1/approvals/{hum_approval_id}/decide",
            json={"decision": "approve", "comment": "尝试审批"},
        )
        assert neg_decide.status_code == 422, neg_decide.text
        assert neg_decide.json()["code"] == "VALIDATION_FAILED"
        assert neg_decide.json()["details"]["rule"] == "NEGATIVE_STOCK_DENIED"

        with Session(engine) as fresh:
            r2_row = fresh.get(PurchaseReturn, UUID(r2_id))
            assert r2_row is not None
            assert r2_row.status == "draft"
            assert r2_row.confirmed_at is None
            assert r2_row.version == 1
            bal1 = fresh.scalar(
                select(StockBalance).where(
                    StockBalance.warehouse_id == seeded["wh_a"],
                    StockBalance.internal_sku == seeded["sku1"],
                )
            )
            assert bal1 is not None
            assert bal1.on_hand == 3  # 第一行扣减也被完整回滚!
            assert to_amount_minor(bal1.balance_amount_minor) == 390000
            ap_row = fresh.get(Approval, UUID(hum_approval_id))
            assert ap_row is not None
            assert ap_row.state == "pending"
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(StockMovement)
                    .where(
                        StockMovement.source_type == "purchase_return",
                        StockMovement.source_id == UUID(r2_id),
                    )
                )
                == 0
            )

        # 补足 sku2 库存 2 件后再次审批 -> 整单成功!
        with Session(engine) as session, session.begin():
            post_stock_movement(
                session,
                warehouse_id=seeded["wh_a"],
                internal_sku=seeded["sku2"],
                batch_id=None,
                qty_delta=2,
                value_delta_minor=400000,
                source_type="manual_adjust",
                source_id=uuid4(),
                posted_at=datetime(2026, 11, 28, 3, 30, tzinfo=UTC),
                currency="CNY",
                is_sellable=True,
            )

        ok_decide = client.post(
            f"/api/v1/approvals/{hum_approval_id}/decide",
            headers={"X-Request-ID": "req-ret-decide-1"},
            json={"decision": "approve", "comment": "库存补齐后核准退货"},
        )
        assert ok_decide.status_code == 200, ok_decide.text
        assert ok_decide.json()["status"] == "approved"

        # 5. 撤回 UserWarehouseGrant 后同键回放 -> 403 DATA_SCOPE_DENIED; 撤回权限后回放 -> 404
        with Session(engine) as session, session.begin():
            for grant in session.scalars(
                select(UserWarehouseGrant).where(UserWarehouseGrant.user_id == user_a.user_id)
            ):
                session.delete(grant)

        app.dependency_overrides[get_principal] = lambda: user_a
        revoked_wh = client.post(
            f"/api/v1/procurement/returns/{r2_id}/confirm",
            headers={"Idempotency-Key": "ret-hum-cf-1"},
            json=hum_cf_body,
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
            f"/api/v1/procurement/returns/{r2_id}/confirm",
            headers={"Idempotency-Key": "ret-hum-cf-1"},
            json=hum_cf_body,
        )
        assert revoked_perm.status_code == 404

    # 6. 全新 Session 审计、事件、版本、PO returned_qty 与库存核验
    with Session(engine) as fresh:
        r2_row = fresh.get(PurchaseReturn, UUID(r2_id))
        assert r2_row is not None
        assert r2_row.status == "confirmed"
        assert r2_row.confirmed_at is not None
        assert r2_row.confirmed_at.tzinfo is not None
        assert r2_row.version == 2

        po_row = fresh.get(PurchaseOrder, UUID(po["id"]))
        assert po_row is not None
        assert po_row.version == po_ver + 2
        po_lines = list(
            fresh.scalars(
                select(PurchaseOrderLine)
                .where(PurchaseOrderLine.po_id == po_row.id)
                .order_by(PurchaseOrderLine.line_no.asc())
            )
        )
        assert [line.returned_qty for line in po_lines] == [3, 2]

        ai_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "PurchaseReturn",
                AuditLog.action == "PurchaseReturn.confirm",
                AuditLog.request_id == "req-ret-ai-cf-1",
            )
        )
        assert ai_audit is not None
        assert ai_audit.actor_type == "agent"
        assert ai_audit.on_behalf_of == str(user_a.user_id)

        hum_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "PurchaseReturn",
                AuditLog.action == "PurchaseReturn.confirm",
                AuditLog.request_id == "req-ret-hum-cf-1",
            )
        )
        assert hum_audit is not None
        assert hum_audit.actor_type == "human"
        assert hum_audit.actor_user_id == user_a.user_id

        events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(EntityEvent.entity_type == "PurchaseReturn")
            )
        )
        assert events.count("purchase_return.created") == 2
        assert events.count("purchase_return.confirmed") == 2

        approved_count = fresh.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.target_type == "PurchaseReturn",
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
        assert po_ev_max == po_ver + 2

    engine.dispose()
