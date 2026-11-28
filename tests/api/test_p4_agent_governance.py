"""P4-01a 智能体治理与模型设置 15 接口完整集成与安全测试."""

# ruff: noqa: RUF003

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import DEFAULT_MODEL_CONFIG_AAD, SecretKeyRing
from crosserp.agent.guard import DelegationManager
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.agent_governance import (
    get_agent_autonomy_policies_route,
    get_agent_definition_by_id_route,
    get_agent_definitions_route,
    get_agent_delegations_route,
    get_agent_mode_route,
    get_agent_model_config_route,
    get_agent_scope_narrowing_route,
    patch_agent_autonomy_policy_route,
    patch_agent_definition_by_id_route,
    post_agent_definitions_route,
    post_agent_model_config_test_route,
    put_agent_definition_tools_route,
    put_agent_mode_route,
    put_agent_model_config_route,
    put_agent_scope_narrowing_route,
)
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentDefinitionRecord,
    AgentStoreScope,
    AgentWarehouseScope,
    AuditLog,
    AutonomyPolicyRecord,
    ModelConfigRecord,
    Store,
    Warehouse,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from tests.agent.fake_openai_sse import FakeOpenAISSE

_TEST_PASSWORD = "Gov-test-password-123"


def _login(client: TestClient, username: str, password: str = _TEST_PASSWORD) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(client.cookies["crosserp_csrf"])


def _headers(csrf: str, key: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Idempotency-Key": key}


def _seed_user(session: Session, username: str, *roles: Role) -> UUID:
    user = create_user(
        session,
        username=username,
        password=_TEST_PASSWORD,
        roles=roles,
    )
    return user.id


def _seed_store(session: Session, name: str) -> Store:
    row = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name=name,
        currency="USD",
        legal_entity="主体A",
    )
    session.add(row)
    session.flush()
    return row


def _seed_warehouse(session: Session, name: str) -> Warehouse:
    now = datetime(2026, 11, 20, 8, 0, tzinfo=UTC)
    row = Warehouse(
        id=uuid4(),
        name=name,
        kind="fba",
        country="US",
        owner=None,
        status="active",
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def test_agent_governance_openapi_metadata_alignment(json_client: TestClient) -> None:
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    paths = spec["paths"]

    expected = [
        (
            get_agent_mode_route,
            "/api/v1/agent/mode",
            "get",
            "AgentMode",
            "AgentMode.list",
            "authenticated",
            "none",
            "none",
        ),
        (
            put_agent_mode_route,
            "/api/v1/agent/mode",
            "put",
            "AgentMode",
            "AgentMode.update",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
        (
            get_agent_model_config_route,
            "/api/v1/agent/model-config",
            "get",
            "ModelConfig",
            "ModelConfig.list",
            "agent_tool:read",
            "none",
            "none",
        ),
        (
            put_agent_model_config_route,
            "/api/v1/agent/model-config",
            "put",
            "ModelConfig",
            "ModelConfig.update",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
        (
            post_agent_model_config_test_route,
            "/api/v1/agent/model-config/test",
            "post",
            "ModelConfig",
            "ModelConfig.test",
            "agent_tool:write",
            "low",
            "dispatcher",
        ),
        (
            get_agent_delegations_route,
            "/api/v1/agent/delegations",
            "get",
            "Delegation",
            "Delegation.list",
            "audit_log:read",
            "none",
            "none",
        ),
        (
            get_agent_autonomy_policies_route,
            "/api/v1/agent/autonomy-policies",
            "get",
            "AutonomyPolicy",
            "AutonomyPolicy.list",
            "agent_tool:read",
            "none",
            "none",
        ),
        (
            patch_agent_autonomy_policy_route,
            "/api/v1/agent/autonomy-policies/{id}",
            "patch",
            "AutonomyPolicy",
            "AutonomyPolicy.update",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
        (
            get_agent_scope_narrowing_route,
            "/api/v1/agent/scope-narrowing",
            "get",
            "ScopeNarrowing",
            "ScopeNarrowing.list",
            "agent_tool:read",
            "none",
            "none",
        ),
        (
            put_agent_scope_narrowing_route,
            "/api/v1/agent/scope-narrowing",
            "put",
            "ScopeNarrowing",
            "ScopeNarrowing.update",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
        (
            get_agent_definitions_route,
            "/api/v1/agent/definitions",
            "get",
            "AgentDefinition",
            "AgentDefinition.list",
            "agent_tool:read",
            "none",
            "none",
        ),
        (
            post_agent_definitions_route,
            "/api/v1/agent/definitions",
            "post",
            "AgentDefinition",
            "AgentDefinition.create",
            "agent_tool:create",
            "critical",
            "dispatcher",
        ),
        (
            get_agent_definition_by_id_route,
            "/api/v1/agent/definitions/{id}",
            "get",
            "AgentDefinition",
            "AgentDefinition.get",
            "agent_tool:read",
            "none",
            "none",
        ),
        (
            patch_agent_definition_by_id_route,
            "/api/v1/agent/definitions/{id}",
            "patch",
            "AgentDefinition",
            "AgentDefinition.update",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
        (
            put_agent_definition_tools_route,
            "/api/v1/agent/definitions/{id}/tools",
            "put",
            "AgentDefinition",
            "AgentDefinition.set_tools",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
    ]

    generated = json_client.app.openapi()["paths"]
    for fn, path, method, entity, action, permission, risk_tier, idempotency in expected:
        meta = ENDPOINT_METADATA[fn]
        assert meta.entity == entity
        assert meta.action == action
        assert meta.permission == permission
        assert meta.risk_tier == risk_tier
        assert meta.idempotency == idempotency

        draft_x = paths[path][method]["x-crosserp"]
        assert draft_x["entity"] == entity
        assert draft_x["action"] == action
        assert draft_x["permission"] == permission
        assert draft_x["riskTier"] == risk_tier

        gen_x = generated[path][method]["x-crosserp"]
        assert gen_x["entity"] == entity
        assert gen_x["action"] == action
        assert gen_x["permission"] == permission
        assert gen_x["riskTier"] == risk_tier


def test_auth_permissions_and_csrf_guards(json_client: TestClient, api_engine: Any) -> None:
    fake_id = str(uuid4())
    # 1) 未登录全部 401
    calls = [
        ("GET", "/api/v1/agent/mode", None),
        ("PUT", "/api/v1/agent/mode", {"mode": "degraded"}),
        ("GET", "/api/v1/agent/model-config", None),
        ("PUT", "/api/v1/agent/model-config", {"baseUrl": "offline://x", "model": "m1"}),
        ("POST", "/api/v1/agent/model-config/test", {}),
        ("GET", "/api/v1/agent/delegations", None),
        ("GET", "/api/v1/agent/autonomy-policies", None),
        ("PATCH", f"/api/v1/agent/autonomy-policies/{fake_id}", {"configuredLevel": "L1"}),
        ("GET", "/api/v1/agent/scope-narrowing", None),
        ("PUT", "/api/v1/agent/scope-narrowing", {"agentId": "a1"}),
        ("GET", "/api/v1/agent/definitions", None),
        ("POST", "/api/v1/agent/definitions", {"code": "a1", "name": "A1"}),
        ("GET", f"/api/v1/agent/definitions/{fake_id}", None),
        ("PATCH", f"/api/v1/agent/definitions/{fake_id}", {"name": "A2"}),
        ("PUT", f"/api/v1/agent/definitions/{fake_id}/tools", {"toolIds": []}),
    ]
    for method, url, payload in calls:
        resp = json_client.request(method, url, json=payload)
        assert resp.status_code == 401, f"{method} {url} => {resp.status_code} {resp.text}"
        assert resp.json()["code"] == "AUTH_REQUIRED"

    # 2) viewer 仅有 agent_tool:read（无写权、无 audit_log:read），校验权限边界
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "gov-viewer", Role.VIEWER)
    csrf = _login(json_client, "gov-viewer")

    assert json_client.get("/api/v1/agent/mode").status_code == 200
    assert json_client.get("/api/v1/agent/model-config").status_code == 200
    assert json_client.get("/api/v1/agent/autonomy-policies").status_code == 200
    assert json_client.get("/api/v1/agent/scope-narrowing").status_code == 200
    assert json_client.get("/api/v1/agent/definitions").status_code == 200

    del_resp = json_client.get("/api/v1/agent/delegations")
    assert del_resp.status_code == 404

    # 3) Cookie 会话缺 CSRF 头 -> 403 CSRF_INVALID
    no_csrf = json_client.put("/api/v1/agent/mode", json={"mode": "degraded"})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["code"] == "CSRF_INVALID"

    # 4) viewer 带 CSRF 调写接口 -> 404 无权
    denied_write = json_client.put(
        "/api/v1/agent/mode",
        json={"mode": "degraded"},
        headers=_headers(csrf, "viewer-deny-1"),
    )
    assert denied_write.status_code == 404


def test_agent_mode_switch_revokes_delegations_and_blocks_agent_restore(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        admin_id = _seed_user(session, "gov-admin-mode", Role.ADMIN)
        from crosserp.db.schema import AppUser

        user_row = session.get(AppUser, admin_id)
        assert user_row is not None
        dlg = DelegationManager.issue_or_renew(
            session,
            user=user_row,
            session_id="sess-mode-1",
            thread_id="thread-mode-1",
            run_id="run-mode-1",
            scopes=["agent_tool:read"],
            max_autonomy="L2",
            ttl_minutes=60,
        )
        dlg_id = dlg.id

    csrf = _login(json_client, "gov-admin-mode")

    # 初始模式为 normal
    r_init = json_client.get("/api/v1/agent/mode")
    assert r_init.status_code == 200
    assert r_init.json()["mode"] == "normal"

    # 管理员设为 off -> 立即撤销全部 active Delegation
    r_off = json_client.put(
        "/api/v1/agent/mode",
        json={"mode": "off", "reason": "安全演练"},
        headers=_headers(csrf, "mode-off-1"),
    )
    assert r_off.status_code == 200, r_off.text
    off_body = r_off.json()
    assert off_body["status"] == "off"
    assert off_body["auditLogId"] is not None
    assert off_body["revokedDelegations"] >= 1

    # 校验 GET /agent/delegations 与数据库状态一致
    r_dlg = json_client.get("/api/v1/agent/delegations")
    assert r_dlg.status_code == 200
    items = r_dlg.json()["items"]
    matched = [item for item in items if item["delegationId"] == str(dlg_id)]
    assert len(matched) == 1
    assert matched[0]["status"] == "revoked"
    assert matched[0]["revokeReason"] == "ai_off"

    # 模拟 Agent 尝试恢复 normal -> 必须返回 403 AI_AUTONOMY_CAPPED
    app = json_client.app
    agent_principal = Principal(
        user_id=admin_id,
        roles=frozenset({Role.ADMIN.value}),
        session_id="sess-agent",
        actor_type=ActorType.AGENT,
        agent_id="agent-governor",
        on_behalf_of=admin_id,
        delegation_id=str(dlg_id),
        run_id="run-1",
        is_subagent=False,
        channel="agent",
    )
    app.dependency_overrides[get_principal] = lambda: agent_principal
    try:
        r_agent_restore = json_client.put(
            "/api/v1/agent/mode",
            json={"mode": "normal"},
            headers=_headers(csrf, "mode-agent-restore"),
        )
        assert r_agent_restore.status_code == 403, r_agent_restore.text
        assert r_agent_restore.json()["code"] == "AI_AUTONOMY_CAPPED"

        # ai_mode=off 时 Agent 调用低风险写接口 -> 409 AI_MODE_OFF
        r_agent_test = json_client.post(
            "/api/v1/agent/model-config/test",
            json={},
            headers=_headers(csrf, "mode-off-agent-test"),
        )
        assert r_agent_test.status_code == 409, r_agent_test.text
        assert r_agent_test.json()["code"] == "AI_MODE_OFF"
    finally:
        app.dependency_overrides.clear()

    # 真人可成功恢复 normal
    r_restore = json_client.put(
        "/api/v1/agent/mode",
        json={"mode": "normal", "reason": "演练结束"},
        headers=_headers(csrf, "mode-restore-1"),
    )
    assert r_restore.status_code == 200
    assert json_client.get("/api/v1/agent/mode").json()["mode"] == "normal"


def test_model_config_aead_zero_echo_and_fake_sse_test(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "gov-admin-model", Role.ADMIN)
    csrf = _login(json_client, "gov-admin-model")

    # 1) 空库返回安全默认值
    r_default = json_client.get("/api/v1/agent/model-config")
    assert r_default.status_code == 200
    d_body = r_default.json()
    assert d_body["baseUrl"] == "offline://deterministic"
    assert d_body["model"] == "deterministic-worker-v1"
    assert d_body["hasApiKey"] is False
    assert d_body["revision"] == 0
    assert d_body["temperature"] is None

    # 离线模式自检
    r_offline_test = json_client.post(
        "/api/v1/agent/model-config/test",
        json={},
        headers=_headers(csrf, "mc-test-offline"),
    )
    assert r_offline_test.status_code == 200
    assert r_offline_test.json()["ok"] is True

    # 2) 拒绝脱敏掩码写入
    for idx, bad_key in enumerate(("****", "sk-****1234", "sk-•••1234", "   ")):
        r_bad = json_client.put(
            "/api/v1/agent/model-config",
            json={
                "baseUrl": "https://api.example.com/v1",
                "model": "gpt-4o-mini",
                "apiKey": bad_key,
            },
            headers=_headers(csrf, f"mc-bad-{idx}"),
        )
        assert r_bad.status_code == 422, r_bad.text
        assert r_bad.json()["code"] == "VALIDATION_FAILED"

    # 3) 写入真实密钥 + temperature (Decimal JSON number)
    raw_secret = "sk-live-super-secret-value-987654"
    with FakeOpenAISSE(reply_text="连接测试正常") as fake_sse:
        r_put = json_client.put(
            "/api/v1/agent/model-config",
            json={
                "baseUrl": fake_sse.base_url,
                "model": "gpt-4o-mini",
                "apiKey": raw_secret,
                "temperature": 0.7,
                "maxTokens": 2048,
                "expectedRevision": 0,
            },
            headers=_headers(csrf, "mc-put-1"),
        )
        assert r_put.status_code == 200, r_put.text
        assert raw_secret not in r_put.text
        put_data = r_put.json()
        assert put_data["baseUrl"] == fake_sse.base_url
        assert put_data["model"] == "gpt-4o-mini"
        assert put_data["hasApiKey"] is True
        assert put_data["maskedApiKey"] == "sk-****7654"
        assert put_data["revision"] == 1
        assert put_data["maxTokens"] == 2048
        assert put_data["temperature"] == 0.7
        assert type(put_data["temperature"]) is float  # JSON number 类型断言

        # 校验 GET 零回显
        r_get = json_client.get("/api/v1/agent/model-config")
        assert r_get.status_code == 200
        assert raw_secret not in r_get.text
        assert "apiKey" not in r_get.json()
        assert "apiKeyCiphertext" not in r_get.json()

        # 校验数据库 AEAD 密文与审计日志彻底脱敏
        with Session(api_engine) as session:
            cfg = session.scalar(
                select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
            )
            assert cfg is not None
            assert cfg.api_key_ciphertext is not None
            assert raw_secret not in cfg.api_key_ciphertext
            decrypted = SecretKeyRing.from_env().decrypt(
                cfg.api_key_ciphertext, aad=DEFAULT_MODEL_CONFIG_AAD
            )
            assert decrypted == raw_secret

            audit_rows = list(
                session.scalars(select(AuditLog).where(AuditLog.action == "ModelConfig.update"))
            )
            assert len(audit_rows) >= 1
            for audit_row in audit_rows:
                serialized = json.dumps(audit_row.diff_json, ensure_ascii=False)
                assert raw_secret not in serialized
                assert cfg.api_key_ciphertext not in serialized

        # 4) 调用 POST /agent/model-config/test 探测 FakeOpenAISSE
        r_test = json_client.post(
            "/api/v1/agent/model-config/test",
            json={"reason": "连通性探活"},
            headers=_headers(csrf, "mc-test-sse"),
        )
        assert r_test.status_code == 200, r_test.text
        t_data = r_test.json()
        assert t_data["status"] == "succeeded"
        assert t_data["ok"] is True
        assert t_data["auditLogId"] is not None
        assert len(fake_sse.received_requests) == 1
        assert fake_sse.received_requests[0]["model"] == "gpt-4o-mini"

    # FakeOpenAISSE 关闭后再测 -> 失败但不抛 500，且记录 lastTestOk=False
    r_test_fail = json_client.post(
        "/api/v1/agent/model-config/test",
        json={},
        headers=_headers(csrf, "mc-test-sse-fail"),
    )
    assert r_test_fail.status_code == 200
    assert r_test_fail.json()["status"] == "failed"
    assert r_test_fail.json()["ok"] is False

    r_after_fail = json_client.get("/api/v1/agent/model-config")
    assert r_after_fail.json()["lastTestOk"] is False
    assert r_after_fail.json()["lastTestAt"] is not None

    # 5) 留空 apiKey 更新 model 保留原密文；传错 expectedRevision 返回 409
    r_conflict = json_client.put(
        "/api/v1/agent/model-config",
        json={
            "baseUrl": "offline://deterministic",
            "model": "v2",
            "expectedRevision": 99,
        },
        headers=_headers(csrf, "mc-put-conflict"),
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == "CONFLICT_VERSION"

    r_keep = json_client.put(
        "/api/v1/agent/model-config",
        json={
            "baseUrl": "offline://deterministic",
            "model": "deterministic-worker-v2",
            "apiKey": "",
            "expectedRevision": 1,
        },
        headers=_headers(csrf, "mc-put-keep"),
    )
    assert r_keep.status_code == 200
    assert r_keep.json()["revision"] == 2
    assert r_keep.json()["hasApiKey"] is True
    with Session(api_engine) as session:
        cfg2 = session.scalar(
            select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
        )
        assert cfg2 is not None and cfg2.api_key_ciphertext is not None
        assert (
            SecretKeyRing.from_env().decrypt(cfg2.api_key_ciphertext, aad=DEFAULT_MODEL_CONFIG_AAD)
            == raw_secret
        )


def test_autonomy_policies_hard_cap_and_update(json_client: TestClient, api_engine: Any) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "gov-admin-policy", Role.ADMIN)
    csrf = _login(json_client, "gov-admin-policy")

    # 空库返回默认策略列表
    r_list = json_client.get("/api/v1/agent/autonomy-policies")
    assert r_list.status_code == 200
    items = r_list.json()["items"]
    assert len(items) >= 3
    draft_policy = next(i for i in items if i["actionPattern"] == "finance.draft_voucher")
    assert draft_policy["hardCapLevel"] == "L2"

    # 尝试超越硬上限 (L3 > L2) -> 422 VALIDATION_FAILED
    r_exceed = json_client.patch(
        f"/api/v1/agent/autonomy-policies/{draft_policy['id']}",
        json={"configuredLevel": "L3"},
        headers=_headers(csrf, "ap-exceed-1"),
    )
    assert r_exceed.status_code == 422, r_exceed.text
    assert r_exceed.json()["code"] == "VALIDATION_FAILED"

    # 收窄为 L1 -> 成功
    r_ok = json_client.patch(
        f"/api/v1/agent/autonomy-policies/{draft_policy['id']}",
        json={"configuredLevel": "L1", "requiresHumanConfirm": True, "expectedVersion": 1},
        headers=_headers(csrf, "ap-narrow-1"),
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["configuredLevel"] == "L1"
    assert r_ok.json()["version"] == 2

    with Session(api_engine) as session:
        row = session.get(AutonomyPolicyRecord, UUID(draft_policy["id"]))
        assert row is not None
        assert row.configured_level == "L1"
        assert row.version == 2


def test_scope_narrowing_replace_and_existence_check(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "gov-admin-scope", Role.ADMIN)
        store_1 = _seed_store(session, "GovStore1")
        store_2 = _seed_store(session, "GovStore2")
        wh_1 = _seed_warehouse(session, "GovWh1")
        store_1_id, store_2_id, wh_1_id = store_1.id, store_2.id, wh_1.id

    csrf = _login(json_client, "gov-admin-scope")

    # 不存在的 storeId / warehouseId -> 404
    r_missing_store = json_client.put(
        "/api/v1/agent/scope-narrowing",
        json={"agentId": "ops-agent", "storeIds": [str(uuid4())], "warehouseIds": []},
        headers=_headers(csrf, "sn-bad-store"),
    )
    assert r_missing_store.status_code == 404

    r_missing_wh = json_client.put(
        "/api/v1/agent/scope-narrowing",
        json={"agentId": "ops-agent", "storeIds": [], "warehouseIds": [str(uuid4())]},
        headers=_headers(csrf, "sn-bad-wh"),
    )
    assert r_missing_wh.status_code == 404

    # 写入有效范围
    r_put_1 = json_client.put(
        "/api/v1/agent/scope-narrowing",
        json={
            "agentId": "ops-agent",
            "storeIds": [str(store_1_id), str(store_2_id)],
            "warehouseIds": [str(wh_1_id)],
        },
        headers=_headers(csrf, "sn-put-1"),
    )
    assert r_put_1.status_code == 200, r_put_1.text
    assert r_put_1.json()["storeIds"] == [str(store_1_id), str(store_2_id)]

    # 替换覆盖旧行
    r_put_2 = json_client.put(
        "/api/v1/agent/scope-narrowing",
        json={
            "agentId": "ops-agent",
            "storeIds": [str(store_2_id)],
            "warehouseIds": [],
        },
        headers=_headers(csrf, "sn-put-2"),
    )
    assert r_put_2.status_code == 200

    r_get = json_client.get("/api/v1/agent/scope-narrowing", params={"agentId": "ops-agent"})
    assert r_get.status_code == 200
    items = r_get.json()["items"]
    assert len(items) == 1
    assert items[0]["storeIds"] == [str(store_2_id)]
    assert items[0]["warehouseIds"] == []

    with Session(api_engine) as session:
        stores = list(
            session.scalars(
                select(AgentStoreScope.store_id).where(AgentStoreScope.agent_id == "ops-agent")
            )
        )
        whs = list(
            session.scalars(
                select(AgentWarehouseScope.warehouse_id).where(
                    AgentWarehouseScope.agent_id == "ops-agent"
                )
            )
        )
        assert stores == [store_2_id]
        assert whs == []


def test_agent_definitions_crud_tool_validator_and_idempotency(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "gov-admin-def", Role.ADMIN)
    csrf = _login(json_client, "gov-admin-def")

    # roleKind 非 general-purpose -> 422
    r_bad_role = json_client.post(
        "/api/v1/agent/definitions",
        json={"code": "bad-role", "name": "坏角色", "roleKind": "root-shell"},
        headers=_headers(csrf, "def-bad-role"),
    )
    assert r_bad_role.status_code == 422

    # 违禁工具名经 ToolRegistryValidator 拦截 -> 422
    r_bad_tool = json_client.post(
        "/api/v1/agent/definitions",
        json={
            "code": "bad-tool",
            "name": "违禁工具",
            "roleKind": "general-purpose",
            "toolIds": ["bash_runner"],
        },
        headers=_headers(csrf, "def-bad-tool"),
    )
    assert r_bad_tool.status_code == 422

    # 合法创建返回 201
    key_iter = itertools.count(1)
    create_key = f"def-create-{next(key_iter)}"
    create_payload = {
        "code": "fin-analyst",
        "name": "财务分析助手",
        "roleKind": "general-purpose",
        "description": "只读利润与对账异常分析",
        "toolIds": ["crosserp_query", "crosserp_describe"],
        "maxAutonomy": "L1",
    }
    r_create = json_client.post(
        "/api/v1/agent/definitions",
        json=create_payload,
        headers=_headers(csrf, create_key),
    )
    assert r_create.status_code == 201, r_create.text
    created = r_create.json()
    def_id = created["id"]
    assert created["status"] == "created"
    assert created["version"] == 1
    assert created["auditLogId"] is not None

    # 幂等重放
    r_replay = json_client.post(
        "/api/v1/agent/definitions",
        json=create_payload,
        headers=_headers(csrf, create_key),
    )
    assert r_replay.status_code == 201
    assert r_replay.json()["id"] == def_id

    # 同 key 不同载荷 -> 409 IDEMPOTENCY_CONFLICT
    r_idem_conflict = json_client.post(
        "/api/v1/agent/definitions",
        json={**create_payload, "name": "改名"},
        headers=_headers(csrf, create_key),
    )
    assert r_idem_conflict.status_code == 409
    assert r_idem_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 列表与详情查询
    r_list = json_client.get("/api/v1/agent/definitions", params={"q": "fin-analyst"})
    assert r_list.status_code == 200
    assert r_list.json()["total"] == 1

    r_get = json_client.get(f"/api/v1/agent/definitions/{def_id}")
    assert r_get.status_code == 200
    assert r_get.json()["code"] == "fin-analyst"

    # PATCH 更新
    r_patch = json_client.patch(
        f"/api/v1/agent/definitions/{def_id}",
        json={"name": "财务分析专家", "expectedVersion": 1},
        headers=_headers(csrf, "def-patch-1"),
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["version"] == 2

    # PUT /tools 违禁拦截 + 合法设置
    r_tools_bad = json_client.put(
        f"/api/v1/agent/definitions/{def_id}/tools",
        json={"toolIds": ["exec_cmd"], "expectedVersion": 2},
        headers=_headers(csrf, "def-tools-bad"),
    )
    assert r_tools_bad.status_code == 422

    r_tools_ok = json_client.put(
        f"/api/v1/agent/definitions/{def_id}/tools",
        json={"toolIds": ["crosserp_query"], "expectedVersion": 2},
        headers=_headers(csrf, "def-tools-ok"),
    )
    assert r_tools_ok.status_code == 200
    assert r_tools_ok.json()["version"] == 3
    assert r_tools_ok.json()["toolIds"] == ["crosserp_query"]

    with Session(api_engine) as session:
        row = session.get(AgentDefinitionRecord, UUID(def_id))
        assert row is not None
        assert row.name == "财务分析专家"
        assert row.tool_ids_json == ["crosserp_query"]
        assert row.version == 3
