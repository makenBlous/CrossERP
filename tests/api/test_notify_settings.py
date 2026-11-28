"""P2-02-notifyset 通知订阅、规则与渠道 9 接口、密钥脱敏、维度拦截与 AI 幂等审计测试。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.notify_settings import (
    get_notify_channel_plugins,
    get_notify_channels,
    get_notify_rules,
    get_notify_subscriptions,
    patch_notify_channels_by_id,
    patch_notify_rules_by_id,
    post_notify_channels,
    post_notify_channels_by_id_test,
    put_notify_subscriptions,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    ActionExecution,
    AuditLog,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    Notification,
    NotifyChannel,
    NotifyRule,
    NotifySubscription,
    NotifySubscriptionSet,
    Store,
    UserRole,
    UserStoreGrant,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...],
    permissions: tuple[str, ...],
    store_ids: list[UUID] | None,
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Notify-settings-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="notify settings api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        if store_ids is not None:
            for store_id in store_ids:
                session.add(
                    UserStoreGrant(
                        user_id=user.id,
                        store_id=store_id,
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _login(
    client: TestClient, username: str, password: str = "Notify-settings-password-123"
) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def test_notify_settings_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/notify/subscriptions",
            "get",
            get_notify_subscriptions,
            "Subscription",
            "Subscription.list",
            "notification:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/notify/subscriptions",
            "put",
            put_notify_subscriptions,
            "Subscription",
            "Subscription.update",
            "notification:write",
            "critical",
            "dispatcher",
            "200",
        ),
        (
            "/api/v1/notify/rules",
            "get",
            get_notify_rules,
            "NotifyRule",
            "NotifyRule.list",
            "notification:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/notify/rules/{id}",
            "patch",
            patch_notify_rules_by_id,
            "NotifyRule",
            "NotifyRule.update",
            "notification:write",
            "critical",
            "dispatcher",
            "200",
        ),
        (
            "/api/v1/notify/channel-plugins",
            "get",
            get_notify_channel_plugins,
            "ChannelPlugin",
            "ChannelPlugin.list",
            "notification:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/notify/channels",
            "get",
            get_notify_channels,
            "NotifyChannel",
            "NotifyChannel.list",
            "notification:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/notify/channels",
            "post",
            post_notify_channels,
            "NotifyChannel",
            "NotifyChannel.create",
            "notification:create",
            "critical",
            "dispatcher",
            "201",
        ),
        (
            "/api/v1/notify/channels/{id}",
            "patch",
            patch_notify_channels_by_id,
            "NotifyChannel",
            "NotifyChannel.update",
            "notification:write",
            "critical",
            "dispatcher",
            "200",
        ),
        (
            "/api/v1/notify/channels/{id}/test",
            "post",
            post_notify_channels_by_id_test,
            "NotifyChannel",
            "NotifyChannel.test",
            "notification:write",
            "low",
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


def test_notify_settings_auth_csrf_permissions_validation_and_unimplemented_scope(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine

    admin_name = f"nset-admin-{uuid4().hex[:8]}"
    auditor_name = f"nset-auditor-{uuid4().hex[:8]}"
    purchaser_name = f"nset-purchaser-{uuid4().hex[:8]}"
    ops_name = f"nset-ops-{uuid4().hex[:8]}"

    _make_user(engine, admin_name, roles=("owner_manager",), permissions=(), store_ids=None)
    _make_user(engine, auditor_name, roles=("auditor_template",), permissions=(), store_ids=None)
    _make_user(
        engine,
        purchaser_name,
        roles=("purchaser",),
        permissions=("notification:write", "notification:create"),
        store_ids=None,
    )
    _make_user(
        engine,
        ops_name,
        roles=("operations_manager",),
        permissions=("notification:write", "notification:create"),
        store_ids=None,
    )

    with Session(engine) as session:
        seeded_rule = session.scalar(
            select(NotifyRule).where(NotifyRule.event_type == "approval.decided")
        )
        assert seeded_rule is not None
        rule_id = seeded_rule.id

    with TestClient(app) as client:
        # 1. 未登录 -> 401
        fake_id = str(uuid4())
        assert client.get("/api/v1/notify/subscriptions").status_code == 401
        assert (
            client.put(
                "/api/v1/notify/subscriptions", json={"listVersion": 0, "items": []}
            ).status_code
            == 401
        )
        assert client.get("/api/v1/notify/rules").status_code == 401
        assert (
            client.patch(
                f"/api/v1/notify/rules/{rule_id}",
                json={"expectedVersion": 1, "enabled": False, "eventType": "approval.decided"},
            ).status_code
            == 401
        )
        assert client.get("/api/v1/notify/channel-plugins").status_code == 401
        assert client.get("/api/v1/notify/channels").status_code == 401
        assert (
            client.post(
                "/api/v1/notify/channels", json={"plugin": "feishu", "name": "飞书"}
            ).status_code
            == 401
        )
        assert (
            client.patch(
                f"/api/v1/notify/channels/{fake_id}", json={"expectedVersion": 1, "enabled": False}
            ).status_code
            == 401
        )
        assert client.post(f"/api/v1/notify/channels/{fake_id}/test", json={}).status_code == 401

        # 2. 无权用户 (auditor_template 不含 notification:*) -> 404
        csrf_auditor = _login(client, auditor_name)
        assert client.get("/api/v1/notify/subscriptions").status_code == 404
        assert (
            client.put(
                "/api/v1/notify/subscriptions",
                headers={"X-CSRF-Token": csrf_auditor},
                json={"listVersion": 0, "items": []},
            ).status_code
            == 404
        )
        assert client.get("/api/v1/notify/rules").status_code == 404
        assert (
            client.patch(
                f"/api/v1/notify/rules/{rule_id}",
                headers={"X-CSRF-Token": csrf_auditor},
                json={"expectedVersion": 1, "enabled": False, "eventType": "approval.decided"},
            ).status_code
            == 404
        )
        assert client.get("/api/v1/notify/channel-plugins").status_code == 404
        assert client.get("/api/v1/notify/channels").status_code == 404
        assert (
            client.post(
                "/api/v1/notify/channels",
                headers={"X-CSRF-Token": csrf_auditor},
                json={"plugin": "feishu", "name": "飞书"},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/v1/notify/channels/{fake_id}",
                headers={"X-CSRF-Token": csrf_auditor},
                json={"expectedVersion": 1, "enabled": False},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/notify/channels/{fake_id}/test",
                headers={"X-CSRF-Token": csrf_auditor},
                json={},
            ).status_code
            == 404
        )

        # 3. Cookie 写接口缺 CSRF -> 403 CSRF_INVALID
        csrf_admin = _login(client, admin_name)
        created_ch = client.post(
            "/api/v1/notify/channels",
            headers={"X-CSRF-Token": csrf_admin},
            json={"plugin": "webhook", "name": "告警 Webhook"},
        )
        assert created_ch.status_code == 201, created_ch.text
        channel_id = created_ch.json()["id"]

        for resp in (
            client.put("/api/v1/notify/subscriptions", json={"listVersion": 0, "items": []}),
            client.patch(
                f"/api/v1/notify/rules/{rule_id}",
                json={"expectedVersion": 1, "enabled": False, "eventType": "approval.decided"},
            ),
            client.post("/api/v1/notify/channels", json={"plugin": "email", "name": "邮件"}),
            client.patch(
                f"/api/v1/notify/channels/{channel_id}",
                json={"expectedVersion": 1, "enabled": False},
            ),
            client.post(f"/api/v1/notify/channels/{channel_id}/test", json={}),
        ):
            assert resp.status_code == 403, resp.text
            assert resp.json()["code"] == "CSRF_INVALID"

        # 4. extra="forbid", invalid sort, EMPTY_UPDATE, 404 不存在/非法 UUID
        assert (
            client.put(
                "/api/v1/notify/subscriptions",
                headers={"X-CSRF-Token": csrf_admin},
                json={"listVersion": 0, "items": [], "extraField": 1},
            ).status_code
            == 422
        )
        assert (
            client.patch(
                f"/api/v1/notify/rules/{rule_id}",
                headers={"X-CSRF-Token": csrf_admin},
                json={
                    "expectedVersion": 1,
                    "enabled": True,
                    "eventType": "approval.decided",
                    "extraField": 1,
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/notify/channels",
                headers={"X-CSRF-Token": csrf_admin},
                json={"plugin": "feishu", "name": "飞书", "extraField": 1},
            ).status_code
            == 422
        )
        empty_patch = client.patch(
            f"/api/v1/notify/channels/{channel_id}",
            headers={"X-CSRF-Token": csrf_admin},
            json={"expectedVersion": 1},
        )
        assert empty_patch.status_code == 422, empty_patch.text
        assert empty_patch.json()["code"] == "VALIDATION_FAILED"
        assert empty_patch.json()["details"]["rule"] == "EMPTY_UPDATE"

        empty_null_patch = client.patch(
            f"/api/v1/notify/channels/{channel_id}",
            headers={"X-CSRF-Token": csrf_admin},
            json={"expectedVersion": 1, "name": None},
        )
        assert empty_null_patch.status_code == 422
        assert empty_null_patch.json()["details"]["rule"] == "EMPTY_UPDATE"

        for bad_path in (
            "/api/v1/notify/subscriptions?sort=unknown",
            "/api/v1/notify/rules?sort=unknown",
            "/api/v1/notify/channel-plugins?sort=unknown",
            "/api/v1/notify/channels?sort=unknown",
        ):
            assert client.get(bad_path).status_code == 422

        assert (
            client.patch(
                f"/api/v1/notify/rules/{uuid4()}",
                headers={"X-CSRF-Token": csrf_admin},
                json={"expectedVersion": 1, "enabled": True, "eventType": "x"},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                "/api/v1/notify/rules/not-a-uuid",
                headers={"X-CSRF-Token": csrf_admin},
                json={"expectedVersion": 1, "enabled": True, "eventType": "x"},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                f"/api/v1/notify/channels/{uuid4()}",
                headers={"X-CSRF-Token": csrf_admin},
                json={"expectedVersion": 1, "name": "不存在"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/v1/notify/channels/{uuid4()}/test",
                headers={"X-CSRF-Token": csrf_admin},
                json={},
            ).status_code
            == 404
        )

        # 5. 未实现维度拦截 (purchaser 与 operations_manager 在全部 9 接口均返回 403)
        for blocked_name in (purchaser_name, ops_name):
            csrf_blocked = _login(client, blocked_name)
            headers_blocked = {"X-CSRF-Token": csrf_blocked}
            responses = [
                client.get("/api/v1/notify/subscriptions"),
                client.put(
                    "/api/v1/notify/subscriptions",
                    headers=headers_blocked,
                    json={"listVersion": 0, "items": []},
                ),
                client.get("/api/v1/notify/rules"),
                client.patch(
                    f"/api/v1/notify/rules/{rule_id}",
                    headers=headers_blocked,
                    json={"expectedVersion": 1, "enabled": False, "eventType": "approval.decided"},
                ),
                client.get("/api/v1/notify/channel-plugins"),
                client.get("/api/v1/notify/channels"),
                client.post(
                    "/api/v1/notify/channels",
                    headers=headers_blocked,
                    json={"plugin": "feishu", "name": "被拦截渠道"},
                ),
                client.patch(
                    f"/api/v1/notify/channels/{channel_id}",
                    headers=headers_blocked,
                    json={"expectedVersion": 1, "enabled": False},
                ),
                client.post(
                    f"/api/v1/notify/channels/{channel_id}/test",
                    headers=headers_blocked,
                    json={},
                ),
            ]
            for resp in responses:
                assert resp.status_code == 403, resp.text
                body = resp.json()
                assert body["code"] == "DATA_SCOPE_DENIED"
                assert body["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    engine.dispose()


def test_notify_subscriptions_rules_plugins_channels_secret_and_ai_critical_cap(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine

    store_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Store(
                id=store_id,
                name="设置测试店铺",
                platform="amazon",
                marketplace="US",
                currency="USD",
            )
        )

    admin_a = _make_user(
        engine,
        f"nset-a-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=(),
        store_ids=None,
    )
    user_b = _make_user(
        engine,
        f"nset-b-{uuid4().hex[:8]}",
        roles=("store_operator",),
        permissions=("notification:read", "notification:write"),
        store_ids=[store_id],
    )
    agent_a = Principal(
        user_id=admin_a.user_id,
        roles=admin_a.roles,
        actor_type=ActorType.AGENT,
        agent_id="nset-agent-1",
        on_behalf_of=admin_a.user_id,
    )

    secret_v1 = "super-secret-token-v1-do-not-leak"
    secret_v2 = "super-secret-token-v2-rotated"

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: admin_a

        # 1. 订阅初始 listVersion == 0, CHANNEL_NOT_IN_P2 422, 重复项 422
        init_sub = client.get("/api/v1/notify/subscriptions")
        assert init_sub.status_code == 200, init_sub.text
        assert init_sub.json()["listVersion"] == 0
        assert init_sub.json()["total"] == 0
        assert init_sub.json()["items"] == []

        bad_ch = client.put(
            "/api/v1/notify/subscriptions",
            json={
                "listVersion": 0,
                "items": [{"eventType": "rfq.sent", "channel": "feishu"}],
            },
        )
        assert bad_ch.status_code == 422, bad_ch.text
        assert bad_ch.json()["code"] == "VALIDATION_FAILED"
        assert bad_ch.json()["details"]["rule"] == "CHANNEL_NOT_IN_P2"

        dup_sub = client.put(
            "/api/v1/notify/subscriptions",
            json={
                "listVersion": 0,
                "items": [
                    {"eventType": "rfq.sent", "channel": "in_app"},
                    {"eventType": "rfq.sent", "channel": "in_app"},
                ],
            },
        )
        assert dup_sub.status_code == 422

        # 2. 保存订阅 0 -> 1 + 冲突 409 + 跨用户隔离
        save_sub = client.put(
            "/api/v1/notify/subscriptions",
            headers={"Idempotency-Key": "sub-save-1", "X-Request-ID": "req-sub-save-1"},
            json={
                "listVersion": 0,
                "items": [
                    {"eventType": "approval.decided", "channel": "in_app"},
                    {"eventType": "rfq.sent", "channel": "in_app"},
                ],
            },
        )
        assert save_sub.status_code == 200, save_sub.text
        save_data = save_sub.json()
        assert save_data["listVersion"] == 1
        assert save_data["version"] == 1
        assert len(save_data["items"]) == 2

        stale_sub = client.put(
            "/api/v1/notify/subscriptions",
            json={
                "listVersion": 0,
                "items": [{"eventType": "rfq.sent", "channel": "in_app"}],
            },
        )
        assert stale_sub.status_code == 409
        assert stale_sub.json()["code"] == "CONFLICT_VERSION"

        list_sub = client.get("/api/v1/notify/subscriptions?q=rfq&sort=-eventType")
        assert list_sub.status_code == 200
        assert list_sub.json()["listVersion"] == 1
        assert list_sub.json()["total"] == 1
        assert list_sub.json()["items"][0]["eventType"] == "rfq.sent"

        app.dependency_overrides[get_principal] = lambda: user_b
        b_sub = client.get("/api/v1/notify/subscriptions")
        assert b_sub.status_code == 200
        assert b_sub.json()["listVersion"] == 0
        assert b_sub.json()["total"] == 0

        # 3. 通知规则默认播种 5 条 + PATCH 更新与 409 版本冲突
        app.dependency_overrides[get_principal] = lambda: admin_a
        rules_resp = client.get("/api/v1/notify/rules?sort=eventType")
        assert rules_resp.status_code == 200, rules_resp.text
        assert rules_resp.json()["total"] == 5
        event_types = {item["eventType"] for item in rules_resp.json()["items"]}
        assert event_types == {
            "approval.decided",
            "inventory_alert.triggered",
            "order_exception.opened",
            "replenishment_plan.ready",
            "rfq.sent",
        }
        target_rule = rules_resp.json()["items"][0]
        target_rule_id = target_rule["id"]

        patch_rule = client.patch(
            f"/api/v1/notify/rules/{target_rule_id}",
            json={
                "expectedVersion": 1,
                "enabled": False,
                "eventType": target_rule["eventType"],
                "minSeverity": "warning",
            },
        )
        assert patch_rule.status_code == 200, patch_rule.text
        assert patch_rule.json()["version"] == 2
        assert patch_rule.json()["enabled"] is False
        assert patch_rule.json()["minSeverity"] == "warning"

        stale_rule = client.patch(
            f"/api/v1/notify/rules/{target_rule_id}",
            json={
                "expectedVersion": 1,
                "enabled": True,
                "eventType": target_rule["eventType"],
            },
        )
        assert stale_rule.status_code == 409
        assert stale_rule.json()["code"] == "CONFLICT_VERSION"

        # 4. 渠道插件列表 5 个插件及能力清单
        plugins_resp = client.get("/api/v1/notify/channel-plugins?sort=key")
        assert plugins_resp.status_code == 200, plugins_resp.text
        assert plugins_resp.json()["total"] == 5
        plugins_by_key = {item["key"]: item for item in plugins_resp.json()["items"]}
        assert set(plugins_by_key.keys()) == {"feishu", "wecom", "dingtalk", "email", "webhook"}
        assert plugins_by_key["feishu"]["capabilities"] == ["send", "card", "binding", "callback"]
        assert client.get("/api/v1/notify/channel-plugins?q=card").json()["total"] == 3

        # 5. 创建/更新渠道: 明文 secret 只写不回显 (DB 存 SHA-256, 审计/版本/事件零泄露)
        ch_no_secret = client.post(
            "/api/v1/notify/channels",
            json={"plugin": "email", "name": "运维邮件", "address": "ops@example.com"},
        )
        assert ch_no_secret.status_code == 201, ch_no_secret.text
        assert ch_no_secret.json()["secretStatus"] == "未配置"
        assert "secret" not in ch_no_secret.json()

        ch_create = client.post(
            "/api/v1/notify/channels",
            headers={"Idempotency-Key": "ch-create-1", "X-Request-ID": "req-ch-create-1"},
            json={
                "plugin": "feishu",
                "name": "飞书群机器人",
                "endpointUrl": "https://open.feishu.cn/open-apis/bot/v2/hook/demo",
                "appId": "cli_demo",
                "secret": secret_v1,
            },
        )
        assert ch_create.status_code == 201, ch_create.text
        ch_body = ch_create.json()
        ch_id = ch_body["id"]
        assert ch_body["secretStatus"] == "已配置"
        assert "secret" not in ch_body
        assert "secretDigest" not in ch_body
        assert secret_v1 not in json.dumps(ch_body, ensure_ascii=False)

        ch_list = client.get("/api/v1/notify/channels?q=飞书")
        assert ch_list.status_code == 200
        assert ch_list.json()["total"] == 1
        assert ch_list.json()["items"][0]["secretStatus"] == "已配置"
        assert secret_v1 not in ch_list.text

        ch_update = client.patch(
            f"/api/v1/notify/channels/{ch_id}",
            headers={"X-Request-ID": "req-ch-update-1"},
            json={
                "expectedVersion": 1,
                "name": "飞书群机器人-已轮换",
                "enabled": False,
                "secret": secret_v2,
            },
        )
        assert ch_update.status_code == 200, ch_update.text
        ch_upd_body = ch_update.json()
        assert ch_upd_body["version"] == 2
        assert ch_upd_body["enabled"] is False
        assert ch_upd_body["secretStatus"] == "已配置"
        assert secret_v1 not in ch_update.text
        assert secret_v2 not in ch_update.text

        stale_ch = client.patch(
            f"/api/v1/notify/channels/{ch_id}",
            json={"expectedVersion": 1, "enabled": True},
        )
        assert stale_ch.status_code == 409
        assert stale_ch.json()["code"] == "CONFLICT_VERSION"

        # 6. 全部 4 个 critical 动作拦截 Agent -> 403 AI_AUTONOMY_CAPPED
        app.dependency_overrides[get_principal] = lambda: agent_a
        critical_calls = [
            client.put(
                "/api/v1/notify/subscriptions",
                json={"listVersion": 1, "items": []},
            ),
            client.patch(
                f"/api/v1/notify/rules/{target_rule_id}",
                json={
                    "expectedVersion": 2,
                    "enabled": True,
                    "eventType": target_rule["eventType"],
                },
            ),
            client.post(
                "/api/v1/notify/channels",
                json={"plugin": "dingtalk", "name": "AI 试图创建渠道"},
            ),
            client.patch(
                f"/api/v1/notify/channels/{ch_id}",
                json={"expectedVersion": 2, "enabled": True},
            ),
        ]
        for resp in critical_calls:
            assert resp.status_code == 403, resp.text
            assert resp.json()["code"] == "AI_AUTONOMY_CAPPED"

    # 7. 全新 Session 核验 DB SHA-256 摘要、订阅事件与零明文密钥泄露
    with Session(engine) as fresh:
        sub_set = fresh.get(NotifySubscriptionSet, admin_a.user_id)
        assert sub_set is not None and sub_set.list_version == 1
        subs_a = list(
            fresh.scalars(
                select(NotifySubscription).where(NotifySubscription.user_id == admin_a.user_id)
            )
        )
        assert len(subs_a) == 2

        sub_events = list(
            fresh.scalars(
                select(EntityEvent).where(
                    EntityEvent.entity_type == "Subscription",
                    EntityEvent.entity_id == str(admin_a.user_id),
                )
            )
        )
        assert [ev.event_type for ev in sub_events] == ["subscription.updated"]

        ch_row = fresh.get(NotifyChannel, UUID(ch_id))
        assert ch_row is not None
        assert ch_row.version == 2
        assert ch_row.secret_digest == hashlib.sha256(secret_v2.encode("utf-8")).hexdigest()

        for audit_row in fresh.scalars(
            select(AuditLog).where(AuditLog.target_type == "NotifyChannel")
        ):
            serialized = json.dumps(
                {
                    "diff": audit_row.diff_json,
                    "before": audit_row.before_json,
                    "after": audit_row.after_json,
                },
                ensure_ascii=False,
            )
            assert secret_v1 not in serialized
            assert secret_v2 not in serialized
            assert ch_row.secret_digest not in serialized

        for ver_row in fresh.scalars(
            select(EntityVersion).where(
                EntityVersion.entity_type == "NotifyChannel",
                EntityVersion.entity_id == ch_id,
            )
        ):
            serialized = json.dumps(
                {
                    "before": ver_row.before_json,
                    "after": ver_row.after_json,
                    "diff": ver_row.diff_json,
                },
                ensure_ascii=False,
            )
            assert secret_v1 not in serialized
            assert secret_v2 not in serialized
            assert "secretStatus" in serialized

        for ev_row in fresh.scalars(
            select(EntityEvent).where(
                EntityEvent.entity_type == "NotifyChannel",
                EntityEvent.entity_id == ch_id,
            )
        ):
            serialized = json.dumps(ev_row.payload_json, ensure_ascii=False)
            assert secret_v1 not in serialized
            assert secret_v2 not in serialized

        for exec_row in fresh.scalars(
            select(ActionExecution).where(ActionExecution.entity_type == "NotifyChannel")
        ):
            serialized = json.dumps(exec_row.result_json, ensure_ascii=False)
            assert secret_v1 not in serialized
            assert secret_v2 not in serialized

    engine.dispose()


def test_notify_channel_test_low_risk_ai_idempotency_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine

    user_a = _make_user(
        engine,
        f"nset-test-a-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=(),
        store_ids=None,
    )
    user_b = _make_user(
        engine,
        f"nset-test-b-{uuid4().hex[:8]}",
        roles=("owner_manager",),
        permissions=(),
        store_ids=None,
    )
    agent_a = Principal(
        user_id=user_a.user_id,
        roles=user_a.roles,
        actor_type=ActorType.AGENT,
        agent_id="nset-test-agent-1",
        on_behalf_of=user_a.user_id,
    )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: user_a
        create_resp = client.post(
            "/api/v1/notify/channels",
            json={
                "plugin": "dingtalk",
                "name": "钉钉告警群",
                "endpointUrl": "https://oapi.dingtalk.com/robot/send?access_token=demo",
                "secret": "dingtalk-secret-abc",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        channel_id = create_resp.json()["id"]

        # 1. Agent (low 风险) 直接执行 POST /channels/{id}/test + 幂等回放 + 同键不同体 409
        app.dependency_overrides[get_principal] = lambda: agent_a
        test_resp = client.post(
            f"/api/v1/notify/channels/{channel_id}/test",
            headers={"Idempotency-Key": "ch-test-idem-1", "X-Request-ID": "req-ch-test-ai"},
            json={"reason": "AI 巡检连通性", "expectedVersion": 1},
        )
        assert test_resp.status_code == 200, test_resp.text
        test_body = test_resp.json()
        assert test_body["id"] == channel_id
        assert test_body["delivery"] == "not_sent"
        assert test_body["reason"] == "EXTERNAL_CHANNEL_NOT_IN_P2"
        assert test_body["lastTestedAt"].endswith("+00:00")
        assert test_body["version"] == 2
        assert test_body["secretStatus"] == "已配置"
        assert "dingtalk-secret-abc" not in test_resp.text
        ai_message_id = test_body["messageId"]

        replay_resp = client.post(
            f"/api/v1/notify/channels/{channel_id}/test",
            headers={"Idempotency-Key": "ch-test-idem-1"},
            json={"reason": "AI 巡检连通性", "expectedVersion": 1},
        )
        assert replay_resp.status_code == 200
        assert replay_resp.json() == test_body

        conflict_idem = client.post(
            f"/api/v1/notify/channels/{channel_id}/test",
            headers={"Idempotency-Key": "ch-test-idem-1"},
            json={"reason": "修改原因", "expectedVersion": 1},
        )
        assert conflict_idem.status_code == 409
        assert conflict_idem.json()["code"] == "IDEMPOTENCY_CONFLICT"

        # 2. 被代表人 user_a 通过 GET /notify/messages 真实查到 kind="channel_test" 站内消息
        app.dependency_overrides[get_principal] = lambda: user_a
        msg_list = client.get("/api/v1/notify/messages")
        assert msg_list.status_code == 200, msg_list.text
        assert msg_list.json()["total"] == 1
        msg_item = msg_list.json()["items"][0]
        assert msg_item["messageId"] == ai_message_id
        assert msg_item["kind"] == "channel_test"
        assert msg_item["status"] == "unread"
        assert msg_item["refEntity"] == "NotifyChannel"
        assert msg_item["refId"] == channel_id

        # 3. 乐观锁冲突 409 & 无请求体调用兼容 & 他人同键独立执行
        stale_test = client.post(
            f"/api/v1/notify/channels/{channel_id}/test",
            json={"expectedVersion": 1},
        )
        assert stale_test.status_code == 409
        assert stale_test.json()["code"] == "CONFLICT_VERSION"

        no_body_test = client.post(
            f"/api/v1/notify/channels/{channel_id}/test",
            headers={"Idempotency-Key": "ch-test-idem-nobody"},
        )
        assert no_body_test.status_code == 200, no_body_test.text
        assert no_body_test.json()["delivery"] == "not_sent"
        assert no_body_test.json()["version"] == 3

        app.dependency_overrides[get_principal] = lambda: user_b
        b_test = client.post(
            f"/api/v1/notify/channels/{channel_id}/test",
            headers={"Idempotency-Key": "ch-test-idem-1"},
            json={"reason": "AI 巡检连通性", "expectedVersion": 1},
        )
        # user_b 同键独立执行, 看不到 agent_a 的回放结果, 按当前实际版本 3 触发 409
        assert b_test.status_code == 409
        assert b_test.json()["code"] == "CONFLICT_VERSION"

        b_test_ok = client.post(
            f"/api/v1/notify/channels/{channel_id}/test",
            headers={"Idempotency-Key": "ch-test-idem-b-ok"},
            json={},
        )
        assert b_test_ok.status_code == 200
        assert b_test_ok.json()["version"] == 4
        b_msgs = client.get("/api/v1/notify/messages")
        assert b_msgs.status_code == 200
        assert b_msgs.json()["total"] == 1
        assert b_msgs.json()["items"][0]["kind"] == "channel_test"

        # 4. 撤权后同键回放返回 404
        with Session(engine, expire_on_commit=False) as session, session.begin():
            for ur in session.scalars(select(UserRole).where(UserRole.user_id == user_a.user_id)):
                session.delete(ur)
        user_a_revoked = Principal(user_id=user_a.user_id, roles=frozenset())
        app.dependency_overrides[get_principal] = lambda: user_a_revoked
        assert (
            client.post(
                f"/api/v1/notify/channels/{channel_id}/test",
                headers={"Idempotency-Key": "ch-test-idem-nobody"},
            ).status_code
            == 404
        )

    # 5. 全新 Session 核验通道状态、站内通知与审计记录
    with Session(engine) as fresh:
        ch_db = fresh.get(NotifyChannel, UUID(channel_id))
        assert ch_db is not None
        assert ch_db.last_test_delivery == "not_sent"
        assert ch_db.last_tested_at is not None
        assert ch_db.version == 4

        notif_db = fresh.get(Notification, UUID(ai_message_id))
        assert notif_db is not None
        assert notif_db.kind == "channel_test"
        assert notif_db.recipient_user_id == user_a.user_id
        assert notif_db.ref_entity == "NotifyChannel"
        assert notif_db.ref_id == channel_id

        ai_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "NotifyChannel",
                AuditLog.action == "NotifyChannel.test",
                AuditLog.request_id == "req-ch-test-ai",
            )
        )
        assert ai_audit is not None
        assert ai_audit.actor_type == "agent"
        assert ai_audit.on_behalf_of == str(user_a.user_id)

        ver_count = fresh.scalar(
            select(func.count())
            .select_from(EntityVersion)
            .where(
                EntityVersion.entity_type == "NotifyChannel",
                EntityVersion.entity_id == channel_id,
            )
        )
        assert ver_count == 4

        test_events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(
                    EntityEvent.entity_type == "NotifyChannel",
                    EntityEvent.entity_id == channel_id,
                )
            )
        )
        assert test_events.count("notify_channel.test.done") == 3

    engine.dispose()
