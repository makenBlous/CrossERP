"""P5-03a 可插拔 IM 审批渠道、OAuth 绑定、加密配置与五重安全门控回调完整测试。"""

# ruff: noqa: RUF003

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

import yaml  # type: ignore[import-untyped]
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import SecretKeyRing
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.im_approvals import (
    delete_im_bindings_route,
    get_im_approval_card_preview_route,
    get_im_approval_settings_route,
    get_im_bindings_me_route,
    get_im_bindings_oauth_callback_route,
    post_im_bindings_start_route,
    post_im_callbacks_route,
    put_im_approval_settings_route,
)
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.audit.security import SecurityEventName, verify_security_chain
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Approval,
    AppUser,
    AuditLog,
    EntityEvent,
    IamPermissionOverride,
    ImApprovalSetting,
    ImBinding,
    ImCallbackReplay,
    SecurityEvent,
    Sku,
    SkuCost,
    Store,
    UserStoreGrant,
    WorkflowRule,
)
from crosserp.im.channel_protocol import (
    SUPPORTED_IM_CHANNELS,
    compute_callback_signature,
    get_approval_channel,
    list_channel_manifests,
)
from crosserp.im.service import IM_APPROVAL_SETTING_AAD
from crosserp.platform.approval_effect import build_effect
from crosserp.platform.principal import ActorType, Principal, get_principal

_TEST_PASSWORD = "Im-approval-test-password-123"


def _app_of(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _login(client: TestClient, username: str, password: str = _TEST_PASSWORD) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(client.cookies["crosserp_csrf"])


def _headers(csrf: str, key: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Idempotency-Key": key}


def _seed_user(session: Session, username: str, *roles: Role, active: bool = True) -> AppUser:
    user = create_user(session, username=username, password=_TEST_PASSWORD, roles=roles)
    if not active:
        user.is_active = False
        session.flush()
    return user


def _grant_permission(session: Session, user_id: UUID, permission: str) -> None:
    session.add(
        IamPermissionOverride(
            user_id=user_id,
            permission=permission,
            effect="allow",
            reason="im approval test",
            data_scopes=[],
            created_at=datetime.now(UTC),
        )
    )
    session.flush()


def _seed_workflow_rule(session: Session, approval_type: str, *, role: str = "finance") -> None:
    existing = session.scalar(
        select(WorkflowRule).where(WorkflowRule.approval_type == approval_type)
    )
    if existing is not None:
        return
    session.add(
        WorkflowRule(
            id=uuid4(),
            approval_type=approval_type,
            version=1,
            steps_json=[{"kind": "role", "role": role}],
            enabled=True,
            updated_at=datetime.now(UTC),
        )
    )
    session.flush()


def _create_pending_approval(
    session: Session,
    *,
    submitter_id: UUID,
    amount_minor: int,
    currency: str = "CNY",
    approval_type: str = "skucost",
) -> Approval:
    _seed_workflow_rule(session, approval_type, role="finance")
    store_id = uuid4()
    session.add(
        Store(
            id=store_id,
            name="IM测试店",
            platform="amazon",
            marketplace="US",
            currency=currency,
            legal_entity="TestEntity",
            version=1,
        )
    )
    session.flush()
    internal_sku = f"SKU-{uuid4().hex[:6]}"
    session.add(
        Sku(
            id=uuid4(),
            store_id=store_id,
            platform_sku=f"P-{internal_sku}",
            internal_sku=internal_sku,
            title="IM测试商品",
            active=True,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
    )
    session.add(
        UserStoreGrant(
            user_id=submitter_id,
            store_id=store_id,
            granted_by=submitter_id,
            granted_at=datetime.now(UTC),
        )
    )
    session.flush()

    target_id = str(uuid4())
    payload = {
        "storeId": str(store_id),
        "internalSku": internal_sku,
        "period": "2026-11",
        "unitCost": {"amountMinor": amount_minor, "currency": currency},
        "amount": {"amountMinor": amount_minor, "currency": currency},
        "source": "manual",
    }
    submitter_principal = Principal(user_id=submitter_id, roles=frozenset({Role.OPERATOR.value}))
    effect = build_effect(
        action="SkuCost.create",
        entity="SkuCost",
        entity_id=target_id,
        permission="sku_cost:write",
        payload=payload,
        bound_version=0,
        risk_tier="high",
        principal=submitter_principal,
        request_id="seed-req",
    )
    submission = ApprovalGatewayImpl(session).submit(
        principal=submitter_principal,
        entity="SkuCost",
        action="SkuCost.create",
        payload=payload,
        risk_tier="high",
        approval_type=approval_type,
        target_id=target_id,
        effect=effect,
        request_id="seed-req",
    )
    approval = session.get(Approval, submission.approval_id)
    assert approval is not None
    return approval


def _configure_im_settings(
    client: TestClient,
    csrf: str,
    *,
    enabled: bool = True,
    channels: list[str] | None = None,
    allowed_types: list[str] | None = None,
    threshold: str = "50000",
    secrets_map: dict[str, str] | None = None,
    expected_version: int | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "enabled": enabled,
        "allowedTypes": [] if allowed_types is None else allowed_types,
        "channels": ["feishu", "wecom", "dingtalk"] if channels is None else channels,
        "cardTtlMinutes": 1440,
        "currency": "CNY",
        "webOnlyThresholdAmount": threshold,
    }
    if secrets_map is not None:
        body["callbackSecrets"] = secrets_map
    if expected_version is not None:
        body["expectedVersion"] = expected_version
    resp = client.put(
        "/api/v1/im/approval-settings",
        json=body,
        headers=_headers(csrf, f"im-setting-{uuid4().hex}"),
    )
    assert resp.status_code == 200, resp.text
    return cast(dict[str, Any], resp.json())


def _bind_user_via_oauth(
    client: TestClient,
    username: str,
    *,
    channel: str,
    external_user_id: str,
) -> None:
    csrf = _login(client, username)
    start_resp = client.post(
        f"/api/v1/im/bindings/{channel}/start",
        json={},
        headers=_headers(csrf, f"start-{uuid4().hex}"),
    )
    assert start_resp.status_code == 200, start_resp.text
    state = start_resp.json()["state"]
    cb_resp = client.get(
        f"/api/v1/im/bindings/{channel}/oauth-callback",
        params={"state": state, "externalUserId": external_user_id},
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302, cb_resp.text
    client.cookies.clear()


def _signed_callback_body(
    *,
    channel: str,
    secret: str,
    approval_id: str,
    external_user_id: str,
    decision: str,
    content_hash: str,
    nonce: str,
    timestamp: int,
    comment: str = "IM 同意",
) -> dict[str, Any]:
    sig = compute_callback_signature(
        secret,
        channel=channel,
        timestamp=timestamp,
        nonce=nonce,
        approval_id=approval_id,
        external_user_id=external_user_id,
        decision=decision,
        content_hash=content_hash,
    )
    return {
        "channel": channel,
        "raw": {
            "nonce": nonce,
            "timestamp": timestamp,
            "signature": sig,
            "externalUserId": external_user_id,
            "approvalId": approval_id,
            "decision": decision,
            "contentHash": content_hash,
            "comment": comment,
        },
    }


def test_im_approvals_openapi_contract_and_channel_manifests(json_client: TestClient) -> None:
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    paths = spec["paths"]

    expected: list[tuple[Callable[..., Any], str, str, str, str, str, str, str]] = [
        (
            get_im_bindings_me_route,
            "/api/v1/im/bindings/me",
            "get",
            "ImBinding",
            "ImBinding.read_me",
            "integration:read",
            "none",
            "none",
        ),
        (
            post_im_bindings_start_route,
            "/api/v1/im/bindings/{channel}/start",
            "post",
            "ImBinding",
            "ImBinding.start",
            "integration:read",
            "critical",
            "dispatcher",
        ),
        (
            get_im_bindings_oauth_callback_route,
            "/api/v1/im/bindings/{channel}/oauth-callback",
            "get",
            "ImBinding",
            "ImBinding.read_oauth_callback",
            "public",
            "critical",
            "none",
        ),
        (
            delete_im_bindings_route,
            "/api/v1/im/bindings/{channel}",
            "delete",
            "ImBinding",
            "ImBinding.delete",
            "integration:read",
            "critical",
            "dispatcher",
        ),
        (
            get_im_approval_settings_route,
            "/api/v1/im/approval-settings",
            "get",
            "ImApprovalSetting",
            "ImApprovalSetting.list",
            "approval:write",
            "none",
            "none",
        ),
        (
            put_im_approval_settings_route,
            "/api/v1/im/approval-settings",
            "put",
            "ImApprovalSetting",
            "ImApprovalSetting.update",
            "approval:write",
            "critical",
            "dispatcher",
        ),
        (
            get_im_approval_card_preview_route,
            "/api/v1/im/approval-cards/{approvalId}/preview",
            "get",
            "ImApprovalCard",
            "ImApprovalCard.read_preview",
            "approval:approve",
            "none",
            "none",
        ),
        (
            post_im_callbacks_route,
            "/api/v1/im/callbacks/{channel}",
            "post",
            "ImApprovalCard",
            "ImApprovalCard.invoke",
            "signature",
            "critical",
            "none",
        ),
    ]

    generated = _app_of(json_client).openapi()["paths"]
    for fn, path, method, entity, action, permission, risk_tier, idem in expected:
        meta = ENDPOINT_METADATA[fn]
        assert meta.entity == entity
        assert meta.action == action
        assert meta.permission == permission
        assert meta.risk_tier == risk_tier
        assert meta.idempotency == idem
        draft_x = paths[path][method]["x-crosserp"]
        assert draft_x["entity"] == entity
        assert draft_x["action"] == action
        assert draft_x["permission"] == permission
        assert draft_x["riskTier"] == risk_tier
        actual_x = generated[path][method]["x-crosserp"]
        assert actual_x == {
            "entity": entity,
            "action": action,
            "permission": permission,
            "riskTier": risk_tier,
        }

    manifests = list_channel_manifests()
    assert [m["key"] for m in manifests] == list(SUPPORTED_IM_CHANNELS)
    for key in SUPPORTED_IM_CHANNELS:
        adapter = get_approval_channel(key)
        manifest = adapter.manifest()
        assert "callback" in manifest.capabilities
        assert "callbackSecret" in manifest.secrets
        assert "callbackSecret" in manifest.config_schema["required"]
        assert adapter.health_check()["status"] == "ok"


def test_im_binding_oauth_lifecycle_one_to_one_and_agent_guard(json_client: TestClient) -> None:
    engine = _app_of(json_client).state.database_engine
    with Session(engine) as session, session.begin():
        u1 = _seed_user(session, "im-bind-u1", Role.OPERATOR)
        u2 = _seed_user(session, "im-bind-u2", Role.OPERATOR)
        u3_inactive = _seed_user(session, "im-bind-u3", Role.OPERATOR, active=False)
        _seed_user(session, "im-bind-viewer", Role.VIEWER)
        _grant_permission(session, u1.id, "integration:read")
        _grant_permission(session, u2.id, "integration:read")
        u1_id, u2_id, u3_id = u1.id, u2.id, u3_inactive.id

    _login(json_client, "im-bind-viewer")
    assert json_client.get("/api/v1/im/bindings/me").status_code == 404
    json_client.cookies.clear()

    csrf1 = _login(json_client, "im-bind-u1")

    # 1. 初始未绑定
    me0 = json_client.get("/api/v1/im/bindings/me")
    assert me0.status_code == 200
    assert all(item["status"] == "unbound" for item in me0.json()["items"])

    # 2. 发起绑定，签发高熵 state
    start_resp = json_client.post(
        "/api/v1/im/bindings/feishu/start",
        json={},
        headers=_headers(csrf1, "bind-start-1"),
    )
    assert start_resp.status_code == 200, start_resp.text
    state = start_resp.json()["state"]
    assert len(state) >= 32
    authorize_url = start_resp.json()["authorizeUrl"]
    parsed_qs = parse_qs(urlparse(authorize_url).query)
    assert parsed_qs["state"] == [state]

    # 读接口不得泄露 oauth_state
    me_pending = json_client.get("/api/v1/im/bindings/me")
    assert me_pending.status_code == 200
    assert state not in json.dumps(me_pending.json())

    # 3. 伪造 state 被拒绝并记 SecurityEvent
    bad_cb = json_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": "forged-state-xyz", "externalUserId": "fs-ext-1"},
        follow_redirects=False,
    )
    assert bad_cb.status_code == 403

    # 4. 合法 state 完成绑定并返回 302
    good_cb = json_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": state, "externalUserId": "fs-ext-1"},
        follow_redirects=False,
    )
    assert good_cb.status_code == 302
    assert "/settings/im-bindings" in good_cb.headers["location"]

    # 5. 重放同一 state 被拒绝并记安全事件
    replay_cb = json_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": state, "externalUserId": "fs-ext-1"},
        follow_redirects=False,
    )
    assert replay_cb.status_code == 403

    me_bound = json_client.get("/api/v1/im/bindings/me")
    feishu_item = next(i for i in me_bound.json()["items"] if i["channel"] == "feishu")
    assert feishu_item["status"] == "bound"
    assert feishu_item["externalUserId"] == "fs-ext-1"

    # 6. 另一在职用户尝试绑定相同 external_user_id 被 409 拒绝
    json_client.cookies.clear()
    csrf2 = _login(json_client, "im-bind-u2")
    start2 = json_client.post(
        "/api/v1/im/bindings/feishu/start",
        json={},
        headers=_headers(csrf2, "bind-start-2"),
    )
    assert start2.status_code == 200
    conflict_cb = json_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": start2.json()["state"], "externalUserId": "fs-ext-1"},
        follow_redirects=False,
    )
    assert conflict_cb.status_code == 409

    # 7. 原用户 u1 解绑后，u2 可以绑定 fs-ext-1
    json_client.cookies.clear()
    csrf1 = _login(json_client, "im-bind-u1")
    del_resp = json_client.delete(
        "/api/v1/im/bindings/feishu",
        headers=_headers(csrf1, "bind-del-1"),
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["status"] == "unbound"

    # 再次解绑返回 404
    del_again = json_client.delete(
        "/api/v1/im/bindings/feishu",
        headers=_headers(csrf1, "bind-del-2"),
    )
    assert del_again.status_code == 404

    json_client.cookies.clear()
    csrf2 = _login(json_client, "im-bind-u2")
    start2_b = json_client.post(
        "/api/v1/im/bindings/feishu/start",
        json={},
        headers=_headers(csrf2, "bind-start-2b"),
    )
    ok_cb2 = json_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": start2_b.json()["state"], "externalUserId": "fs-ext-1"},
        follow_redirects=False,
    )
    assert ok_cb2.status_code == 302

    # 8. Agent 调用 start / delete 均被拦截 403
    json_client.cookies.clear()
    app = _app_of(json_client)
    app.dependency_overrides[get_principal] = lambda: Principal(
        user_id=u1_id,
        roles=frozenset({Role.OPERATOR.value}),
        actor_type=ActorType.AGENT,
        agent_id="agent-1",
        on_behalf_of=u1_id,
        channel="mcp",
    )
    try:
        agent_start = json_client.post(
            "/api/v1/im/bindings/wecom/start",
            json={},
            headers={"Idempotency-Key": "agent-start-1"},
        )
        assert agent_start.status_code == 403
        assert agent_start.json()["code"] == "AI_AUTONOMY_CAPPED"

        agent_del = json_client.delete(
            "/api/v1/im/bindings/feishu",
            headers={"Idempotency-Key": "agent-del-1"},
        )
        assert agent_del.status_code == 403
        assert agent_del.json()["code"] == "AI_AUTONOMY_CAPPED"
    finally:
        app.dependency_overrides.pop(get_principal, None)

    # 9. 停用用户残留 state 无法完成回调绑定
    with Session(engine) as session, session.begin():
        session.add(
            ImBinding(
                id=uuid4(),
                user_id=u3_id,
                channel="dingtalk",
                external_user_id=None,
                oauth_state="inactive-user-state",
                status="pending",
                version=1,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
                provenance_json={},
            )
        )
    inactive_cb = json_client.get(
        "/api/v1/im/bindings/dingtalk/oauth-callback",
        params={"state": "inactive-user-state", "externalUserId": "dt-ext-3"},
        follow_redirects=False,
    )
    assert inactive_cb.status_code == 403

    with Session(engine) as session:
        assert verify_security_chain(session) is True
        sec_count = session.scalar(
            select(func.count(SecurityEvent.id)).where(
                SecurityEvent.event == SecurityEventName.PERMISSION_DENIED.value
            )
        )
        assert int(sec_count or 0) >= 3
        u2_binding = session.scalar(
            select(ImBinding).where(ImBinding.user_id == u2_id, ImBinding.channel == "feishu")
        )
        assert u2_binding is not None and u2_binding.status == "bound"


def test_im_approval_settings_encryption_mask_rejection_and_optimistic_lock(
    json_client: TestClient,
) -> None:
    engine = _app_of(json_client).state.database_engine
    with Session(engine) as session, session.begin():
        admin = _seed_user(session, "im-admin", Role.ADMIN)
        _seed_user(session, "im-viewer", Role.VIEWER)
        admin_id = admin.id

    # 无权限用户被拒绝 404
    _login(json_client, "im-viewer")
    denied_get = json_client.get("/api/v1/im/approval-settings")
    assert denied_get.status_code == 404
    json_client.cookies.clear()

    csrf = _login(json_client, "im-admin")
    initial = json_client.get("/api/v1/im/approval-settings")
    assert initial.status_code == 200
    assert initial.json()["signatureConfigured"] is False
    assert initial.json()["version"] == 0

    # 拒收 *** 掩码输入
    masked_resp = json_client.put(
        "/api/v1/im/approval-settings",
        json={
            "enabled": True,
            "allowedTypes": ["skucost"],
            "channels": ["feishu"],
            "cardTtlMinutes": 1440,
            "currency": "CNY",
            "webOnlyThresholdAmount": "50000",
            "callbackSecrets": {"feishu": "sec***1234"},
            "expectedVersion": 0,
        },
        headers=_headers(csrf, "mask-reject-1"),
    )
    assert masked_resp.status_code == 422

    # 拒收门槛 <= 0
    bad_threshold = json_client.put(
        "/api/v1/im/approval-settings",
        json={
            "enabled": True,
            "allowedTypes": [],
            "channels": ["feishu"],
            "cardTtlMinutes": 1440,
            "currency": "CNY",
            "webOnlyThresholdAmount": "0",
            "expectedVersion": 0,
        },
        headers=_headers(csrf, "bad-thresh-1"),
    )
    assert bad_threshold.status_code == 422

    # 成功保存配置并 AES-256-GCM 加密存储
    feishu_secret = "feishu-real-secret-token-9988"
    saved = _configure_im_settings(
        json_client,
        csrf,
        enabled=True,
        channels=["feishu", "wecom"],
        allowed_types=["skucost"],
        threshold="50000",
        secrets_map={"feishu": feishu_secret, "wecom": "wecom-real-secret-7766"},
        expected_version=0,
    )
    assert saved["version"] == 1
    assert saved["signatureConfigured"] is True
    assert feishu_secret not in json.dumps(saved)
    assert "wecom-real-secret-7766" not in json.dumps(saved)
    assert "***" in saved["maskedCallbackSecrets"]["feishu"]

    # 乐观锁冲突返回 409
    stale_put = json_client.put(
        "/api/v1/im/approval-settings",
        json={
            "enabled": True,
            "allowedTypes": ["skucost"],
            "channels": ["feishu"],
            "cardTtlMinutes": 720,
            "currency": "CNY",
            "webOnlyThresholdAmount": "30000",
            "expectedVersion": 0,
        },
        headers=_headers(csrf, "stale-ver-1"),
    )
    assert stale_put.status_code == 409
    assert stale_put.json()["code"] == "CONFLICT_VERSION"

    # 不传 callbackSecrets 更新时保留原有密钥，且 GET 零回显
    updated = _configure_im_settings(
        json_client,
        csrf,
        enabled=True,
        channels=["feishu", "wecom"],
        allowed_types=["skucost"],
        threshold="60000",
        secrets_map=None,
        expected_version=1,
    )
    assert updated["version"] == 2
    assert updated["signatureConfigured"] is True

    fetched = json_client.get("/api/v1/im/approval-settings")
    assert fetched.status_code == 200
    assert feishu_secret not in json.dumps(fetched.json())
    assert "callbackSecretsCiphertext" not in json.dumps(fetched.json())

    # 数据库密文可解密还原且审计日志无明文泄露
    with Session(engine) as session:
        row = session.scalar(
            select(ImApprovalSetting).where(ImApprovalSetting.setting_key == "default")
        )
        assert row is not None
        assert row.callback_secrets_ciphertext is not None
        assert feishu_secret not in row.callback_secrets_ciphertext
        decrypted = json.loads(
            SecretKeyRing.from_env().decrypt(
                row.callback_secrets_ciphertext, aad=IM_APPROVAL_SETTING_AAD
            )
        )
        assert decrypted["feishu"] == feishu_secret
        audits = list(
            session.scalars(select(AuditLog).where(AuditLog.entity_type == "ImApprovalSetting"))
        )
        assert len(audits) == 2
        for audit_row in audits:
            assert feishu_secret not in json.dumps(audit_row.diff_json)

    # AI / Agent 调用 PUT 被拦截 403
    json_client.cookies.clear()
    app = _app_of(json_client)
    app.dependency_overrides[get_principal] = lambda: Principal(
        user_id=admin_id,
        roles=frozenset({Role.ADMIN.value}),
        actor_type=ActorType.AGENT,
        agent_id="agent-admin",
        on_behalf_of=admin_id,
        channel="mcp",
    )
    try:
        agent_put = json_client.put(
            "/api/v1/im/approval-settings",
            json={
                "enabled": False,
                "allowedTypes": [],
                "channels": [],
                "cardTtlMinutes": 1440,
                "currency": "CNY",
                "webOnlyThresholdAmount": "50000",
                "expectedVersion": 2,
            },
            headers={"Idempotency-Key": "agent-put-1"},
        )
        assert agent_put.status_code == 403
        assert agent_put.json()["code"] == "AI_AUTONOMY_CAPPED"
    finally:
        app.dependency_overrides.pop(get_principal, None)


def test_im_card_preview_threshold_and_web_only(json_client: TestClient) -> None:
    engine = _app_of(json_client).state.database_engine
    with Session(engine) as session, session.begin():
        admin = _seed_user(session, "preview-admin", Role.ADMIN)
        submitter = _seed_user(session, "preview-submitter", Role.OPERATOR)
        approver = _seed_user(session, "preview-approver", Role.FINANCE)
        small_app = _create_pending_approval(
            session, submitter_id=submitter.id, amount_minor=12000 * 10000
        )
        large_app = _create_pending_approval(
            session, submitter_id=submitter.id, amount_minor=85000 * 10000
        )
        small_id, small_hash = str(small_app.id), str(small_app.payload_hash)
        large_id, large_hash = str(large_app.id), str(large_app.payload_hash)
        _ = (admin.id, approver.id)

    csrf = _login(json_client, "preview-admin")
    _configure_im_settings(
        json_client,
        csrf,
        enabled=True,
        channels=["feishu"],
        threshold="50000",
        secrets_map={"feishu": "preview-secret-1234"},
    )
    json_client.cookies.clear()

    _login(json_client, "preview-approver")
    small_prev = json_client.get(
        f"/api/v1/im/approval-cards/{small_id}/preview", params={"channel": "feishu"}
    )
    assert small_prev.status_code == 200, small_prev.text
    small_data = small_prev.json()
    assert small_data["webOnly"] is False
    assert small_data["actionsEnabled"] is True
    assert small_data["contentHash"] == small_hash
    assert len(small_data["card"]["actions"]) == 2

    large_prev = json_client.get(
        f"/api/v1/im/approval-cards/{large_id}/preview", params={"channel": "feishu"}
    )
    assert large_prev.status_code == 200, large_prev.text
    large_data = large_prev.json()
    assert large_data["webOnly"] is True
    assert large_data["actionsEnabled"] is False
    assert large_data["contentHash"] == large_hash
    assert large_data["card"]["actions"] == []


def test_im_callback_five_gates_replay_sod_and_unified_approval(
    json_client: TestClient,
) -> None:
    engine = _app_of(json_client).state.database_engine
    feishu_secret = "feishu-callback-secret-abcdef"
    wecom_secret = "wecom-callback-secret-123456"

    with Session(engine) as session, session.begin():
        admin = _seed_user(session, "cb-admin", Role.ADMIN)
        submitter = _seed_user(session, "cb-submitter", Role.OPERATOR)
        approver = _seed_user(session, "cb-approver", Role.FINANCE)
        no_perm_user = _seed_user(session, "cb-noperm", Role.OPERATOR)
        inactive_approver = _seed_user(session, "cb-inactive", Role.FINANCE, active=False)
        _grant_permission(session, submitter.id, "sku_cost:write")
        _grant_permission(session, approver.id, "integration:read")
        _grant_permission(session, no_perm_user.id, "integration:read")

        app_normal = _create_pending_approval(
            session, submitter_id=submitter.id, amount_minor=15000 * 10000
        )
        app_large = _create_pending_approval(
            session, submitter_id=submitter.id, amount_minor=95000 * 10000
        )
        _seed_user(session, "cb-fin-2", Role.FINANCE)
        app_sod = _create_pending_approval(
            session, submitter_id=approver.id, amount_minor=5000 * 10000
        )

        normal_id = str(app_normal.id)
        normal_hash = str(app_normal.payload_hash)
        normal_target = app_normal.target_id
        large_id = str(app_large.id)
        large_hash = str(app_large.payload_hash)
        sod_id = str(app_sod.id)
        sod_hash = str(app_sod.payload_hash)
        inactive_id = inactive_approver.id
        _ = admin.id

    csrf = _login(json_client, "cb-admin")
    _configure_im_settings(
        json_client,
        csrf,
        enabled=True,
        channels=["feishu", "wecom"],
        allowed_types=["skucost"],
        threshold="50000",
        secrets_map={"feishu": feishu_secret, "wecom": wecom_secret},
    )
    json_client.cookies.clear()

    # 绑定真实用户（无 Cookie 回调时依据 externalUserId 映射）
    _bind_user_via_oauth(json_client, "cb-approver", channel="feishu", external_user_id="ext-fin-1")
    _bind_user_via_oauth(json_client, "cb-noperm", channel="wecom", external_user_id="ext-op-1")
    # 停用用户的历史绑定记录
    with Session(engine) as session, session.begin():
        session.add(
            ImBinding(
                id=uuid4(),
                user_id=inactive_id,
                channel="feishu",
                external_user_id="ext-inactive-1",
                oauth_state=None,
                status="bound",
                bound_at=datetime.now(UTC),
                version=1,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
                provenance_json={},
            )
        )

    now_ts = int(time.time())

    # Gate 1a: 签名无效 -> 403 + SecurityEvent
    bad_sig_payload = _signed_callback_body(
        channel="feishu",
        secret="wrong-secret",
        approval_id=normal_id,
        external_user_id="ext-fin-1",
        decision="approve",
        content_hash=normal_hash,
        nonce="nonce-bad-sig",
        timestamp=now_ts,
    )
    r_bad_sig = json_client.post("/api/v1/im/callbacks/feishu", json=bad_sig_payload)
    assert r_bad_sig.status_code == 403

    # Gate 1b: 时间戳超出 ±300s 窗口 -> 403 + SecurityEvent
    expired_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=normal_id,
        external_user_id="ext-fin-1",
        decision="approve",
        content_hash=normal_hash,
        nonce="nonce-expired",
        timestamp=now_ts - 350,
    )
    r_expired = json_client.post("/api/v1/im/callbacks/feishu", json=expired_payload)
    assert r_expired.status_code == 403

    # Gate 1c: 未启用渠道 (dingtalk) -> 403 + SecurityEvent
    disabled_ch_payload = _signed_callback_body(
        channel="dingtalk",
        secret="any",
        approval_id=normal_id,
        external_user_id="ext-fin-1",
        decision="approve",
        content_hash=normal_hash,
        nonce="nonce-disabled-ch",
        timestamp=now_ts,
    )
    r_disabled_ch = json_client.post("/api/v1/im/callbacks/dingtalk", json=disabled_ch_payload)
    assert r_disabled_ch.status_code == 403

    # Gate 3a: 未绑定 externalUserId -> 403 + SecurityEvent
    unbound_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=normal_id,
        external_user_id="ext-nobody",
        decision="approve",
        content_hash=normal_hash,
        nonce="nonce-unbound",
        timestamp=now_ts,
    )
    r_unbound = json_client.post("/api/v1/im/callbacks/feishu", json=unbound_payload)
    assert r_unbound.status_code == 403

    # Gate 3b: 停用用户绑定 -> 403 + SecurityEvent
    inactive_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=normal_id,
        external_user_id="ext-inactive-1",
        decision="approve",
        content_hash=normal_hash,
        nonce="nonce-inactive-user",
        timestamp=now_ts,
    )
    r_inactive = json_client.post("/api/v1/im/callbacks/feishu", json=inactive_payload)
    assert r_inactive.status_code == 403

    # Gate 4: 超额大额单 -> 403 AMOUNT_LIMIT_EXCEEDED + SecurityEvent
    large_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=large_id,
        external_user_id="ext-fin-1",
        decision="approve",
        content_hash=large_hash,
        nonce="nonce-large",
        timestamp=now_ts,
    )
    r_large = json_client.post("/api/v1/im/callbacks/feishu", json=large_payload)
    assert r_large.status_code == 403
    assert r_large.json()["code"] == "AMOUNT_LIMIT_EXCEEDED"

    # Gate 5: contentHash 篡改 -> 409 PAYLOAD_HASH_MISMATCH + SecurityEvent
    tamper_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=normal_id,
        external_user_id="ext-fin-1",
        decision="approve",
        content_hash="f" * 64,
        nonce="nonce-tamper",
        timestamp=now_ts,
    )
    r_tamper = json_client.post("/api/v1/im/callbacks/feishu", json=tamper_payload)
    assert r_tamper.status_code == 409
    assert r_tamper.json()["code"] == "PAYLOAD_HASH_MISMATCH"

    # Gate 6a: 无 approval:approve 权限用户 -> 404 FORBIDDEN + SecurityEvent
    noperm_payload = _signed_callback_body(
        channel="wecom",
        secret=wecom_secret,
        approval_id=normal_id,
        external_user_id="ext-op-1",
        decision="approve",
        content_hash=normal_hash,
        nonce="nonce-noperm",
        timestamp=now_ts,
    )
    r_noperm = json_client.post("/api/v1/im/callbacks/wecom", json=noperm_payload)
    assert r_noperm.status_code == 404
    assert r_noperm.json()["code"] == "FORBIDDEN"

    # Gate 6b: SoD 自审拦截（提交人用 IM 审批自己提交的单） -> 404 FORBIDDEN + SecurityEvent
    sod_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=sod_id,
        external_user_id="ext-fin-1",
        decision="approve",
        content_hash=sod_hash,
        nonce="nonce-sod",
        timestamp=now_ts,
    )
    r_sod = json_client.post("/api/v1/im/callbacks/feishu", json=sod_payload)
    assert r_sod.status_code == 404
    assert r_sod.json()["code"] == "FORBIDDEN"

    # Gate 6c: 正常签名回调审批通过并触发高风险业务生效 (SkuCost 创建)
    ok_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=normal_id,
        external_user_id="ext-fin-1",
        decision="approve",
        content_hash=normal_hash,
        nonce="nonce-ok-1",
        timestamp=now_ts,
        comment="飞书确认通过",
    )
    r_ok = json_client.post("/api/v1/im/callbacks/feishu", json=ok_payload)
    assert r_ok.status_code == 200, r_ok.text
    ok_data = r_ok.json()
    assert ok_data["replayed"] is False
    assert ok_data["status"] == "approved"
    assert ok_data["applied"] is True
    assert ok_data["channel"] == "feishu"

    # 验证真实业务生效 (SkuCost 写入)、AuditLog channel=feishu、EntityEvent
    with Session(engine) as session:
        approved_row = session.get(Approval, UUID(normal_id))
        assert approved_row is not None
        assert approved_row.state == "approved"
        sku_cost = session.get(SkuCost, UUID(normal_target))
        assert sku_cost is not None
        assert sku_cost.unit_cost == Decimal("15000.0000")

        decide_audit = session.scalar(
            select(AuditLog).where(
                AuditLog.approval_id == UUID(normal_id),
                AuditLog.action == "approval.approve",
            )
        )
        assert decide_audit is not None
        assert decide_audit.channel == "feishu"

        decided_event = session.scalar(
            select(EntityEvent).where(
                EntityEvent.event_type == "approval.decided",
                EntityEvent.entity_id == normal_target,
            )
        )
        assert decided_event is not None

        assert verify_security_chain(session) is True
        sec_events = list(session.scalars(select(SecurityEvent).order_by(SecurityEvent.seq)))
        reasons = [ev.detail_json["reason"] for ev in sec_events if ev.detail_json]
        assert "invalid_signature" in reasons
        assert "timestamp_expired" in reasons
        assert "channel_not_enabled" in reasons
        assert "im_binding_not_found" in reasons
        assert "bound_user_inactive" in reasons
        assert "web_only_threshold_exceeded" in reasons
        assert "payload_hash_mismatch" in reasons
        assert "missing_approval_permission" in reasons

    # Gate 2: 重放同一 (channel, nonce) 返回首次结果且绝不再次调用 ApprovalGatewayImpl.decide
    with patch.object(
        ApprovalGatewayImpl,
        "decide",
        side_effect=AssertionError("重放回调绝不能再次调用 ApprovalGatewayImpl.decide"),
    ):
        r_replay = json_client.post("/api/v1/im/callbacks/feishu", json=ok_payload)
        assert r_replay.status_code == 200, r_replay.text
        replay_data = r_replay.json()
        assert replay_data["replayed"] is True
        assert replay_data["approvalId"] == normal_id
        assert replay_data["status"] == "approved"

    # 同 nonce 篡改 decision 抛出 409 IDEMPOTENCY_REPLAY_MISMATCH
    conflict_replay_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=normal_id,
        external_user_id="ext-fin-1",
        decision="reject",
        content_hash=normal_hash,
        nonce="nonce-ok-1",
        timestamp=now_ts,
    )
    r_conflict_replay = json_client.post(
        "/api/v1/im/callbacks/feishu", json=conflict_replay_payload
    )
    assert r_conflict_replay.status_code == 409
    assert r_conflict_replay.json()["code"] == "IDEMPOTENCY_REPLAY_MISMATCH"

    with Session(engine) as session:
        replay_rows = list(
            session.scalars(
                select(ImCallbackReplay).where(
                    ImCallbackReplay.channel == "feishu",
                    ImCallbackReplay.nonce == "nonce-ok-1",
                )
            )
        )
        assert len(replay_rows) == 1
        assert verify_security_chain(session) is True
