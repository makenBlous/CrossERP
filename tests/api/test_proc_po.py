"""P2-02-po 采购单 5 接口、仓库范围、汇率精度、AI 风险档投影与审计测试。"""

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

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.proc_orders import (
    get_procurement_orders,
    get_procurement_orders_by_id,
    post_procurement_orders,
    post_procurement_orders_by_id_cancel,
    post_procurement_orders_by_id_submit,
)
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
    Sku,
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

_PO_PERMISSIONS = (
    "purchase_order:read",
    "purchase_order:create",
    "purchase_order:submit",
    "purchase_order:write",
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
        user = create_user(session, username=username, password="Po-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="po api test",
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


def _login(client: TestClient, username: str, password: str = "Po-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_proc_fixtures(engine: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    wh_a = uuid4()
    wh_b = uuid4()
    wh_transit = uuid4()
    sup_active = uuid4()
    sup_draft = uuid4()
    sup_blocked = uuid4()
    store_id = uuid4()
    brand_id = uuid4()
    category_id = uuid4()

    with Session(engine) as session, session.begin():
        session.add_all(
            [
                Warehouse(
                    id=wh_a,
                    name="华东采购仓A",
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
                    name="华南采购仓B",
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
                    name="自定义在途仓",
                    kind="transit",
                    country="CN",
                    owner="ops",
                    status="active",
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Supplier(
                    id=sup_active,
                    name="生效采购供应商",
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
                Supplier(
                    id=sup_draft,
                    name="草稿采购供应商",
                    currency="CNY",
                    status="draft",
                    tax_id=None,
                    bank_account=None,
                    aliases_json=[],
                    provenance_json={},
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Supplier(
                    id=sup_blocked,
                    name="停用采购供应商",
                    currency="CNY",
                    status="blocked",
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
                    name="PO测试店",
                    currency="USD",
                ),
                Brand(
                    id=brand_id,
                    name="PO测试品牌",
                    active=True,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Category(
                    id=category_id,
                    name="PO测试类目",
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
                    platform_sku="AMZ-PO-001",
                    internal_sku="SKU-PO-001",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="采购测试商品1",
                    active=True,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store_id,
                    platform_sku="AMZ-PO-002",
                    internal_sku="SKU-PO-002",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="采购测试商品2",
                    active=True,
                ),
            ]
        )

    return {
        "wh_a": wh_a,
        "wh_b": wh_b,
        "wh_transit": wh_transit,
        "sup_active": sup_active,
        "sup_draft": sup_draft,
        "sup_blocked": sup_blocked,
        "sku1": "SKU-PO-001",
        "sku2": "SKU-PO-002",
    }


def test_proc_po_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/procurement/orders",
            "get",
            get_procurement_orders,
            "PurchaseOrder",
            "PurchaseOrder.list",
            "purchase_order:read",
            "none",
            "none",
        ),
        (
            "/api/v1/procurement/orders",
            "post",
            post_procurement_orders,
            "PurchaseOrder",
            "PurchaseOrder.create",
            "purchase_order:create",
            "medium",
            "dispatcher",
        ),
        (
            "/api/v1/procurement/orders/{id}",
            "get",
            get_procurement_orders_by_id,
            "PurchaseOrder",
            "PurchaseOrder.get",
            "purchase_order:read",
            "none",
            "none",
        ),
        (
            "/api/v1/procurement/orders/{id}/submit",
            "post",
            post_procurement_orders_by_id_submit,
            "PurchaseOrder",
            "PurchaseOrder.submit",
            "purchase_order:submit",
            "high",
            "dispatcher",
        ),
        (
            "/api/v1/procurement/orders/{id}/cancel",
            "post",
            post_procurement_orders_by_id_cancel,
            "PurchaseOrder",
            "PurchaseOrder.cancel",
            "purchase_order:write",
            "critical",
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


def test_proc_po_auth_csrf_permissions_validation_and_detail_schema(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_proc_fixtures(engine)
    admin_name = f"po-admin-{uuid4().hex[:8]}"
    viewer_name = f"po-view-{uuid4().hex[:8]}"
    _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, viewer_name, roles=("external_viewer",))

    missing_id = str(uuid4())
    valid_create_body = {
        "supplierId": str(seeded["sup_active"]),
        "currency": "CNY",
        "warehouseId": str(seeded["wh_a"]),
        "lines": [
            {
                "internalSku": seeded["sku1"],
                "qty": 2,
                "unitPrice": "12.345",
                "expectedAt": "2026-12-01T08:00:00+08:00",
            }
        ],
    }

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/procurement/orders").status_code == 401
        assert client.get(f"/api/v1/procurement/orders/{missing_id}").status_code == 401
        assert client.post("/api/v1/procurement/orders", json=valid_create_body).status_code == 401
        assert (
            client.post(
                f"/api/v1/procurement/orders/{missing_id}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 401
        )
        assert (
            client.post(
                f"/api/v1/procurement/orders/{missing_id}/cancel",
                json={"expectedVersion": 1},
            ).status_code
            == 401
        )

        # 2. 无权 404 (使用 Bearer token 绕开 CSRF 验证权限隔离, 或先登录带 CSRF)
        csrf_viewer = _login(client, viewer_name)
        assert client.get("/api/v1/procurement/orders").status_code == 404
        assert client.get(f"/api/v1/procurement/orders/{missing_id}").status_code == 404
        assert (
            client.post(
                "/api/v1/procurement/orders",
                headers={"X-CSRF-Token": csrf_viewer},
                json=valid_create_body,
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/orders/{missing_id}/submit",
                headers={"X-CSRF-Token": csrf_viewer},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/orders/{missing_id}/cancel",
                headers={"X-CSRF-Token": csrf_viewer},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )

        # 3. Cookie 登录缺 CSRF -> 403 CSRF_INVALID
        csrf = _login(client, admin_name)
        for path, payload in (
            ("/api/v1/procurement/orders", valid_create_body),
            (f"/api/v1/procurement/orders/{missing_id}/submit", {"expectedVersion": 1}),
            (f"/api/v1/procurement/orders/{missing_id}/cancel", {"expectedVersion": 1}),
        ):
            no_csrf = client.post(path, json=payload)
            assert no_csrf.status_code == 403
            assert no_csrf.json()["code"] == "CSRF_INVALID"

        # 4. extra="forbid" 拒绝计算字段/未知字段
        extra_body = {
            **valid_create_body,
            "total": {"amountMinor": 100, "currency": "CNY"},
        }
        assert (
            client.post(
                "/api/v1/procurement/orders",
                headers={"X-CSRF-Token": csrf},
                json=extra_body,
            ).status_code
            == 422
        )
        line_extra_body = {
            "supplierId": str(seeded["sup_active"]),
            "currency": "CNY",
            "lines": [
                {
                    "internalSku": seeded["sku1"],
                    "qty": 1,
                    "unitPrice": "10",
                    "expectedAt": "2026-12-01T00:00:00Z",
                    "lineAmount": {"amountMinor": 100000, "currency": "CNY"},
                }
            ],
        }
        assert (
            client.post(
                "/api/v1/procurement/orders",
                headers={"X-CSRF-Token": csrf},
                json=line_extra_body,
            ).status_code
            == 422
        )

        # 5. 供应商不存在 404, 非 active 供应商 422, 不存在 SKU 422, naive 时间戳 422
        bad_sup_missing = dict(valid_create_body)
        bad_sup_missing["supplierId"] = str(uuid4())
        assert (
            client.post(
                "/api/v1/procurement/orders",
                headers={"X-CSRF-Token": csrf},
                json=bad_sup_missing,
            ).status_code
            == 404
        )
        for bad_sup in (seeded["sup_draft"], seeded["sup_blocked"]):
            bad_sup_body = dict(valid_create_body)
            bad_sup_body["supplierId"] = str(bad_sup)
            assert (
                client.post(
                    "/api/v1/procurement/orders",
                    headers={"X-CSRF-Token": csrf},
                    json=bad_sup_body,
                ).status_code
                == 422
            )

        bad_sku_body = {
            "supplierId": str(seeded["sup_active"]),
            "currency": "CNY",
            "lines": [
                {
                    "internalSku": "SKU-DOES-NOT-EXIST",
                    "qty": 1,
                    "unitPrice": "10",
                    "expectedAt": "2026-12-01T00:00:00Z",
                }
            ],
        }
        assert (
            client.post(
                "/api/v1/procurement/orders",
                headers={"X-CSRF-Token": csrf},
                json=bad_sku_body,
            ).status_code
            == 422
        )

        naive_ts_body = {
            "supplierId": str(seeded["sup_active"]),
            "currency": "CNY",
            "lines": [
                {
                    "internalSku": seeded["sku1"],
                    "qty": 1,
                    "unitPrice": "10",
                    "expectedAt": "2026-12-01T08:00:00",
                }
            ],
        }
        assert (
            client.post(
                "/api/v1/procurement/orders",
                headers={"X-CSRF-Token": csrf},
                json=naive_ts_body,
            ).status_code
            == 422
        )

        # 6. CNY 创建成功并核验 PurchaseOrderDetail 严格字段结构与 UTC 转换
        created = client.post(
            "/api/v1/procurement/orders",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "po-cny-1"},
            json=valid_create_body,
        )
        assert created.status_code == 201, created.text
        po_id = created.json()["id"]

        detail_resp = client.get(f"/api/v1/procurement/orders/{po_id}")
        assert detail_resp.status_code == 200, detail_resp.text
        detail = detail_resp.json()
        assert set(detail.keys()) == {
            "id",
            "version",
            "supplierId",
            "currency",
            "status",
            "total",
            "baseTotal",
            "lines",
            "updatedAt",
        }
        assert detail["id"] == po_id
        assert detail["version"] == 1
        assert detail["supplierId"] == str(seeded["sup_active"])
        assert detail["currency"] == "CNY"
        assert detail["status"] == "draft"
        assert detail["total"] == {"amountMinor": 246900, "currency": "CNY"}
        assert detail["baseTotal"] == {"amountMinor": 246900, "currency": "CNY"}
        assert len(detail["lines"]) == 1
        line = detail["lines"][0]
        assert set(line.keys()) == {
            "internalSku",
            "qty",
            "unitPrice",
            "expectedAt",
            "lineAmount",
            "baseLineAmount",
        }
        assert line["internalSku"] == seeded["sku1"]
        assert line["qty"] == 2
        assert line["unitPrice"] == "12.345"
        assert line["expectedAt"].startswith("2026-12-01T00:00:00")
        assert line["lineAmount"] == {"amountMinor": 246900, "currency": "CNY"}
        assert line["baseLineAmount"] == {"amountMinor": 246900, "currency": "CNY"}

        # 7. list 分页/搜索/排序与不存在 id 404
        list_resp = client.get(
            "/api/v1/procurement/orders",
            params={"page": 1, "pageSize": 10, "q": seeded["sku1"], "sort": "-updatedAt"},
        )
        assert list_resp.status_code == 200, list_resp.text
        assert list_resp.json()["total"] == 1
        assert list_resp.json()["items"][0] == detail

        assert client.get(f"/api/v1/procurement/orders/{missing_id}").status_code == 404
        assert (
            client.post(
                f"/api/v1/procurement/orders/{missing_id}/submit",
                headers={"X-CSRF-Token": csrf},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/orders/{missing_id}/cancel",
                headers={"X-CSRF-Token": csrf},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
    engine.dispose()


def test_proc_po_fx_rate_and_fraction_precision(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_proc_fixtures(engine)
    admin = _make_user(engine, f"po-fx-{uuid4().hex[:8]}", roles=("owner_manager",))

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin

        # 1. CNY 禁传 rate -> 422 AMOUNT_NOT_ACCEPTED
        cny_with_rate = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "rate": "1",
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 1,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        )
        assert cny_with_rate.status_code == 422
        assert cny_with_rate.json()["code"] == "VALIDATION_FAILED"
        assert cny_with_rate.json()["details"]["rule"] == "AMOUNT_NOT_ACCEPTED"

        # 2. 外币缺 rate -> 422 FX_RATE_REQUIRED
        usd_missing_rate = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "USD",
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 1,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        )
        assert usd_missing_rate.status_code == 422
        assert usd_missing_rate.json()["code"] == "VALIDATION_FAILED"
        assert usd_missing_rate.json()["details"]["rule"] == "FX_RATE_REQUIRED"

        # 3. 浮点/科学计数法/零/负单价与汇率被拒绝
        for bad_rate in (7.25, "0", "-7.2", "7e0", "7.123456789"):
            bad_rate_resp = client.post(
                "/api/v1/procurement/orders",
                json={
                    "supplierId": str(seeded["sup_active"]),
                    "currency": "USD",
                    "rate": bad_rate,
                    "lines": [
                        {
                            "internalSku": seeded["sku1"],
                            "qty": 1,
                            "unitPrice": "10",
                            "expectedAt": "2026-12-01T00:00:00Z",
                        }
                    ],
                },
            )
            assert bad_rate_resp.status_code == 422

        for bad_price in (10.5, "0", "-1", "1e2", "1.123456789"):
            bad_price_resp = client.post(
                "/api/v1/procurement/orders",
                json={
                    "supplierId": str(seeded["sup_active"]),
                    "currency": "USD",
                    "rate": "7.2",
                    "lines": [
                        {
                            "internalSku": seeded["sku1"],
                            "qty": 1,
                            "unitPrice": bad_price,
                            "expectedAt": "2026-12-01T00:00:00Z",
                        }
                    ],
                },
            )
            assert bad_price_resp.status_code == 422

        # 4. 全整数 Fraction 半入折算验证:
        # 行1: qty=3, unitPrice="1.00005" -> 3 * 1.00005 * 10000 = 30001.5 -> round_half_up = 30002
        #      30002 * 7.5 = 225015.0 -> 225015
        # 行2: qty=1, unitPrice="0.0003" -> 3; 3 * 7.5 = 22.5 -> round_half_up = 23
        #      (验证 .5 半入而不是银行家舍入 22)
        # 汇总: total = 30005, baseTotal = 225038
        fx_create = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "USD",
                "rate": "7.5",
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 3,
                        "unitPrice": "1.00005",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    },
                    {
                        "internalSku": seeded["sku2"],
                        "qty": 1,
                        "unitPrice": "0.0003",
                        "expectedAt": "2026-12-02T00:00:00Z",
                    },
                ],
            },
        )
        assert fx_create.status_code == 201, fx_create.text
        po_id = fx_create.json()["id"]

        detail = client.get(f"/api/v1/procurement/orders/{po_id}").json()
        assert detail["rate"] == "7.5"
        assert detail["total"] == {"amountMinor": 30005, "currency": "USD"}
        assert detail["baseTotal"] == {"amountMinor": 225038, "currency": "CNY"}
        assert detail["lines"][0]["lineAmount"] == {"amountMinor": 30002, "currency": "USD"}
        assert detail["lines"][0]["baseLineAmount"] == {"amountMinor": 225015, "currency": "CNY"}
        assert detail["lines"][1]["lineAmount"] == {"amountMinor": 3, "currency": "USD"}
        assert detail["lines"][1]["baseLineAmount"] == {"amountMinor": 23, "currency": "CNY"}

        with Session(engine) as fresh:
            po_row = fresh.get(PurchaseOrder, UUID(po_id))
            assert po_row is not None
            assert po_row.fx_rate == Decimal("7.50000000")
            assert po_row.total_amount == Decimal("3.0005")
            assert po_row.base_total_amount == Decimal("22.5038")
    engine.dispose()


def test_proc_po_scope_dimension_unimplemented_and_warehouse_scope(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_proc_fixtures(engine)

    admin = _make_user(engine, f"po-sc-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    purchaser = _make_user(
        engine,
        f"po-sc-buyer-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=_PO_PERMISSIONS,
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    wh_a_user = _make_user(
        engine,
        f"po-sc-wha-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_PO_PERMISSIONS,
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    empty_user = _make_user(
        engine,
        f"po-sc-empty-{uuid4().hex[:8]}",
        roles=("store_operator",),
        permissions=_PO_PERMISSIONS,
    )

    with TestClient(app) as client:
        # 种子: wh_a 一条, wh_b 一条, 无仓(None)一条
        app.dependency_overrides[get_principal] = lambda: admin
        po_a_id = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 1,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        ).json()["id"]
        po_b_id = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "warehouseId": str(seeded["wh_b"]),
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 1,
                        "unitPrice": "20",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        ).json()["id"]
        po_none_id = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 1,
                        "unitPrice": "30",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        ).json()["id"]

        # 1. purchaser 未实现维度 purchaseOrder 拦截 403 SCOPE_DIMENSION_UNIMPLEMENTED (5 接口全部)
        app.dependency_overrides[get_principal] = lambda: purchaser
        for method, path, body in (
            ("get", "/api/v1/procurement/orders", None),
            ("get", f"/api/v1/procurement/orders/{po_a_id}", None),
            (
                "post",
                "/api/v1/procurement/orders",
                {
                    "supplierId": str(seeded["sup_active"]),
                    "currency": "CNY",
                    "warehouseId": str(seeded["wh_a"]),
                    "lines": [
                        {
                            "internalSku": seeded["sku1"],
                            "qty": 1,
                            "unitPrice": "10",
                            "expectedAt": "2026-12-01T00:00:00Z",
                        }
                    ],
                },
            ),
            ("post", f"/api/v1/procurement/orders/{po_a_id}/submit", {"expectedVersion": 1}),
            ("post", f"/api/v1/procurement/orders/{po_a_id}/cancel", {"expectedVersion": 1}),
        ):
            resp = client.get(path) if method == "get" else client.post(path, json=body)
            assert resp.status_code == 403, f"{method} {path}: {resp.text}"
            assert resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

        # 2. wh_a_user: 列表可见 wh_a 与 None, 不可见 wh_b; 读 wh_b 404; 写 wh_b 403; 禁 transit 422
        app.dependency_overrides[get_principal] = lambda: wh_a_user
        list_wha = client.get("/api/v1/procurement/orders")
        assert list_wha.status_code == 200
        visible_ids = {item["id"] for item in list_wha.json()["items"]}
        assert visible_ids == {po_a_id, po_none_id}

        assert client.get(f"/api/v1/procurement/orders/{po_a_id}").status_code == 200
        assert client.get(f"/api/v1/procurement/orders/{po_none_id}").status_code == 200
        assert client.get(f"/api/v1/procurement/orders/{po_b_id}").status_code == 404

        create_out_scope = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "warehouseId": str(seeded["wh_b"]),
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 1,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        )
        assert create_out_scope.status_code == 403
        assert create_out_scope.json()["code"] == "DATA_SCOPE_DENIED"

        for transit_id in (TRANSIT_WAREHOUSE_ID, seeded["wh_transit"]):
            transit_resp = client.post(
                "/api/v1/procurement/orders",
                json={
                    "supplierId": str(seeded["sup_active"]),
                    "currency": "CNY",
                    "warehouseId": str(transit_id),
                    "lines": [
                        {
                            "internalSku": seeded["sku1"],
                            "qty": 1,
                            "unitPrice": "10",
                            "expectedAt": "2026-12-01T00:00:00Z",
                        }
                    ],
                },
            )
            assert transit_resp.status_code == 422
            assert transit_resp.json()["details"]["rule"] == "KIND_TRANSIT_FORBIDDEN"

        sub_out = client.post(
            f"/api/v1/procurement/orders/{po_b_id}/submit",
            json={"expectedVersion": 1},
        )
        assert sub_out.status_code == 403
        assert sub_out.json()["code"] == "DATA_SCOPE_DENIED"

        cancel_out = client.post(
            f"/api/v1/procurement/orders/{po_b_id}/cancel",
            json={"expectedVersion": 1},
        )
        assert cancel_out.status_code == 403
        assert cancel_out.json()["code"] == "DATA_SCOPE_DENIED"

        # 3. empty_user 空仓库范围: list 返回空, get 全 404, 写带仓返回 403
        app.dependency_overrides[get_principal] = lambda: empty_user
        empty_list = client.get("/api/v1/procurement/orders")
        assert empty_list.status_code == 200
        assert empty_list.json() == {"items": [], "page": 1, "pageSize": 20, "total": 0}
        assert client.get(f"/api/v1/procurement/orders/{po_a_id}").status_code == 404
        assert client.get(f"/api/v1/procurement/orders/{po_none_id}").status_code == 404
        empty_write = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 1,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        )
        assert empty_write.status_code == 403
        assert empty_write.json()["code"] == "DATA_SCOPE_DENIED"

        # 空仓库范围对 warehouseId=None 的无仓采购单写路径 (create/submit/cancel) 一律 403
        empty_create_none = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 1,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        )
        assert empty_create_none.status_code == 403
        assert empty_create_none.json()["code"] == "DATA_SCOPE_DENIED"

        empty_submit_none = client.post(
            f"/api/v1/procurement/orders/{po_none_id}/submit",
            json={"expectedVersion": 1},
        )
        assert empty_submit_none.status_code == 403
        assert empty_submit_none.json()["code"] == "DATA_SCOPE_DENIED"

        empty_cancel_none = client.post(
            f"/api/v1/procurement/orders/{po_none_id}/cancel",
            json={"expectedVersion": 1, "reason": "空仓范围作废无仓订单"},
        )
        assert empty_cancel_none.status_code == 403
        assert empty_cancel_none.json()["code"] == "DATA_SCOPE_DENIED"
    engine.dispose()


def test_proc_po_ai_risk_tiers_projection_undo_cancel_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_proc_fixtures(engine)

    approver = _make_user(
        engine, f"po-approver-{uuid4().hex[:8]}", roles=("owner_manager", "finance")
    )
    initiator = _make_user(
        engine,
        f"po-init-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(*_PO_PERMISSIONS, "agent_suggestion:create"),
        warehouse_ids=(seeded["wh_a"],),
        granter_id=approver.user_id,
    )
    agent_initiator = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="po-agent",
        on_behalf_of=initiator.user_id,
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. Agent create (medium) -> 可 24h 撤销删除草稿及明细
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        ai_create_undo = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "ai-po-undo-1", "X-Request-ID": "req-ai-po-undo-1"},
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 2,
                        "unitPrice": "15",
                        "expectedAt": "2026-12-01T00:00:00Z",
                    }
                ],
            },
        )
        assert ai_create_undo.status_code == 201, ai_create_undo.text
        undo_po_id = ai_create_undo.json()["id"]
        undo_id = ai_create_undo.json()["undoId"]
        assert ai_create_undo.json()["status"] == "draft"

        app.dependency_overrides[get_principal] = lambda: initiator
        undo_resp = client.post(
            f"/api/v1/agent/suggestions/{undo_id}/undo",
            headers={"X-Request-ID": "req-po-undo-exec"},
        )
        assert undo_resp.status_code == 200, undo_resp.text
        assert undo_resp.json()["undone"] is True
        assert client.get(f"/api/v1/procurement/orders/{undo_po_id}").status_code == 404
        with Session(engine) as fresh:
            assert fresh.get(PurchaseOrder, UUID(undo_po_id)) is None
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(PurchaseOrderLine)
                    .where(PurchaseOrderLine.po_id == UUID(undo_po_id))
                )
                == 0
            )

        # 2. 配置 WorkflowRule 指向 approver, 测试 submit (high) 投影:
        #    draft -> pending (DB 仍为 draft) -> rejected (DB 仍为 draft)
        #    -> pending -> approved (DB 落库 approved, v2)
        with Session(engine) as session, session.begin():
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="purchaseorder",
                    version=1,
                    steps_json=[{"kind": "specific_user", "userId": str(approver.user_id)}],
                    enabled=True,
                    updated_at=datetime.now(UTC),
                )
            )

        app.dependency_overrides[get_principal] = lambda: agent_initiator
        ai_create_flow = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "ai-po-flow-1", "X-Request-ID": "req-ai-po-flow-1"},
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "USD",
                "rate": "7.2",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 5,
                        "unitPrice": "10",
                        "expectedAt": "2026-12-05T00:00:00Z",
                    }
                ],
            },
        )
        assert ai_create_flow.status_code == 201, ai_create_flow.text
        po_id = ai_create_flow.json()["id"]
        undo2_id = ai_create_flow.json()["undoId"]

        # 版本冲突 409
        bad_ver_sub = client.post(
            f"/api/v1/procurement/orders/{po_id}/submit",
            json={"expectedVersion": 99},
        )
        assert bad_ver_sub.status_code == 409
        assert bad_ver_sub.json()["code"] == "CONFLICT_VERSION"

        # Agent 提交审批 -> state="pending", applied=False
        ai_submit = client.post(
            f"/api/v1/procurement/orders/{po_id}/submit",
            headers={"Idempotency-Key": "ai-po-sub-1", "X-Request-ID": "req-ai-po-sub-1"},
            json={"expectedVersion": 1, "comment": "AI 提交采购单"},
        )
        assert ai_submit.status_code == 200, ai_submit.text
        assert ai_submit.json()["state"] == "pending"
        assert ai_submit.json()["applied"] is False
        app1_id = ai_submit.json()["approvalId"]

        # 审批前 DB 保持 draft 与 version=1, 但 get/list 投影为 pending
        with Session(engine) as fresh:
            db_row = fresh.get(PurchaseOrder, UUID(po_id))
            assert db_row is not None and db_row.status == "draft" and db_row.version == 1
            assert db_row.origin == "agent"

        app.dependency_overrides[get_principal] = lambda: initiator
        assert client.get(f"/api/v1/procurement/orders/{po_id}").json()["status"] == "pending"
        list_pending = client.get("/api/v1/procurement/orders", params={"q": "pending"})
        assert any(
            item["id"] == po_id and item["status"] == "pending"
            for item in list_pending.json()["items"]
        )

        # 未决审批期间禁止撤销删除草稿 (409), 禁止再次 submit (409), 真人禁止 cancel (409)
        assert client.post(f"/api/v1/agent/suggestions/{undo2_id}/undo").status_code == 409
        resubmit_pending = client.post(
            f"/api/v1/procurement/orders/{po_id}/submit",
            json={"expectedVersion": 1},
        )
        assert resubmit_pending.status_code == 409
        assert resubmit_pending.json()["code"] == "ILLEGAL_TRANSITION"

        cancel_pending = client.post(
            f"/api/v1/procurement/orders/{po_id}/cancel",
            json={"expectedVersion": 1, "reason": "待审中尝试作废"},
        )
        assert cancel_pending.status_code == 409
        assert cancel_pending.json()["code"] == "ILLEGAL_TRANSITION"

        # 审批驳回 -> DB 仍保持 draft, get/list 投影为 rejected
        app.dependency_overrides[get_principal] = lambda: approver
        reject_resp = client.post(
            f"/api/v1/approvals/{app1_id}/decide",
            json={"decision": "reject", "comment": "单价偏高"},
        )
        assert reject_resp.status_code == 200, reject_resp.text
        assert reject_resp.json()["status"] == "rejected"

        with Session(engine) as fresh:
            db_row = fresh.get(PurchaseOrder, UUID(po_id))
            assert db_row is not None and db_row.status == "draft" and db_row.version == 1

        app.dependency_overrides[get_principal] = lambda: initiator
        assert client.get(f"/api/v1/procurement/orders/{po_id}").json()["status"] == "rejected"
        list_rejected = client.get("/api/v1/procurement/orders", params={"q": "rejected"})
        assert any(
            item["id"] == po_id and item["status"] == "rejected"
            for item in list_rejected.json()["items"]
        )

        # 驳回后允许再次 submit -> 重新投影 pending -> 批准后落库 approved, version=2
        hum_resubmit = client.post(
            f"/api/v1/procurement/orders/{po_id}/submit",
            headers={"Idempotency-Key": "hum-po-sub-2", "X-Request-ID": "req-hum-po-sub-2"},
            json={"expectedVersion": 1, "reason": "已重新议价"},
        )
        assert hum_resubmit.status_code == 200, hum_resubmit.text
        assert hum_resubmit.json()["state"] == "pending"
        app2_id = hum_resubmit.json()["approvalId"]
        assert client.get(f"/api/v1/procurement/orders/{po_id}").json()["status"] == "pending"

        app.dependency_overrides[get_principal] = lambda: approver
        approve_resp = client.post(
            f"/api/v1/approvals/{app2_id}/decide",
            json={"decision": "approve", "comment": "同意采购"},
        )
        assert approve_resp.status_code == 200, approve_resp.text
        assert approve_resp.json()["status"] == "approved"

        with Session(engine) as fresh:
            db_row = fresh.get(PurchaseOrder, UUID(po_id))
            assert db_row is not None and db_row.status == "approved" and db_row.version == 2

        # 已审批状态不可再次 submit (409)
        app.dependency_overrides[get_principal] = lambda: initiator
        assert client.get(f"/api/v1/procurement/orders/{po_id}").json()["status"] == "approved"
        resubmit_approved = client.post(
            f"/api/v1/procurement/orders/{po_id}/submit",
            json={"expectedVersion": 2},
        )
        assert resubmit_approved.status_code == 409
        assert resubmit_approved.json()["code"] == "ILLEGAL_TRANSITION"

        # 3. cancel (critical): AI 调用拒绝 403 AI_AUTONOMY_CAPPED;
        #    真人对 approved/draft 作废成功, 再次作废 409
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        ai_cancel = client.post(
            f"/api/v1/procurement/orders/{po_id}/cancel",
            json={"expectedVersion": 2, "reason": "AI 尝试作废"},
        )
        assert ai_cancel.status_code == 403
        assert ai_cancel.json()["code"] == "AI_AUTONOMY_CAPPED"

        app.dependency_overrides[get_principal] = lambda: initiator
        bad_ver_cancel = client.post(
            f"/api/v1/procurement/orders/{po_id}/cancel",
            json={"expectedVersion": 1, "reason": "旧版本作废"},
        )
        assert bad_ver_cancel.status_code == 409
        assert bad_ver_cancel.json()["code"] == "CONFLICT_VERSION"

        hum_cancel = client.post(
            f"/api/v1/procurement/orders/{po_id}/cancel",
            headers={"Idempotency-Key": "hum-po-cancel-1", "X-Request-ID": "req-hum-po-cancel-1"},
            json={"expectedVersion": 2, "reason": "计划调整作废"},
        )
        assert hum_cancel.status_code == 200, hum_cancel.text
        assert hum_cancel.json()["status"] == "cancelled"
        assert hum_cancel.json()["version"] == 3

        recancel = client.post(
            f"/api/v1/procurement/orders/{po_id}/cancel",
            json={"expectedVersion": 3, "reason": "重复作废"},
        )
        assert recancel.status_code == 409
        assert recancel.json()["code"] == "ILLEGAL_TRANSITION"

        # 验证草稿也可由真人直接作废, 且存在收货数量(>0)的订单作废返回 409
        draft_po_id = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": seeded["sku2"],
                        "qty": 4,
                        "unitPrice": "25",
                        "expectedAt": "2026-12-06T00:00:00Z",
                    }
                ],
            },
        ).json()["id"]
        draft_cancel = client.post(
            f"/api/v1/procurement/orders/{draft_po_id}/cancel",
            json={"expectedVersion": 1, "reason": "草稿直接作废"},
        )
        assert draft_cancel.status_code == 200
        assert draft_cancel.json()["status"] == "cancelled"
        assert draft_cancel.json()["version"] == 2

        # 模拟已有部分收货数量的 approved 订单不可作废
        received_po_id = client.post(
            "/api/v1/procurement/orders",
            json={
                "supplierId": str(seeded["sup_active"]),
                "currency": "CNY",
                "warehouseId": str(seeded["wh_a"]),
                "lines": [
                    {
                        "internalSku": seeded["sku1"],
                        "qty": 5,
                        "unitPrice": "20",
                        "expectedAt": "2026-12-06T00:00:00Z",
                    }
                ],
            },
        ).json()["id"]
        with Session(engine) as session, session.begin():
            po_rec = session.get(PurchaseOrder, UUID(received_po_id))
            assert po_rec is not None
            po_rec.status = "approved"
            line_rec = session.scalar(
                select(PurchaseOrderLine).where(PurchaseOrderLine.po_id == UUID(received_po_id))
            )
            assert line_rec is not None
            line_rec.received_qty = 1
        rec_cancel = client.post(
            f"/api/v1/procurement/orders/{received_po_id}/cancel",
            json={"expectedVersion": 1, "reason": "已收货尝试作废"},
        )
        assert rec_cancel.status_code == 409
        assert rec_cancel.json()["code"] == "ILLEGAL_TRANSITION"

    # 4. 全新 Session 审计、事件与版本核验
    with Session(engine) as fresh:
        ai_audits = list(
            fresh.scalars(
                select(AuditLog).where(
                    AuditLog.target_type == "PurchaseOrder",
                    AuditLog.action.in_(("PurchaseOrder.create", "PurchaseOrder.submit")),
                    AuditLog.request_id.in_(("req-ai-po-flow-1", "req-ai-po-sub-1")),
                )
            )
        )
        assert len(ai_audits) == 2
        for audit in ai_audits:
            assert audit.actor_type == "agent"
            assert audit.on_behalf_of == str(initiator.user_id)

        cancel_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "PurchaseOrder",
                AuditLog.action == "PurchaseOrder.cancel",
                AuditLog.request_id == "req-hum-po-cancel-1",
            )
        )
        assert cancel_audit is not None
        assert cancel_audit.actor_type == "human"
        assert cancel_audit.actor_user_id == initiator.user_id

        events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(EntityEvent.entity_type == "PurchaseOrder")
            )
        )
        assert "purchase_order.created" in events
        assert "purchase_order.submitted" in events
        assert "purchase_order.cancelled" in events
        assert "notification.daily_summary" in events
        assert "approval.decided" in events

        max_ev = fresh.scalar(
            select(func.max(EntityVersion.version)).where(
                EntityVersion.entity_type == "PurchaseOrder",
                EntityVersion.entity_id == po_id,
            )
        )
        assert max_ev == 3

        approved_count = fresh.scalar(
            select(func.count())
            .select_from(Approval)
            .where(
                Approval.target_type == "PurchaseOrder",
                Approval.target_id == po_id,
                Approval.state == "approved",
            )
        )
        assert approved_count == 1

    engine.dispose()


def test_proc_po_idempotency_isolation_grant_revoke_and_permission_revoke(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_proc_fixtures(engine)

    admin = _make_user(engine, f"po-id-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    user_a = _make_user(
        engine,
        f"po-id-a-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_PO_PERMISSIONS,
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    user_b = _make_user(
        engine,
        f"po-id-b-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_PO_PERMISSIONS,
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )

    create_body = {
        "supplierId": str(seeded["sup_active"]),
        "currency": "CNY",
        "warehouseId": str(seeded["wh_a"]),
        "lines": [
            {
                "internalSku": seeded["sku1"],
                "qty": 2,
                "unitPrice": "18.5",
                "expectedAt": "2026-12-10T00:00:00Z",
            }
        ],
    }

    with TestClient(app) as client:
        # 1. A 创建、同键同体回放、同键不同体 409、B 同键独立执行
        app.dependency_overrides[get_principal] = lambda: user_a
        c1 = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "po-idem-c1"},
            json=create_body,
        )
        assert c1.status_code == 201, c1.text
        c_replay = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "po-idem-c1"},
            json=create_body,
        )
        assert c_replay.status_code == 201
        assert c_replay.json() == c1.json()

        conflict_body = {
            **create_body,
            "currency": "USD",
            "rate": "7.1",
        }
        c_conflict = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "po-idem-c1"},
            json=conflict_body,
        )
        assert c_conflict.status_code == 409
        assert c_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        app.dependency_overrides[get_principal] = lambda: user_b
        c_other = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "po-idem-c1"},
            json=create_body,
        )
        assert c_other.status_code == 201
        assert c_other.json()["id"] != c1.json()["id"]

        # 2. A 提交与作废幂等回放 (无审批人时真人直通 approved -> cancel)
        app.dependency_overrides[get_principal] = lambda: user_a
        po_a_id = c1.json()["id"]
        sub1 = client.post(
            f"/api/v1/procurement/orders/{po_a_id}/submit",
            headers={"Idempotency-Key": "po-idem-sub1"},
            json={"expectedVersion": 1},
        )
        assert sub1.status_code == 200, sub1.text
        assert sub1.json()["status"] == "approved"
        sub_replay = client.post(
            f"/api/v1/procurement/orders/{po_a_id}/submit",
            headers={"Idempotency-Key": "po-idem-sub1"},
            json={"expectedVersion": 1},
        )
        assert sub_replay.status_code == 200
        assert sub_replay.json() == sub1.json()

        can1 = client.post(
            f"/api/v1/procurement/orders/{po_a_id}/cancel",
            headers={"Idempotency-Key": "po-idem-can1"},
            json={"expectedVersion": 2, "reason": "幂等作废"},
        )
        assert can1.status_code == 200, can1.text
        assert can1.json()["status"] == "cancelled"
        can_replay = client.post(
            f"/api/v1/procurement/orders/{po_a_id}/cancel",
            headers={"Idempotency-Key": "po-idem-can1"},
            json={"expectedVersion": 2, "reason": "幂等作废"},
        )
        assert can_replay.status_code == 200
        assert can_replay.json() == can1.json()

        # 3. 撤回 UserWarehouseGrant 后回放 -> 全部 403 DATA_SCOPE_DENIED (非 200 回放)
        with Session(engine) as session, session.begin():
            for grant in session.scalars(
                select(UserWarehouseGrant).where(UserWarehouseGrant.user_id == user_a.user_id)
            ):
                session.delete(grant)

        revoked_wh_create = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "po-idem-c1"},
            json=create_body,
        )
        assert revoked_wh_create.status_code == 403
        assert revoked_wh_create.json()["code"] == "DATA_SCOPE_DENIED"

        revoked_wh_sub = client.post(
            f"/api/v1/procurement/orders/{po_a_id}/submit",
            headers={"Idempotency-Key": "po-idem-sub1"},
            json={"expectedVersion": 1},
        )
        assert revoked_wh_sub.status_code == 403
        assert revoked_wh_sub.json()["code"] == "DATA_SCOPE_DENIED"

        revoked_wh_can = client.post(
            f"/api/v1/procurement/orders/{po_a_id}/cancel",
            headers={"Idempotency-Key": "po-idem-can1"},
            json={"expectedVersion": 2, "reason": "幂等作废"},
        )
        assert revoked_wh_can.status_code == 403
        assert revoked_wh_can.json()["code"] == "DATA_SCOPE_DENIED"

        # 4. 撤回 IamPermissionOverride 后回放 -> 404
        with Session(engine) as session, session.begin():
            for ov in session.scalars(
                select(IamPermissionOverride).where(IamPermissionOverride.user_id == user_a.user_id)
            ):
                session.delete(ov)

        assert (
            client.post(
                "/api/v1/procurement/orders",
                headers={"Idempotency-Key": "po-idem-c1"},
                json=create_body,
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/orders/{po_a_id}/submit",
                headers={"Idempotency-Key": "po-idem-sub1"},
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/orders/{po_a_id}/cancel",
                headers={"Idempotency-Key": "po-idem-can1"},
                json={"expectedVersion": 2, "reason": "幂等作废"},
            ).status_code
            == 404
        )
    engine.dispose()


def test_proc_po_empty_scope_none_warehouse_replay_and_undo_denied(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_proc_fixtures(engine)

    admin = _make_user(engine, f"po-none-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    user_a = _make_user(
        engine,
        f"po-none-a-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(*_PO_PERMISSIONS, "agent_suggestion:create"),
        warehouse_ids=(seeded["wh_a"],),
        granter_id=admin.user_id,
    )
    agent_a = Principal(
        user_id=user_a.user_id,
        roles=user_a.roles,
        actor_type=ActorType.AGENT,
        agent_id="po-none-agent",
        on_behalf_of=user_a.user_id,
        channel="mcp",
    )

    none_create_body = {
        "supplierId": str(seeded["sup_active"]),
        "currency": "CNY",
        "lines": [
            {
                "internalSku": seeded["sku1"],
                "qty": 2,
                "unitPrice": "12",
                "expectedAt": "2026-12-10T00:00:00Z",
            }
        ],
    }

    with TestClient(app) as client:
        # 1. 有 wh_a 授权时, 创建无仓 PO 并执行 submit / cancel, 同时保留一条无仓草稿供撤销测试
        app.dependency_overrides[get_principal] = lambda: user_a
        c_none = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "po-none-create"},
            json=none_create_body,
        )
        assert c_none.status_code == 201, c_none.text
        po_none_id = c_none.json()["id"]

        sub_none = client.post(
            f"/api/v1/procurement/orders/{po_none_id}/submit",
            headers={"Idempotency-Key": "po-none-submit"},
            json={"expectedVersion": 1},
        )
        assert sub_none.status_code == 200, sub_none.text
        assert sub_none.json()["status"] == "approved"

        can_none = client.post(
            f"/api/v1/procurement/orders/{po_none_id}/cancel",
            headers={"Idempotency-Key": "po-none-cancel"},
            json={"expectedVersion": 2, "reason": "无仓作废"},
        )
        assert can_none.status_code == 200, can_none.text
        assert can_none.json()["status"] == "cancelled"

        app.dependency_overrides[get_principal] = lambda: agent_a
        c_none_draft = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "po-none-draft-undo"},
            json=none_create_body,
        )
        assert c_none_draft.status_code == 201, c_none_draft.text
        po_none_draft_id = c_none_draft.json()["id"]
        undo_none_draft_id = c_none_draft.json()["undoId"]

        # 2. 撤回全部 UserWarehouseGrant 使 w_scope 变为空集合
        with Session(engine) as session, session.begin():
            for grant in session.scalars(
                select(UserWarehouseGrant).where(UserWarehouseGrant.user_id == user_a.user_id)
            ):
                session.delete(grant)

        # 3. 同键回放无仓 PO 的 create / submit / cancel 均返回 403 DATA_SCOPE_DENIED
        app.dependency_overrides[get_principal] = lambda: user_a
        replay_create = client.post(
            "/api/v1/procurement/orders",
            headers={"Idempotency-Key": "po-none-create"},
            json=none_create_body,
        )
        assert replay_create.status_code == 403
        assert replay_create.json()["code"] == "DATA_SCOPE_DENIED"

        replay_submit = client.post(
            f"/api/v1/procurement/orders/{po_none_id}/submit",
            headers={"Idempotency-Key": "po-none-submit"},
            json={"expectedVersion": 1},
        )
        assert replay_submit.status_code == 403
        assert replay_submit.json()["code"] == "DATA_SCOPE_DENIED"

        replay_cancel = client.post(
            f"/api/v1/procurement/orders/{po_none_id}/cancel",
            headers={"Idempotency-Key": "po-none-cancel"},
            json={"expectedVersion": 2, "reason": "无仓作废"},
        )
        assert replay_cancel.status_code == 403
        assert replay_cancel.json()["code"] == "DATA_SCOPE_DENIED"

        # 4. 空仓库范围撤销无仓 PO 草稿返回 403 DATA_SCOPE_DENIED, 且草稿未被删除
        undo_denied = client.post(f"/api/v1/agent/suggestions/{undo_none_draft_id}/undo")
        assert undo_denied.status_code == 403
        assert undo_denied.json()["code"] == "DATA_SCOPE_DENIED"

        with Session(engine) as fresh:
            assert fresh.get(PurchaseOrder, UUID(po_none_draft_id)) is not None
    engine.dispose()
