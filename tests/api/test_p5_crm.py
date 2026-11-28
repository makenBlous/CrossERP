"""Stage 10 窗口 2 (`S10-2` / `P5-02a`) CRM 客户、线索、商机、联系人、跟进与售后工单 24 接口测试."""

# ruff: noqa: RUF001

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import yaml  # type: ignore[import-untyped]
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.agent.guard import set_ai_mode
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.crm import (
    get_crm_account_by_id_route,
    get_crm_accounts_route,
    get_crm_activities_route,
    get_crm_contact_by_id_route,
    get_crm_contacts_route,
    get_crm_dashboard_route,
    get_crm_lead_by_id_route,
    get_crm_leads_route,
    get_crm_opportunities_route,
    get_crm_opportunity_by_id_route,
    get_crm_reviews_route,
    get_crm_ticket_by_id_route,
    get_crm_tickets_route,
    patch_crm_lead_stage_route,
    patch_crm_ticket_status_route,
    post_crm_account_deactivate_route,
    post_crm_accounts_route,
    post_crm_activities_route,
    post_crm_lead_convert_route,
    post_crm_leads_route,
    post_crm_opportunity_lose_route,
    post_crm_opportunity_win_route,
    post_crm_ticket_replies_route,
    post_crm_tickets_route,
)
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    CrmCustomerReview,
    IamFieldPolicy,
    IamPermissionOverride,
    SalesOrder,
    SalesOrderLine,
    Sku,
    Store,
    UserRole,
    UserStoreGrant,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal

_TEST_PASSWORD = "P5-crm-test-password-123"


def _app(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _engine(client: TestClient) -> Any:
    return _app(client).state.database_engine


def _setup_user(engine: Any, *, roles: tuple[str, ...]) -> UUID:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"p5crm-{uuid4().hex[:10]}",
            password=_TEST_PASSWORD,
        )
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        return user.id


def _use_principal(
    client: TestClient,
    user_id: UUID,
    *,
    roles: frozenset[str],
    agent: bool = False,
) -> Principal:
    principal = Principal(
        user_id=user_id,
        roles=roles,
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id="crm-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="crm-run" if agent else None,
    )
    _app(client).dependency_overrides[get_principal] = lambda: principal
    return principal


def _seed_store(engine: Any, name: str) -> UUID:
    store_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Store(
                id=store_id,
                name=name,
                platform="amazon",
                marketplace="amazon.com",
                currency="USD",
                version=1,
            )
        )
    return store_id


def _seed_sku(engine: Any, *, store_id: UUID | None, internal_sku: str, title: str) -> UUID:
    now = datetime.now(UTC)
    sku_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Sku(
                id=sku_id,
                store_id=store_id,
                platform_sku=f"PLT-{internal_sku}",
                internal_sku=internal_sku,
                title=title,
                aliases_json=[],
                active=True,
                created_at=now,
                updated_at=now,
            )
        )
    return sku_id


def _grant_store(engine: Any, user_id: UUID, store_id: UUID, *, granted_by: UUID) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            UserStoreGrant(
                user_id=user_id,
                store_id=store_id,
                granted_by=granted_by,
                granted_at=datetime.now(UTC),
            )
        )


def test_crm_openapi_metadata_and_auth_matrix(json_client: TestClient) -> None:
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated_paths = _app(json_client).openapi()["paths"]

    expected: list[tuple[Callable[..., Any], str, str, str, str, str, str, str]] = [
        (
            get_crm_dashboard_route,
            "/api/v1/crm/dashboard",
            "get",
            "CrmDashboard",
            "CrmDashboard.list",
            "customer:read",
            "none",
            "none",
        ),
        (
            get_crm_accounts_route,
            "/api/v1/crm/accounts",
            "get",
            "Customer",
            "Customer.list",
            "customer:read",
            "none",
            "none",
        ),
        (
            post_crm_accounts_route,
            "/api/v1/crm/accounts",
            "post",
            "Customer",
            "Customer.create",
            "customer:create",
            "medium",
            "dispatcher",
        ),
        (
            get_crm_account_by_id_route,
            "/api/v1/crm/accounts/{id}",
            "get",
            "Customer",
            "Customer.get",
            "customer:read",
            "none",
            "none",
        ),
        (
            post_crm_account_deactivate_route,
            "/api/v1/crm/accounts/{id}/deactivate",
            "post",
            "Customer",
            "Customer.deactivate",
            "customer:write",
            "medium",
            "dispatcher",
        ),
        (
            get_crm_leads_route,
            "/api/v1/crm/leads",
            "get",
            "Lead",
            "Lead.list",
            "lead:read",
            "none",
            "none",
        ),
        (
            post_crm_leads_route,
            "/api/v1/crm/leads",
            "post",
            "Lead",
            "Lead.create",
            "lead:create",
            "medium",
            "dispatcher",
        ),
        (
            get_crm_lead_by_id_route,
            "/api/v1/crm/leads/{id}",
            "get",
            "Lead",
            "Lead.get",
            "lead:read",
            "none",
            "none",
        ),
        (
            patch_crm_lead_stage_route,
            "/api/v1/crm/leads/{id}/stage",
            "patch",
            "Lead",
            "Lead.set_stage",
            "lead:write",
            "low",
            "dispatcher",
        ),
        (
            post_crm_lead_convert_route,
            "/api/v1/crm/leads/{id}/convert",
            "post",
            "Lead",
            "Lead.convert",
            "lead:create",
            "medium",
            "dispatcher",
        ),
        (
            get_crm_opportunities_route,
            "/api/v1/crm/opportunities",
            "get",
            "Opportunity",
            "Opportunity.list",
            "lead:read",
            "none",
            "none",
        ),
        (
            get_crm_opportunity_by_id_route,
            "/api/v1/crm/opportunities/{id}",
            "get",
            "Opportunity",
            "Opportunity.get",
            "lead:read",
            "none",
            "none",
        ),
        (
            post_crm_opportunity_win_route,
            "/api/v1/crm/opportunities/{id}/win",
            "post",
            "Opportunity",
            "Opportunity.win",
            "customer:write",
            "medium",
            "dispatcher",
        ),
        (
            post_crm_opportunity_lose_route,
            "/api/v1/crm/opportunities/{id}/lose",
            "post",
            "Opportunity",
            "Opportunity.lose",
            "customer:write",
            "medium",
            "dispatcher",
        ),
        (
            get_crm_contacts_route,
            "/api/v1/crm/contacts",
            "get",
            "Contact",
            "Contact.list",
            "contact:read",
            "none",
            "none",
        ),
        (
            get_crm_contact_by_id_route,
            "/api/v1/crm/contacts/{id}",
            "get",
            "Contact",
            "Contact.get",
            "contact:read",
            "none",
            "none",
        ),
        (
            get_crm_activities_route,
            "/api/v1/crm/activities",
            "get",
            "Activity",
            "Activity.list",
            "contact:read",
            "none",
            "none",
        ),
        (
            post_crm_activities_route,
            "/api/v1/crm/activities",
            "post",
            "Activity",
            "Activity.create",
            "customer:write",
            "low",
            "dispatcher",
        ),
        (
            get_crm_tickets_route,
            "/api/v1/crm/tickets",
            "get",
            "Ticket",
            "Ticket.list",
            "ticket:read",
            "none",
            "none",
        ),
        (
            post_crm_tickets_route,
            "/api/v1/crm/tickets",
            "post",
            "Ticket",
            "Ticket.create",
            "ticket:create",
            "low",
            "dispatcher",
        ),
        (
            get_crm_ticket_by_id_route,
            "/api/v1/crm/tickets/{id}",
            "get",
            "Ticket",
            "Ticket.get",
            "ticket:read",
            "none",
            "none",
        ),
        (
            patch_crm_ticket_status_route,
            "/api/v1/crm/tickets/{id}/status",
            "patch",
            "Ticket",
            "Ticket.set_status",
            "ticket:write",
            "low",
            "dispatcher",
        ),
        (
            post_crm_ticket_replies_route,
            "/api/v1/crm/tickets/{id}/replies",
            "post",
            "Ticket",
            "Ticket.replies",
            "ticket:write",
            "high",
            "dispatcher",
        ),
        (
            get_crm_reviews_route,
            "/api/v1/crm/reviews",
            "get",
            "CustomerReview",
            "CustomerReview.list",
            "ticket:read",
            "none",
            "none",
        ),
    ]
    assert len(expected) == 24

    for fn, path, method, entity, action, permission, risk_tier, idem in expected:
        meta = ENDPOINT_METADATA[fn]
        assert meta.entity == entity
        assert meta.action == action
        assert meta.permission == permission
        assert meta.risk_tier == risk_tier
        assert meta.idempotency == idem
        draft_x = draft_paths[path][method]["x-crosserp"]
        actual_x = generated_paths[path][method]["x-crosserp"]
        assert actual_x["entity"] == draft_x["entity"] == entity
        assert actual_x["action"] == draft_x["action"] == action
        assert actual_x["permission"] == draft_x["permission"] == permission
        assert actual_x["riskTier"] == draft_x["riskTier"] == risk_tier

    # 未登录访问返回 401
    assert json_client.get("/api/v1/crm/dashboard").status_code == 401
    assert json_client.post("/api/v1/crm/accounts", json={"name": "Anon"}).status_code == 401

    # 无权限角色访问返回 404 (ErrorCode.FORBIDDEN)
    engine = _engine(json_client)
    viewer_id = _setup_user(engine, roles=("external_viewer",))
    _use_principal(json_client, viewer_id, roles=frozenset({"external_viewer"}))
    assert json_client.get("/api/v1/crm/accounts").status_code == 404
    assert json_client.post("/api/v1/crm/accounts", json={"name": "NoPerm"}).status_code == 404
    assert json_client.get("/api/v1/crm/tickets").status_code == 404


def test_crm_customer_lifecycle_undo_optimistic_lock_and_idempotency(
    json_client: TestClient,
) -> None:
    engine = _engine(json_client)
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))

    # 1. 新建客户 + 幂等回放
    create_body = {
        "name": "Acme Retail Corp",
        "kind": "enterprise",
        "country": "US",
        "currency": "USD",
        "email": "sales@acme.test",
        "phone": "+1-555-0100",
        "tags": ["VIP", "VIP", "B2B"],
    }
    resp1 = json_client.post(
        "/api/v1/crm/accounts",
        headers={"Idempotency-Key": "crm-cust-c1"},
        json=create_body,
    )
    assert resp1.status_code == 201, resp1.text
    c1 = resp1.json()
    assert c1["status"] == "active"
    assert c1["version"] == 1
    assert c1["tags"] == ["VIP", "B2B"]
    assert "undoId" in c1

    replay = json_client.post(
        "/api/v1/crm/accounts",
        headers={"Idempotency-Key": "crm-cust-c1"},
        json=create_body,
    )
    assert replay.status_code == 201
    assert replay.json()["id"] == c1["id"]

    # 2. 撤销新建 (Customer.cancel_draft -> inactive, 非物理删除)
    undo_create = json_client.post(f"/api/v1/agent/suggestions/{c1['undoId']}/undo")
    assert undo_create.status_code == 200, undo_create.text
    detail_after_cancel = json_client.get(f"/api/v1/crm/accounts/{c1['id']}").json()
    assert detail_after_cancel["status"] == "inactive"
    assert detail_after_cancel["version"] == 2

    # 3. 新建第二个客户 -> 乐观锁冲突(409) -> 正常停用 -> 撤销停用恢复 active
    c2 = json_client.post("/api/v1/crm/accounts", json={"name": "Beta Wholesale"}).json()
    stale = json_client.post(
        f"/api/v1/crm/accounts/{c2['id']}/deactivate",
        json={"reason": "暂停合作", "expectedVersion": 99},
    )
    assert stale.status_code == 409

    deact = json_client.post(
        f"/api/v1/crm/accounts/{c2['id']}/deactivate",
        headers={"Idempotency-Key": "crm-cust-deact-1"},
        json={"reason": "暂停合作", "expectedVersion": 1},
    )
    assert deact.status_code == 200, deact.text
    deact_json = deact.json()
    assert deact_json["status"] == "inactive"
    assert deact_json["version"] == 2

    # 重复停用返回 409
    again = json_client.post(
        f"/api/v1/crm/accounts/{c2['id']}/deactivate",
        json={"reason": "再次停用"},
    )
    assert again.status_code == 409

    # 24h 撤销停用 (Customer.revert_deactivate)
    undo_deact = json_client.post(f"/api/v1/agent/suggestions/{deact_json['undoId']}/undo")
    assert undo_deact.status_code == 200, undo_deact.text
    restored = json_client.get(f"/api/v1/crm/accounts/{c2['id']}").json()
    assert restored["status"] == "active"
    assert restored["version"] == 3

    # CSRF 校验: 携带 session cookie 且无 Bearer 时必须带匹配 X-CSRF-Token
    json_client.cookies.set("crosserp_session", "sess-1")
    json_client.cookies.set("crosserp_csrf", "csrf-expected")
    try:
        bad_csrf = json_client.post("/api/v1/crm/accounts", json={"name": "NoCsrf"})
        assert bad_csrf.status_code == 403
        ok_csrf = json_client.post(
            "/api/v1/crm/accounts",
            headers={"X-CSRF-Token": "csrf-expected"},
            json={"name": "WithCsrf"},
        )
        assert ok_csrf.status_code == 201
    finally:
        json_client.cookies.clear()


def test_crm_lead_convert_contact_masking_and_undo(json_client: TestClient) -> None:
    engine = _engine(json_client)
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    cs_id = _setup_user(engine, roles=("customer_service",))
    store_a = _seed_store(engine, "Store-Alpha")

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))

    # 1. 创建线索 + 撤销初始线索
    lead_tmp = json_client.post(
        "/api/v1/crm/leads",
        json={"name": "Temp Lead", "company": "Temp Co", "source": "ads"},
    )
    assert lead_tmp.status_code == 201
    assert (
        json_client.post(f"/api/v1/agent/suggestions/{lead_tmp.json()['undoId']}/undo").status_code
        == 200
    )
    assert json_client.get(f"/api/v1/crm/leads/{lead_tmp.json()['id']}").status_code == 404

    # 2. 创建线索 -> 改阶段为 qualified -> 转化为 Customer + Contact + Opportunity
    lead_res = json_client.post(
        "/api/v1/crm/leads",
        json={
            "name": "Alice Contact",
            "company": "Wonderland Trading",
            "email": "alice@wonderland.test",
            "phone": "+1-555-0199",
            "source": "exhibition",
        },
    )
    assert lead_res.status_code == 201
    lead_id = lead_res.json()["id"]

    stage_res = json_client.patch(
        f"/api/v1/crm/leads/{lead_id}/stage",
        json={"stage": "qualified", "expectedVersion": 1},
    )
    assert stage_res.status_code == 200, stage_res.text
    assert stage_res.json()["stage"] == "qualified"
    assert stage_res.json()["version"] == 2

    conv_res = json_client.post(
        f"/api/v1/crm/leads/{lead_id}/convert",
        json={
            "storeId": str(store_a),
            "expectedAmount": {"amountMinor": 25000000, "currency": "USD"},
            "internalSku": "SKU-CRM-001",
            "qty": 5,
            "expectedVersion": 2,
        },
    )
    assert conv_res.status_code == 200, conv_res.text
    conv = conv_res.json()
    assert conv["stage"] == "converted"
    assert conv["customerId"] is not None
    assert conv["contactId"] is not None
    assert conv["opportunityId"] is not None
    assert conv["opportunity"]["expectedAmount"] == {"amountMinor": 25000000, "currency": "USD"}

    # 已转化线索不能再改阶段或重复转化
    assert (
        json_client.patch(
            f"/api/v1/crm/leads/{lead_id}/stage",
            json={"stage": "lost"},
        ).status_code
        == 409
    )
    assert json_client.post(f"/api/v1/crm/leads/{lead_id}/convert", json={}).status_code == 409

    # 3. 联系人字段脱敏: admin 有 buyer.contact:read 可见 phone/email; customer_service 不可见
    contacts_admin = json_client.get("/api/v1/crm/contacts").json()["items"]
    assert len(contacts_admin) == 1
    assert contacts_admin[0]["phone"] == "+1-555-0199"
    assert contacts_admin[0]["email"] == "alice@wonderland.test"
    contact_detail_admin = json_client.get(f"/api/v1/crm/contacts/{conv['contactId']}").json()
    assert contact_detail_admin["phone"] == "+1-555-0199"
    assert contact_detail_admin["email"] == "alice@wonderland.test"

    _use_principal(json_client, cs_id, roles=frozenset({"customer_service"}))
    contacts_cs = json_client.get("/api/v1/crm/contacts").json()["items"]
    assert len(contacts_cs) == 1
    assert "phone" not in contacts_cs[0]
    assert "email" not in contacts_cs[0]
    contact_detail_cs = json_client.get(f"/api/v1/crm/contacts/{conv['contactId']}").json()
    assert "phone" not in contact_detail_cs
    assert "email" not in contact_detail_cs

    # 即使 admin 若被 IamPermissionOverride 或 IamFieldPolicy 限制也会脱敏
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    with Session(engine) as session, session.begin():
        session.add(
            IamFieldPolicy(
                id=uuid4(),
                field_key="phone",
                permission="admin:manage",
                updated_by=admin_id,
                updated_at=datetime.now(UTC),
            )
        )
    masked_by_policy = json_client.get(f"/api/v1/crm/contacts/{conv['contactId']}").json()
    assert "phone" not in masked_by_policy
    assert masked_by_policy["email"] == "alice@wonderland.test"

    # 4. 撤销线索转化 (Lead.revert_convert): 回退商机、停用新建客户、恢复线索到 qualified
    undo_conv = json_client.post(f"/api/v1/agent/suggestions/{conv['undoId']}/undo")
    assert undo_conv.status_code == 200, undo_conv.text
    reverted_lead = json_client.get(f"/api/v1/crm/leads/{lead_id}").json()
    assert reverted_lead["stage"] == "qualified"
    assert reverted_lead["customerId"] is None
    assert reverted_lead["contactId"] is None
    assert reverted_lead["opportunityId"] is None
    reverted_cust = json_client.get(f"/api/v1/crm/accounts/{conv['customerId']}").json()
    assert reverted_cust["status"] == "inactive"
    assert json_client.get(f"/api/v1/crm/opportunities/{conv['opportunityId']}").status_code == 404


def test_crm_opportunity_win_lose_sales_order_scope_and_undo(json_client: TestClient) -> None:
    engine = _engine(json_client)
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    # 单独测纯 store_operator 与全权 admin 隔离: 重建一个只含 store_operator + 写权限的角色用户
    restricted_id = _setup_user(engine, roles=("store_operator",))
    with Session(engine) as session, session.begin():
        for perm in ("customer:write", "lead:create", "lead:write"):
            session.add(
                IamPermissionOverride(
                    user_id=restricted_id,
                    permission=perm,
                    effect="allow",
                    reason="测试店铺隔离写权限",
                    created_by=admin_id,
                    created_at=datetime.now(UTC),
                )
            )

    store_a = _seed_store(engine, "Store-A")
    store_b = _seed_store(engine, "Store-B")
    _grant_store(engine, restricted_id, store_a, granted_by=admin_id)
    _seed_sku(engine, store_id=store_a, internal_sku="SKU-WIN-A", title="热销商品 A")
    _seed_sku(engine, store_id=store_b, internal_sku="SKU-WIN-B", title="热销商品 B")

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    lead_a = json_client.post("/api/v1/crm/leads", json={"name": "Lead A"}).json()
    conv_a = json_client.post(
        f"/api/v1/crm/leads/{lead_a['id']}/convert",
        json={
            "storeId": str(store_a),
            "expectedAmount": {"amountMinor": 1200000, "currency": "USD"},
            "internalSku": "SKU-WIN-A",
            "qty": 3,
        },
    ).json()
    opp_a_id = conv_a["opportunityId"]

    lead_b = json_client.post("/api/v1/crm/leads", json={"name": "Lead B"}).json()
    conv_b = json_client.post(
        f"/api/v1/crm/leads/{lead_b['id']}/convert",
        json={
            "storeId": str(store_b),
            "expectedAmount": {"amountMinor": 900000, "currency": "USD"},
            "internalSku": "SKU-WIN-B",
            "qty": 2,
        },
    ).json()
    opp_b_id = conv_b["opportunityId"]

    # 1. store_scope 隔离校验: restricted_id 仅被授权 store_a, 越界访问 store_b 返回 403
    _use_principal(json_client, restricted_id, roles=frozenset({"store_operator"}))
    opps_list = json_client.get("/api/v1/crm/opportunities").json()["items"]
    assert [item["id"] for item in opps_list] == [opp_a_id]
    assert json_client.get(f"/api/v1/crm/opportunities/{opp_b_id}").status_code == 403
    assert (
        json_client.post(
            f"/api/v1/crm/opportunities/{opp_b_id}/win",
            json={},
        ).status_code
        == 403
    )
    assert (
        json_client.post(
            f"/api/v1/crm/opportunities/{opp_b_id}/lose",
            json={"lossReason": "越界测试"},
        ).status_code
        == 403
    )

    # 2. 赢单前校验无效 SKU / 0 金额返回 422
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    bad_sku = json_client.post(
        f"/api/v1/crm/opportunities/{opp_a_id}/win",
        json={"internalSku": "NOT-EXISTS-SKU"},
    )
    assert bad_sku.status_code == 422
    zero_amt = json_client.post(
        f"/api/v1/crm/opportunities/{opp_a_id}/win",
        json={"amount": {"amountMinor": 0, "currency": "USD"}},
    )
    assert zero_amt.status_code == 422

    # 3. 商机赢单 -> 生成 SalesOrder 草稿与 SalesOrderLine, 写回 salesOrderId
    win_res = json_client.post(
        f"/api/v1/crm/opportunities/{opp_a_id}/win",
        json={"expectedVersion": 1},
    )
    assert win_res.status_code == 200, win_res.text
    win_data = win_res.json()
    assert win_data["stage"] == "won"
    order_id = win_data["salesOrderId"]
    assert order_id is not None
    assert win_data["salesOrder"]["status"] == "draft"

    with Session(engine) as session:
        order = session.get(SalesOrder, UUID(order_id))
        assert order is not None
        assert order.status == "draft"
        assert order.store_id == store_a
        assert order.opportunity_id == UUID(opp_a_id)
        assert order.customer_id == UUID(conv_a["customerId"])
        lines = list(
            session.scalars(select(SalesOrderLine).where(SalesOrderLine.order_id == order.id))
        )
        assert len(lines) == 1
        assert lines[0].internal_sku == "SKU-WIN-A"
        assert lines[0].qty == 3
        assert lines[0].unit_price_amount == Decimal("40.0000")

    # 已赢单后不可撤销线索转化
    assert json_client.post(f"/api/v1/agent/suggestions/{conv_a['undoId']}/undo").status_code == 409

    # 4. 撤销赢单 (Opportunity.revert_win) -> 同步作废仍为草稿的 SalesOrder 并恢复商机为 open
    undo_win = json_client.post(f"/api/v1/agent/suggestions/{win_data['undoId']}/undo")
    assert undo_win.status_code == 200, undo_win.text
    reverted_opp = json_client.get(f"/api/v1/crm/opportunities/{opp_a_id}").json()
    assert reverted_opp["stage"] == "open"
    assert reverted_opp["salesOrderId"] is None
    with Session(engine) as session:
        cancelled_order = session.get(SalesOrder, UUID(order_id))
        assert cancelled_order is not None
        assert cancelled_order.status == "cancelled"

    # 5. 商机输单 (Opportunity.lose) 与撤销 (Opportunity.revert_lose)
    blank_lose = json_client.post(
        f"/api/v1/crm/opportunities/{opp_a_id}/lose",
        json={"lossReason": "   "},
    )
    assert blank_lose.status_code == 422

    lose_res = json_client.post(
        f"/api/v1/crm/opportunities/{opp_a_id}/lose",
        json={"lossReason": "客户预算不足"},
    )
    assert lose_res.status_code == 200, lose_res.text
    lose_data = lose_res.json()
    assert lose_data["stage"] == "lost"
    assert lose_data["lossReason"] == "客户预算不足"

    undo_lose = json_client.post(f"/api/v1/agent/suggestions/{lose_data['undoId']}/undo")
    assert undo_lose.status_code == 200, undo_lose.text
    after_undo_lose = json_client.get(f"/api/v1/crm/opportunities/{opp_a_id}").json()
    assert after_undo_lose["stage"] == "open"
    assert after_undo_lose["lossReason"] is None


def test_crm_activities_tickets_replies_l2_approval_reviews_and_dashboard(
    json_client: TestClient,
) -> None:
    engine = _engine(json_client)
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    approver_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    restricted_id = _setup_user(engine, roles=("customer_service",))
    dept_only_id = _setup_user(engine, roles=("operations_manager",))
    with Session(engine) as session, session.begin():
        session.add(
            IamPermissionOverride(
                user_id=dept_only_id,
                permission="customer:read",
                effect="allow",
                reason="测试看板无店铺范围触发403",
                created_by=admin_id,
                created_at=datetime.now(UTC),
            )
        )

    store_a = _seed_store(engine, "Store-Ticket-A")
    store_b = _seed_store(engine, "Store-Ticket-B")
    _grant_store(engine, restricted_id, store_a, granted_by=admin_id)
    _seed_sku(engine, store_id=store_a, internal_sku="SKU-TKT-A", title="工单商品 A")

    now = datetime.now(UTC)
    order_b_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            SalesOrder(
                id=order_b_id,
                store_id=store_b,
                order_no="ORD-B-001",
                ordered_at=now,
                status="pending",
                fulfillment="Merchant",
                refund_amount_minor=Decimal("0.0000"),
                currency="USD",
                provenance_json={},
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            CrmCustomerReview(
                id=uuid4(),
                store_id=store_a,
                internal_sku="SKU-TKT-A",
                source="amazon",
                author="Buyer A",
                rating=5,
                title="Great",
                content="Fast shipping",
                status="published",
                reviewed_at=now,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        session.add(
            CrmCustomerReview(
                id=uuid4(),
                store_id=store_b,
                internal_sku="SKU-TKT-B",
                source="amazon",
                author="Buyer B",
                rating=2,
                title="Damaged",
                content="Box broken",
                status="published",
                reviewed_at=now,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    cust = json_client.post("/api/v1/crm/accounts", json={"name": "Support Customer"}).json()

    # 1. 跟进记录 (Activity.create / Activity.list)
    act = json_client.post(
        "/api/v1/crm/activities",
        json={"customerId": cust["id"], "kind": "call", "subject": "回访客户满意度"},
    )
    assert act.status_code == 201, act.text
    acts = json_client.get("/api/v1/crm/activities", params={"q": "回访"}).json()
    assert acts["total"] == 1
    assert acts["items"][0]["subject"] == "回访客户满意度"

    # 2. 工单创建与状态流转 (Ticket.create / Ticket.list / Ticket.get / Ticket.set_status)
    tkt_res = json_client.post(
        "/api/v1/crm/tickets",
        json={
            "customerId": cust["id"],
            "subject": "包裹破损退换咨询",
            "category": "damaged",
            "priority": "high",
        },
    )
    assert tkt_res.status_code == 201, tkt_res.text
    tkt = tkt_res.json()
    assert tkt["status"] == "open"
    assert tkt["replies"] == []

    # 3. 对外回复 L2 高风险: 无审批规则时 Agent 进入 awaiting_initiator, 确认后生效
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    agent_reply = json_client.post(
        f"/api/v1/crm/tickets/{tkt['id']}/replies",
        json={"content": "您好，我们将为您补发新品。", "expectedVersion": 1},
    )
    assert agent_reply.status_code == 201, agent_reply.text
    agent_reply_json = agent_reply.json()
    assert agent_reply_json["applied"] is False
    assert agent_reply_json["state"] == "awaiting_initiator"

    # 未确认前 replies_json 必须为空
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    before_confirm = json_client.get(f"/api/v1/crm/tickets/{tkt['id']}").json()
    assert before_confirm["replies"] == []
    assert before_confirm["status"] == "open"

    confirm = json_client.post(
        f"/api/v1/approvals/{agent_reply_json['approvalId']}/initiator-confirm",
        json={"content": "确认对外回复"},
    )
    assert confirm.status_code == 200, confirm.text
    after_confirm = json_client.get(f"/api/v1/crm/tickets/{tkt['id']}").json()
    assert len(after_confirm["replies"]) == 1
    assert after_confirm["replies"][0]["content"] == "您好，我们将为您补发新品。"
    assert after_confirm["status"] == "in_progress"
    assert after_confirm["version"] == 2

    # 4. 配置 WorkflowRule(approval_type="ticket") 后, 人工/Agent 提交均进 pending
    with Session(engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="ticket",
                version=1,
                steps_json=[{"kind": "role", "role": Role.ADMIN.value}],
                enabled=True,
                updated_by=admin_id,
                updated_at=now,
            )
        )

    human_pending = json_client.post(
        f"/api/v1/crm/tickets/{tkt['id']}/replies",
        json={"content": "补发单号已生成。", "nextStatus": "resolved", "expectedVersion": 2},
    )
    assert human_pending.status_code == 201, human_pending.text
    pending_json = human_pending.json()
    assert pending_json["applied"] is False
    assert pending_json["state"] == "pending"
    assert len(json_client.get(f"/api/v1/crm/tickets/{tkt['id']}").json()["replies"]) == 1

    # 审批人(approver_id != admin_id)批准后写入第 2 条回复并置 resolved
    _use_principal(json_client, approver_id, roles=frozenset({Role.ADMIN.value}))
    decide = json_client.post(
        f"/api/v1/approvals/{pending_json['approvalId']}/decide",
        json={"decision": "approve", "comment": "同意发送"},
    )
    assert decide.status_code == 200, decide.text
    after_decide = json_client.get(f"/api/v1/crm/tickets/{tkt['id']}").json()
    assert len(after_decide["replies"]) == 2
    assert after_decide["replies"][1]["content"] == "补发单号已生成。"
    assert after_decide["status"] == "resolved"
    assert after_decide["version"] == 3

    # 5. 工单状态更新与关单后不可再改/回复
    close_res = json_client.patch(
        f"/api/v1/crm/tickets/{tkt['id']}/status",
        json={"status": "closed", "expectedVersion": 3},
    )
    assert close_res.status_code == 200, close_res.text
    assert close_res.json()["status"] == "closed"
    assert close_res.json()["version"] == 4
    assert (
        json_client.patch(
            f"/api/v1/crm/tickets/{tkt['id']}/status",
            json={"status": "open"},
        ).status_code
        == 409
    )
    assert (
        json_client.post(
            f"/api/v1/crm/tickets/{tkt['id']}/replies",
            json={"content": "已关单再回复"},
        ).status_code
        == 409
    )

    # 6. 评价列表与看板 store_scope 隔离校验
    _use_principal(json_client, restricted_id, roles=frozenset({"customer_service"}))
    reviews = json_client.get("/api/v1/crm/reviews").json()
    assert reviews["total"] == 1
    assert reviews["items"][0]["storeId"] == str(store_a)
    assert (
        json_client.get("/api/v1/crm/reviews", params={"storeId": str(store_b)}).status_code == 403
    )
    assert (
        json_client.get("/api/v1/crm/dashboard", params={"storeId": str(store_b)}).status_code
        == 403
    )
    dash = json_client.get("/api/v1/crm/dashboard").json()
    assert dash["reviews"] == 1
    assert isinstance(dash["pipeline"], int)

    # 关联 store_b 订单的工单建单越界返回 403
    assert (
        json_client.post(
            "/api/v1/crm/tickets",
            json={"salesOrderId": str(order_b_id), "subject": "越界订单工单"},
        ).status_code
        == 403
    )

    # 非店铺维度角色(operations_manager 无任何店铺授权)调用看板 fail-closed 返回 0 且指定店铺返 403
    _use_principal(json_client, dept_only_id, roles=frozenset({"operations_manager"}))
    dept_dash = json_client.get("/api/v1/crm/dashboard")
    assert dept_dash.status_code == 200
    assert dept_dash.json()["reviews"] == 0
    assert dept_dash.json()["opportunities"] == 0
    assert dept_dash.json()["pipeline"] == 0
    assert (
        json_client.get("/api/v1/crm/dashboard", params={"storeId": str(store_a)}).status_code
        == 403
    )

    # AI 关闭时智能体写动作被拦截 (AI_MODE_OFF -> 409)
    with Session(engine) as session, session.begin():
        set_ai_mode(session, mode="off", updated_by=admin_id)
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    ai_blocked = json_client.post("/api/v1/crm/leads", json={"name": "AI Off Lead"})
    assert ai_blocked.status_code == 409

    # 审计哈希链完整有效
    with Session(engine) as session:
        assert verify_chain(session).ok
