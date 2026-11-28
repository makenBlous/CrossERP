"""P2-02-rfq 询价、报价、定标、登记发送与站内通知 6 接口完整测试。"""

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
from crosserp.api.routers.proc_rfqs import (
    get_procurement_rfqs,
    get_procurement_rfqs_by_id,
    post_procurement_rfqs,
    post_procurement_rfqs_by_id_award,
    post_procurement_rfqs_by_id_quotes,
    post_procurement_rfqs_by_id_send,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    Brand,
    Category,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    Notification,
    PurchaseOrder,
    PurchaseOrderLine,
    Rfq,
    RfqLine,
    RfqQuote,
    Sku,
    Store,
    Supplier,
    UserRole,
    UserWarehouseGrant,
    Warehouse,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

_RFQ_PERMISSIONS = (
    "request_for_quotation:read",
    "request_for_quotation:create",
    "request_for_quotation:write",
    "request_for_quotation:submit",
)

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
        user = create_user(session, username=username, password="Rfq-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="rfq api test",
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


def _login(client: TestClient, username: str, password: str = "Rfq-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_rfq_fixtures(engine: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    sup_a = uuid4()
    sup_b = uuid4()
    sup_draft = uuid4()
    sup_blocked = uuid4()
    sup_other = uuid4()
    store_id = uuid4()
    brand_id = uuid4()
    category_id = uuid4()
    wh_id = uuid4()

    with Session(engine) as session, session.begin():
        session.add_all(
            [
                Supplier(
                    id=sup_a,
                    name="询价供应商A",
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
                    id=sup_b,
                    name="询价供应商B",
                    currency="CNY",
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
                    id=sup_other,
                    name="询价供应商C",
                    currency="CNY",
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
                    name="草稿供应商",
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
                    name="停用供应商",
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
                Warehouse(
                    id=wh_id,
                    name="华东采购仓",
                    kind="domestic",
                    country="CN",
                    owner="ops",
                    status="active",
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Store(
                    id=store_id,
                    platform="amazon",
                    marketplace="US",
                    name="询价测试店铺",
                    currency="USD",
                ),
                Brand(
                    id=brand_id,
                    name="询价测试品牌",
                    active=True,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
                Category(
                    id=category_id,
                    name="询价测试类目",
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
                    platform_sku="AMZ-RFQ-001",
                    internal_sku="RFQ-SKU-001",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="测试商品一",
                    active=True,
                ),
                Sku(
                    id=uuid4(),
                    store_id=store_id,
                    platform_sku="AMZ-RFQ-002",
                    internal_sku="RFQ-SKU-002",
                    brand_id=brand_id,
                    category_id=category_id,
                    title="测试商品二",
                    active=True,
                ),
            ]
        )

    return {
        "sup_a": sup_a,
        "sup_b": sup_b,
        "sup_other": sup_other,
        "sup_draft": sup_draft,
        "sup_blocked": sup_blocked,
        "wh_id": wh_id,
        "sku1": "RFQ-SKU-001",
        "sku2": "RFQ-SKU-002",
    }


def test_proc_rfq_openapi_contract(api_database: str) -> None:
    from crosserp.api.routers import proc_rfqs

    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (get_procurement_rfqs, "/api/v1/procurement/rfqs", "get", "none"),
        (post_procurement_rfqs, "/api/v1/procurement/rfqs", "post", "dispatcher"),
        (get_procurement_rfqs_by_id, "/api/v1/procurement/rfqs/{id}", "get", "none"),
        (
            post_procurement_rfqs_by_id_quotes,
            "/api/v1/procurement/rfqs/{id}/quotes",
            "post",
            "dispatcher",
        ),
        (
            post_procurement_rfqs_by_id_award,
            "/api/v1/procurement/rfqs/{id}/award",
            "post",
            "dispatcher",
        ),
        (
            post_procurement_rfqs_by_id_send,
            "/api/v1/procurement/rfqs/{id}/send",
            "post",
            "dispatcher",
        ),
    ]
    for endpoint, path, method, idempotency in expected:
        assert path in generated and method in generated[path]
        meta = ENDPOINT_METADATA[endpoint]
        draft_op = draft_paths[path][method]
        draft_x = draft_op["x-crosserp"]
        assert meta.entity == draft_x["entity"]
        assert meta.action == draft_x["action"]
        assert meta.permission == draft_x["permission"]
        assert meta.risk_tier == draft_x["riskTier"]
        assert meta.idempotency == idempotency

    assert "201" in draft_paths["/api/v1/procurement/rfqs"]["post"]["responses"]
    assert "201" in draft_paths["/api/v1/procurement/rfqs/{id}/quotes"]["post"]["responses"]

    rfq_routes = {
        (getattr(route, "path", ""), tuple(sorted(getattr(route, "methods", set())))): route
        for route in proc_rfqs.router.routes
    }
    assert getattr(rfq_routes[("/procurement/rfqs", ("POST",))], "status_code", None) == 201
    assert (
        getattr(rfq_routes[("/procurement/rfqs/{id}/quotes", ("POST",))], "status_code", None)
        == 201
    )
    app.state.database_engine.dispose()


def test_proc_rfq_auth_csrf_permissions_and_validation(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_rfq_fixtures(engine)

    admin = _make_user(engine, f"rfq-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    no_perm = _make_user(engine, f"rfq-noperm-{uuid4().hex[:8]}", roles=("external_viewer",))

    with TestClient(app) as client:
        # 1. 未登录 401
        assert client.get("/api/v1/procurement/rfqs").status_code == 401
        assert client.post("/api/v1/procurement/rfqs", json={}).status_code == 401

        # 2. Cookie 会话缺少 CSRF 403, 带 CSRF 成功
        cookie_user = _make_user(
            engine,
            f"rfq-cookie-{uuid4().hex[:8]}",
            roles=("owner_manager",),
        )
        with Session(engine) as session:
            from crosserp.db.schema import AppUser

            u = session.get(AppUser, cookie_user.user_id)
            assert u is not None
            cookie_username = u.username
        csrf = _login(client, cookie_username)
        no_csrf_resp = client.post(
            "/api/v1/procurement/rfqs",
            json={
                "supplierIds": [str(seeded["sup_a"])],
                "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
                "dueAt": "2026-12-15",
            },
        )
        assert no_csrf_resp.status_code == 403
        with_csrf_resp = client.post(
            "/api/v1/procurement/rfqs",
            headers={"X-CSRF-Token": csrf},
            json={
                "supplierIds": [str(seeded["sup_a"]), str(seeded["sup_a"])],
                "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
                "dueAt": "2026-12-15",
            },
        )
        assert with_csrf_resp.status_code == 201, with_csrf_resp.text
        created_id = with_csrf_resp.json()["id"]
        # supplierIds 去重验证
        assert with_csrf_resp.json()["supplierIds"] == [str(seeded["sup_a"])]
        assert with_csrf_resp.json()["status"] == "draft"
        assert with_csrf_resp.json()["delivery"] == "not_applicable"
        assert with_csrf_resp.json()["version"] == 1

        # 3. 无权限 404 (清理 Cookie 会话以免 _write_guard 拦截未带 CSRF)
        client.cookies.clear()
        app.dependency_overrides[get_principal] = lambda: no_perm
        assert client.get("/api/v1/procurement/rfqs").status_code == 404
        assert client.get(f"/api/v1/procurement/rfqs/{created_id}").status_code == 404
        assert (
            client.post(
                "/api/v1/procurement/rfqs",
                json={
                    "supplierIds": [str(seeded["sup_a"])],
                    "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                    "dueAt": "2026-12-15",
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{created_id}/send",
                json={"expectedVersion": 1},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{created_id}/quotes",
                json={
                    "expectedVersion": 1,
                    "supplierId": str(seeded["sup_a"]),
                    "lines": [
                        {"internalSku": seeded["sku1"], "unitPrice": "10", "currency": "CNY"}
                    ],
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{created_id}/award",
                json={"expectedVersion": 1, "supplierId": str(seeded["sup_a"])},
            ).status_code
            == 404
        )

        # 4. 不存在 404 与 extra="forbid" / 静态校验 422
        app.dependency_overrides[get_principal] = lambda: admin
        assert client.get(f"/api/v1/procurement/rfqs/{uuid4()}").status_code == 404
        assert client.get("/api/v1/procurement/rfqs/not-a-uuid").status_code == 404

        assert (
            client.post(
                "/api/v1/procurement/rfqs",
                json={
                    "supplierIds": [str(seeded["sup_a"])],
                    "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                    "dueAt": "2026-12-15",
                    "extraField": "nope",
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/procurement/rfqs",
                json={
                    "supplierIds": [str(uuid4())],
                    "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                    "dueAt": "2026-12-15",
                },
            ).status_code
            == 404
        )
        for bad_sup in (seeded["sup_draft"], seeded["sup_blocked"]):
            assert (
                client.post(
                    "/api/v1/procurement/rfqs",
                    json={
                        "supplierIds": [str(bad_sup)],
                        "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                        "dueAt": "2026-12-15",
                    },
                ).status_code
                == 422
            )
        # 重复 SKU / 不存在 SKU / 非法 dueAt
        for bad_body in (
            {
                "supplierIds": [str(seeded["sup_a"])],
                "lines": [
                    {"internalSku": seeded["sku1"], "qty": 1},
                    {"internalSku": seeded["sku1"], "qty": 2},
                ],
                "dueAt": "2026-12-15",
            },
            {
                "supplierIds": [str(seeded["sup_a"])],
                "lines": [{"internalSku": "NO-SUCH-SKU", "qty": 1}],
                "dueAt": "2026-12-15",
            },
            {
                "supplierIds": [str(seeded["sup_a"])],
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                "dueAt": 20261215,
            },
            {
                "supplierIds": [str(seeded["sup_a"])],
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                "dueAt": "2026-12-15T00:00:00Z",
            },
        ):
            assert client.post("/api/v1/procurement/rfqs", json=bad_body).status_code == 422
    engine.dispose()


def test_proc_rfq_scope_dimension_unimplemented(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_rfq_fixtures(engine)

    admin = _make_user(engine, f"rfq-sc-admin-{uuid4().hex[:8]}", roles=("owner_manager",))
    purchaser = _make_user(
        engine,
        f"rfq-sc-buyer-{uuid4().hex[:8]}",
        roles=("purchaser",),
        permissions=_RFQ_PERMISSIONS,
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin
        rfq_id = client.post(
            "/api/v1/procurement/rfqs",
            json={
                "supplierIds": [str(seeded["sup_a"])],
                "lines": [{"internalSku": seeded["sku1"], "qty": 3}],
                "dueAt": "2026-12-20",
            },
        ).json()["id"]

        app.dependency_overrides[get_principal] = lambda: purchaser
        for method, path, body in (
            ("get", "/api/v1/procurement/rfqs", None),
            ("get", f"/api/v1/procurement/rfqs/{rfq_id}", None),
            (
                "post",
                "/api/v1/procurement/rfqs",
                {
                    "supplierIds": [str(seeded["sup_a"])],
                    "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                    "dueAt": "2026-12-20",
                },
            ),
            ("post", f"/api/v1/procurement/rfqs/{rfq_id}/send", {"expectedVersion": 1}),
            (
                "post",
                f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
                {
                    "expectedVersion": 1,
                    "supplierId": str(seeded["sup_a"]),
                    "lines": [
                        {"internalSku": seeded["sku1"], "unitPrice": "10", "currency": "CNY"}
                    ],
                },
            ),
            (
                "post",
                f"/api/v1/procurement/rfqs/{rfq_id}/award",
                {"expectedVersion": 1, "supplierId": str(seeded["sup_a"])},
            ),
        ):
            resp = client.get(path) if method == "get" else client.post(path, json=body)
            assert resp.status_code == 403, f"{method} {path}: {resp.text}"
            assert resp.json()["code"] == "DATA_SCOPE_DENIED"
            assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"
    engine.dispose()


def test_proc_rfq_send_approval_quotes_award_and_notification(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_rfq_fixtures(engine)

    approver = _make_user(
        engine, f"rfq-approver-{uuid4().hex[:8]}", roles=("owner_manager", "finance")
    )
    initiator = _make_user(
        engine,
        f"rfq-init-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=(*_RFQ_PERMISSIONS, *_PO_PERMISSIONS, "agent_suggestion:create"),
        warehouse_ids=(seeded["wh_id"],),
        granter_id=approver.user_id,
    )
    agent_initiator = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="rfq-agent",
        on_behalf_of=initiator.user_id,
        channel="mcp",
    )

    with Session(engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="rfq",
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver.user_id)}],
                enabled=True,
                updated_at=datetime.now(UTC),
            )
        )

    with TestClient(app) as client:
        # 1. Agent 创建询价单 (medium)
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        create_resp = client.post(
            "/api/v1/procurement/rfqs",
            headers={"Idempotency-Key": "rfq-flow-create-1", "X-Request-ID": "req-rfq-create-1"},
            json={
                "supplierIds": [str(seeded["sup_a"]), str(seeded["sup_b"])],
                "lines": [
                    {"internalSku": seeded["sku1"], "qty": 3},
                    {"internalSku": seeded["sku2"], "qty": 2},
                ],
                "dueAt": "2026-12-25",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        rfq_id = create_resp.json()["id"]
        create_undo_id = create_resp.json()["undoId"]
        assert create_resp.json()["status"] == "draft"
        assert create_resp.json()["delivery"] == "not_applicable"

        # 严格核对 RfqDetail 字段集
        detail_resp = client.get(f"/api/v1/procurement/rfqs/{rfq_id}")
        assert detail_resp.status_code == 200
        assert set(detail_resp.json().keys()) == {
            "id",
            "version",
            "status",
            "delivery",
            "dueAt",
            "supplierIds",
            "updatedAt",
        }

        # draft 阶段禁止 quotes / award (409)
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
                json={
                    "expectedVersion": 1,
                    "supplierId": str(seeded["sup_a"]),
                    "lines": [
                        {"internalSku": seeded["sku1"], "unitPrice": "10", "currency": "CNY"}
                    ],
                },
            ).status_code
            == 409
        )
        # 未报价或 draft 状态不可 award
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/award",
                json={"expectedVersion": 1, "supplierId": str(seeded["sup_a"])},
            ).status_code
            == 422
        )

        # 2. Rfq.send (high): 版本冲突 409; 正常发起进 pending
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/send",
                json={"expectedVersion": 99},
            ).status_code
            == 409
        )
        send_resp = client.post(
            f"/api/v1/procurement/rfqs/{rfq_id}/send",
            headers={"Idempotency-Key": "rfq-flow-send-1", "X-Request-ID": "req-rfq-send-1"},
            json={"expectedVersion": 1},
        )
        assert send_resp.status_code == 200, send_resp.text
        assert send_resp.json()["state"] == "pending"
        assert send_resp.json()["applied"] is False
        approval_id = send_resp.json()["approvalId"]

        # 审批生效前 DB 保持 draft/not_applicable, 零 Notification 新增
        with Session(engine) as fresh:
            rfq_row = fresh.get(Rfq, UUID(rfq_id))
            assert rfq_row is not None
            assert rfq_row.status == "draft"
            assert rfq_row.delivery == "not_applicable"
            assert rfq_row.version == 1
            assert fresh.scalar(select(func.count()).select_from(Notification)) == 0

        # 待审期间不可重复 send, 不可撤销创建草稿
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/send",
                json={"expectedVersion": 1},
            ).status_code
            == 409
        )
        app.dependency_overrides[get_principal] = lambda: initiator
        assert client.post(f"/api/v1/agent/suggestions/{create_undo_id}/undo").status_code == 409

        # 审批通过 -> status="sent", delivery="not_sent", version=2,
        # 写入站内 Notification(kind="rfq_recorded")
        app.dependency_overrides[get_principal] = lambda: approver
        approve_resp = client.post(
            f"/api/v1/approvals/{approval_id}/decide",
            json={"decision": "approve", "comment": "同意发送询价"},
        )
        assert approve_resp.status_code == 200, approve_resp.text

        with Session(engine) as fresh:
            rfq_row = fresh.get(Rfq, UUID(rfq_id))
            assert rfq_row is not None
            assert rfq_row.status == "sent"
            assert rfq_row.delivery == "not_sent"
            assert rfq_row.version == 2
            notifs = list(fresh.scalars(select(Notification).where(Notification.ref_id == rfq_id)))
            assert len(notifs) == 1
            notif = notifs[0]
            assert notif.recipient_user_id == initiator.user_id
            assert notif.kind == "rfq_recorded"
            assert notif.status == "unread"
            assert notif.ref_entity == "Rfq"
            assert notif.payload_json == {"reason": "EXTERNAL_CHANNEL_NOT_IN_P2"}

        # 已发出后不得再 send
        app.dependency_overrides[get_principal] = lambda: agent_initiator
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/send",
                json={"expectedVersion": 2},
            ).status_code
            == 409
        )

        # 3. 录入报价 (POST /quotes 返回 201)
        # 校验非名单供应商 / 非本单 SKU / 混用币种 / 浮点单价 -> 422
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
                json={
                    "expectedVersion": 2,
                    "supplierId": str(seeded["sup_other"]),
                    "lines": [
                        {"internalSku": seeded["sku1"], "unitPrice": "10", "currency": "CNY"}
                    ],
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
                json={
                    "expectedVersion": 2,
                    "supplierId": str(seeded["sup_a"]),
                    "lines": [{"internalSku": "OTHER-SKU", "unitPrice": "10", "currency": "CNY"}],
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
                json={
                    "expectedVersion": 2,
                    "supplierId": str(seeded["sup_a"]),
                    "lines": [
                        {"internalSku": seeded["sku1"], "unitPrice": "10", "currency": "CNY"},
                        {"internalSku": seeded["sku2"], "unitPrice": "20", "currency": "USD"},
                    ],
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
                json={
                    "expectedVersion": 2,
                    "supplierId": str(seeded["sup_a"]),
                    "lines": [
                        {"internalSku": seeded["sku1"], "unitPrice": 10.5, "currency": "CNY"}
                    ],
                },
            ).status_code
            == 422
        )

        # 供应商 A 录入 USD 全行报价 -> 201, version=3
        quote_a = client.post(
            f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
            headers={"Idempotency-Key": "rfq-quote-a", "X-Request-ID": "req-rfq-quote-a"},
            json={
                "expectedVersion": 2,
                "supplierId": str(seeded["sup_a"]),
                "lines": [
                    {"internalSku": seeded["sku1"], "unitPrice": "12.50", "currency": "USD"},
                    {"internalSku": seeded["sku2"], "unitPrice": "25.00", "currency": "USD"},
                ],
            },
        )
        assert quote_a.status_code == 201, quote_a.text
        assert quote_a.json()["status"] == "quoted"
        assert quote_a.json()["version"] == 3

        # 供应商 B 先录入单行 CNY 报价 -> 定标欠行拒 422 -> 补齐双行报价
        quote_b_partial = client.post(
            f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
            json={
                "expectedVersion": 3,
                "supplierId": str(seeded["sup_b"]),
                "lines": [
                    {"internalSku": seeded["sku1"], "unitPrice": "10.0001", "currency": "CNY"}
                ],
            },
        )
        assert quote_b_partial.status_code == 201
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/award",
                json={"expectedVersion": 4, "supplierId": str(seeded["sup_b"])},
            ).status_code
            == 422
        )

        quote_b_full = client.post(
            f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
            headers={"Idempotency-Key": "rfq-quote-b", "X-Request-ID": "req-rfq-quote-b"},
            json={
                "expectedVersion": 4,
                "supplierId": str(seeded["sup_b"]),
                "lines": [
                    {"internalSku": seeded["sku1"], "unitPrice": "10.00005", "currency": "CNY"},
                    {"internalSku": seeded["sku2"], "unitPrice": "15.25", "currency": "CNY"},
                ],
            },
        )
        assert quote_b_full.status_code == 201
        assert quote_b_full.json()["version"] == 5

        # 4. 对非 CNY 报价(供应商 A)定标拒绝 422 FX_RATE_REQUIRED
        fx_denied = client.post(
            f"/api/v1/procurement/rfqs/{rfq_id}/award",
            json={"expectedVersion": 5, "supplierId": str(seeded["sup_a"])},
        )
        assert fx_denied.status_code == 422
        assert fx_denied.json()["code"] == "VALIDATION_FAILED"
        assert fx_denied.json()["details"]["rule"] == "FX_RATE_REQUIRED"

        # 对 CNY 报价(供应商 B)定标成功 -> 生成 PurchaseOrder 草稿
        award_resp = client.post(
            f"/api/v1/procurement/rfqs/{rfq_id}/award",
            headers={"Idempotency-Key": "rfq-award-b", "X-Request-ID": "req-rfq-award-b"},
            json={"expectedVersion": 5, "supplierId": str(seeded["sup_b"])},
        )
        assert award_resp.status_code == 200, award_resp.text
        assert award_resp.json()["status"] == "awarded"
        assert award_resp.json()["version"] == 6
        po_id = award_resp.json()["awardedPoId"]

        with Session(engine) as fresh:
            po_row = fresh.get(PurchaseOrder, UUID(po_id))
            assert po_row is not None
            assert po_row.status == "draft"
            assert po_row.warehouse_id is None
            assert po_row.currency == "CNY"
            assert po_row.fx_rate is None
            assert po_row.from_rfq_id == UUID(rfq_id)
            assert po_row.origin == "agent"
            # 3 * 10.00005 = 30.00015 -> 30.0002 (300002 minor)
            # 2 * 15.25 = 30.5000 (305000 minor); 合计 60.5002
            assert po_row.total_amount == Decimal("60.5002")
            assert po_row.base_total_amount == Decimal("60.5002")
            po_lines = list(
                fresh.scalars(
                    select(PurchaseOrderLine)
                    .where(PurchaseOrderLine.po_id == po_row.id)
                    .order_by(PurchaseOrderLine.line_no.asc())
                )
            )
            assert len(po_lines) == 2
            assert po_lines[0].expected_at.astimezone(UTC) == datetime(
                2026, 12, 25, 23, 59, 59, tzinfo=UTC
            )
            po_ev = fresh.scalar(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "PurchaseOrder",
                    EntityVersion.entity_id == po_id,
                    EntityVersion.version == 1,
                )
            )
            assert po_ev is not None

        # 衍生 PO 可直接走 PurchaseOrder.submit (配置 auto_effective 无审批流时直接生效)
        app.dependency_overrides[get_principal] = lambda: initiator
        submit_po = client.post(
            f"/api/v1/procurement/orders/{po_id}/submit",
            json={"expectedVersion": 1},
        )
        assert submit_po.status_code == 200, submit_po.text
        assert submit_po.json()["status"] == "approved"

        # 已定标的 RFQ 不可再次 quotes 或 award (409 ILLEGAL_TRANSITION)
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/quotes",
                json={
                    "expectedVersion": 6,
                    "supplierId": str(seeded["sup_b"]),
                    "lines": [
                        {"internalSku": seeded["sku1"], "unitPrice": "9.00", "currency": "CNY"}
                    ],
                },
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq_id}/award",
                json={"expectedVersion": 6, "supplierId": str(seeded["sup_b"])},
            ).status_code
            == 409
        )

        # 5. 测试无审批人时真人 auto_effective Rfq.send 直接生效并写 Notification
        rfq_auto = client.post(
            "/api/v1/procurement/rfqs",
            json={
                "supplierIds": [str(seeded["sup_b"])],
                "lines": [{"internalSku": seeded["sku1"], "qty": 1}],
                "dueAt": "2026-12-30",
            },
        )
        assert rfq_auto.status_code == 201
        rfq_auto_id = rfq_auto.json()["id"]
        with Session(engine) as session, session.begin():
            rule = session.scalar(select(WorkflowRule).where(WorkflowRule.approval_type == "rfq"))
            assert rule is not None
            rule.enabled = False
        send_auto = client.post(
            f"/api/v1/procurement/rfqs/{rfq_auto_id}/send",
            json={"expectedVersion": 1},
        )
        assert send_auto.status_code == 200, send_auto.text
        assert send_auto.json()["status"] == "sent"
        assert send_auto.json()["delivery"] == "not_sent"
        assert send_auto.json()["reason"] == "EXTERNAL_CHANNEL_NOT_IN_P2"
        with Session(engine) as fresh:
            notif_auto = fresh.scalar(
                select(Notification).where(Notification.ref_id == rfq_auto_id)
            )
            assert notif_auto is not None
            assert notif_auto.kind == "rfq_recorded"
            assert notif_auto.recipient_user_id == initiator.user_id
    engine.dispose()


def test_proc_rfq_undo_create_quotes_and_award(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_rfq_fixtures(engine)

    initiator = _make_user(
        engine,
        f"rfq-undo-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=(*_RFQ_PERMISSIONS, *_PO_PERMISSIONS, "agent_suggestion:create"),
    )
    agent = Principal(
        user_id=initiator.user_id,
        roles=initiator.roles,
        actor_type=ActorType.AGENT,
        agent_id="rfq-undo-agent",
        on_behalf_of=initiator.user_id,
        channel="mcp",
    )

    with TestClient(app) as client:
        # 1. Rfq.create 24h 撤销成功 -> 删除主子表
        app.dependency_overrides[get_principal] = lambda: agent
        c1 = client.post(
            "/api/v1/procurement/rfqs",
            json={
                "supplierIds": [str(seeded["sup_b"])],
                "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
                "dueAt": "2026-12-20",
            },
        )
        assert c1.status_code == 201
        rfq1_id = c1.json()["id"]
        u1 = c1.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: initiator
        undo1 = client.post(f"/api/v1/agent/suggestions/{u1}/undo")
        assert undo1.status_code == 200, undo1.text
        assert undo1.json()["undone"] is True
        assert client.get(f"/api/v1/procurement/rfqs/{rfq1_id}").status_code == 404
        with Session(engine) as fresh:
            assert fresh.get(Rfq, UUID(rfq1_id)) is None
            assert (
                fresh.scalar(
                    select(func.count()).select_from(RfqLine).where(RfqLine.rfq_id == UUID(rfq1_id))
                )
                == 0
            )

        # 2. Rfq.quotes 24h 撤销 (首次录入回退删 quote 并回 sent;
        #    二次覆盖回退旧 quote 并保留 quoted)
        app.dependency_overrides[get_principal] = lambda: initiator
        c2 = client.post(
            "/api/v1/procurement/rfqs",
            json={
                "supplierIds": [str(seeded["sup_b"])],
                "lines": [{"internalSku": seeded["sku1"], "qty": 2}],
                "dueAt": "2026-12-20",
            },
        )
        rfq2_id = c2.json()["id"]
        assert (
            client.post(
                f"/api/v1/procurement/rfqs/{rfq2_id}/send",
                json={"expectedVersion": 1},
            ).status_code
            == 200
        )

        app.dependency_overrides[get_principal] = lambda: agent
        q1 = client.post(
            f"/api/v1/procurement/rfqs/{rfq2_id}/quotes",
            json={
                "expectedVersion": 2,
                "supplierId": str(seeded["sup_b"]),
                "lines": [{"internalSku": seeded["sku1"], "unitPrice": "11.00", "currency": "CNY"}],
            },
        )
        assert q1.status_code == 201
        u_q1 = q1.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: initiator
        undo_q1 = client.post(f"/api/v1/agent/suggestions/{u_q1}/undo")
        assert undo_q1.status_code == 200, undo_q1.text
        assert client.get(f"/api/v1/procurement/rfqs/{rfq2_id}").json()["status"] == "sent"
        assert client.get(f"/api/v1/procurement/rfqs/{rfq2_id}").json()["version"] == 4
        with Session(engine) as fresh:
            assert (
                fresh.scalar(
                    select(RfqQuote).where(
                        RfqQuote.rfq_id == UUID(rfq2_id),
                        RfqQuote.supplier_id == seeded["sup_b"],
                    )
                )
                is None
            )

        # 再次报价并二次覆盖, 然后撤销二次覆盖 -> 恢复旧单价 "12.00"
        app.dependency_overrides[get_principal] = lambda: agent
        q2 = client.post(
            f"/api/v1/procurement/rfqs/{rfq2_id}/quotes",
            json={
                "expectedVersion": 4,
                "supplierId": str(seeded["sup_b"]),
                "lines": [{"internalSku": seeded["sku1"], "unitPrice": "12.00", "currency": "CNY"}],
            },
        )
        assert q2.status_code == 201
        q3 = client.post(
            f"/api/v1/procurement/rfqs/{rfq2_id}/quotes",
            json={
                "expectedVersion": 5,
                "supplierId": str(seeded["sup_b"]),
                "lines": [{"internalSku": seeded["sku1"], "unitPrice": "18.00", "currency": "CNY"}],
            },
        )
        assert q3.status_code == 201
        u_q3 = q3.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: initiator
        assert client.post(f"/api/v1/agent/suggestions/{u_q3}/undo").status_code == 200
        with Session(engine) as fresh:
            restored_q = fresh.scalar(
                select(RfqQuote).where(
                    RfqQuote.rfq_id == UUID(rfq2_id),
                    RfqQuote.supplier_id == seeded["sup_b"],
                )
            )
            assert restored_q is not None
            assert restored_q.lines_json[0]["unitPrice"] == "12.00"

        # 3. Rfq.award 24h 撤销: 清理衍生 PO 草稿并恢复 quoted; 若衍生 PO 不再是 draft 拒 409
        app.dependency_overrides[get_principal] = lambda: agent
        aw1 = client.post(
            f"/api/v1/procurement/rfqs/{rfq2_id}/award",
            json={"expectedVersion": 7, "supplierId": str(seeded["sup_b"])},
        )
        assert aw1.status_code == 200
        po1_id = aw1.json()["awardedPoId"]
        u_aw1 = aw1.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: initiator
        undo_aw1 = client.post(f"/api/v1/agent/suggestions/{u_aw1}/undo")
        assert undo_aw1.status_code == 200, undo_aw1.text
        with Session(engine) as fresh:
            rfq_after = fresh.get(Rfq, UUID(rfq2_id))
            assert rfq_after is not None
            assert rfq_after.status == "quoted"
            assert rfq_after.awarded_supplier_id is None
            assert rfq_after.awarded_po_id is None
            assert rfq_after.version == 9
            assert fresh.get(PurchaseOrder, UUID(po1_id)) is None
            assert (
                fresh.scalar(
                    select(func.count())
                    .select_from(PurchaseOrderLine)
                    .where(PurchaseOrderLine.po_id == UUID(po1_id))
                )
                == 0
            )

        # 重新定标生成 PO2, 把 PO2 submit 变为 approved, 再尝试撤销 Rfq.award -> 409
        app.dependency_overrides[get_principal] = lambda: agent
        aw2 = client.post(
            f"/api/v1/procurement/rfqs/{rfq2_id}/award",
            json={"expectedVersion": 9, "supplierId": str(seeded["sup_b"])},
        )
        assert aw2.status_code == 200
        po2_id = aw2.json()["awardedPoId"]
        u_aw2 = aw2.json()["undoId"]

        app.dependency_overrides[get_principal] = lambda: initiator
        assert (
            client.post(
                f"/api/v1/procurement/orders/{po2_id}/submit",
                json={"expectedVersion": 1},
            ).status_code
            == 200
        )
        undo_aw2 = client.post(f"/api/v1/agent/suggestions/{u_aw2}/undo")
        assert undo_aw2.status_code == 409
        assert undo_aw2.json()["code"] == "ILLEGAL_TRANSITION"
    engine.dispose()


def test_proc_rfq_idempotency_isolation_revocation_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    seeded = _seed_rfq_fixtures(engine)

    user_a = _make_user(
        engine,
        f"rfq-idem-a-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RFQ_PERMISSIONS,
    )
    user_b = _make_user(
        engine,
        f"rfq-idem-b-{uuid4().hex[:8]}",
        roles=("warehouse_logistics",),
        permissions=_RFQ_PERMISSIONS,
    )
    agent_a = Principal(
        user_id=user_a.user_id,
        roles=user_a.roles,
        actor_type=ActorType.AGENT,
        agent_id="rfq-idem-agent",
        on_behalf_of=user_a.user_id,
        channel="mcp",
    )

    body_a = {
        "supplierIds": [str(seeded["sup_b"])],
        "lines": [{"internalSku": seeded["sku1"], "qty": 4}],
        "dueAt": "2026-12-28",
    }
    body_b = {
        "supplierIds": [str(seeded["sup_b"])],
        "lines": [{"internalSku": seeded["sku1"], "qty": 8}],
        "dueAt": "2026-12-28",
    }

    with TestClient(app) as client:
        # 1. 同人同键同体回放; 同键不同体 409; 他人同键独立执行
        app.dependency_overrides[get_principal] = lambda: agent_a
        first = client.post(
            "/api/v1/procurement/rfqs",
            headers={"Idempotency-Key": "shared-rfq-key", "X-Request-ID": "req-rfq-idem-1"},
            json=body_a,
        )
        assert first.status_code == 201, first.text
        replay = client.post(
            "/api/v1/procurement/rfqs",
            headers={"Idempotency-Key": "shared-rfq-key", "X-Request-ID": "req-rfq-idem-2"},
            json=body_a,
        )
        assert replay.status_code == 201
        assert replay.json()["id"] == first.json()["id"]

        conflict = client.post(
            "/api/v1/procurement/rfqs",
            headers={"Idempotency-Key": "shared-rfq-key"},
            json=body_b,
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

        app.dependency_overrides[get_principal] = lambda: user_b
        other = client.post(
            "/api/v1/procurement/rfqs",
            headers={"Idempotency-Key": "shared-rfq-key", "X-Request-ID": "req-rfq-other"},
            json=body_a,
        )
        assert other.status_code == 201
        assert other.json()["id"] != first.json()["id"]

        # 2. 列表分页/搜索/排序
        list_resp = client.get(
            "/api/v1/procurement/rfqs",
            params={"page": 1, "pageSize": 10, "q": seeded["sku1"], "sort": "-createdAt"},
        )
        assert list_resp.status_code == 200
        assert list_resp.json()["total"] == 2
        assert (
            client.get("/api/v1/procurement/rfqs", params={"sort": "badField"}).status_code == 422
        )

        # 3. 权限收回后回放返回 404
        with Session(engine) as session, session.begin():
            session.add(
                IamPermissionOverride(
                    user_id=user_a.user_id,
                    permission="request_for_quotation:create",
                    effect="deny",
                    reason="revoke rfq create",
                    data_scopes=[],
                    created_at=datetime.now(UTC),
                )
            )
        app.dependency_overrides[get_principal] = lambda: agent_a
        revoked_replay = client.post(
            "/api/v1/procurement/rfqs",
            headers={"Idempotency-Key": "shared-rfq-key"},
            json=body_a,
        )
        assert revoked_replay.status_code == 404

    # 4. 全新 Session 核验 AuditLog / EntityVersion / EntityEvent
    with Session(engine) as fresh:
        audits = list(
            fresh.scalars(
                select(AuditLog).where(
                    AuditLog.entity_type == "Rfq",
                    AuditLog.request_id == "req-rfq-idem-1",
                )
            )
        )
        assert len(audits) == 1
        assert audits[0].actor_type == "agent"
        assert audits[0].on_behalf_of == str(user_a.user_id)
        assert audits[0].action == "Rfq.create"

        summary_events = list(
            fresh.scalars(
                select(EntityEvent).where(
                    EntityEvent.entity_type == "Rfq",
                    EntityEvent.event_type == "notification.daily_summary",
                )
            )
        )
        assert len(summary_events) == 2

        versions = list(
            fresh.scalars(
                select(EntityVersion).where(
                    EntityVersion.entity_type == "Rfq",
                    EntityVersion.entity_id == first.json()["id"],
                )
            )
        )
        assert len(versions) == 1
        assert versions[0].version == 1
    engine.dispose()
