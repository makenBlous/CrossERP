"""P4-01b 智能体工具注册表与外部 MCP 服务器 8 接口集成与安全测试."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import SecretKeyRing
from crosserp.agent.guard import ToolRegistryValidator, set_ai_mode
from crosserp.agent.tools_registry_service import MCP_SERVER_SECRET_AAD
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.agent_tools_mcp import (
    get_agent_mcp_servers,
    get_agent_tool_detail,
    get_agent_tools,
    patch_agent_tool,
    post_agent_mcp_server_import,
    post_agent_mcp_servers,
    post_agent_tool_test,
    post_agent_tools,
)
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import AgentToolReg, AuditLog, McpServerRecord
from crosserp.platform.principal import ActorType, Principal, get_principal


def _login(client: TestClient, username: str, password: str) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(client.cookies["crosserp_csrf"])


def _headers(csrf: str, key: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Idempotency-Key": key}


def _seed_user(session: Session, username: str, *roles: Role) -> UUID:
    user = create_user(
        session,
        username=username,
        password="Agent-tools-password-123",
        roles=roles,
    )
    return user.id


def test_agent_tools_mcp_openapi_metadata_alignment() -> None:
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    paths = spec["paths"]

    expected = [
        (
            get_agent_tools,
            "/api/v1/agent/tools",
            "get",
            "AgentTool",
            "AgentTool.list",
            "agent_tool:read",
            "none",
            "none",
        ),
        (
            post_agent_tools,
            "/api/v1/agent/tools",
            "post",
            "AgentTool",
            "AgentTool.create",
            "agent_tool:create",
            "critical",
            "dispatcher",
        ),
        (
            get_agent_tool_detail,
            "/api/v1/agent/tools/{id}",
            "get",
            "AgentTool",
            "AgentTool.get",
            "agent_tool:read",
            "none",
            "none",
        ),
        (
            patch_agent_tool,
            "/api/v1/agent/tools/{id}",
            "patch",
            "AgentTool",
            "AgentTool.update",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
        (
            post_agent_tool_test,
            "/api/v1/agent/tools/{id}/test",
            "post",
            "AgentTool",
            "AgentTool.test",
            "agent_tool:write",
            "low",
            "dispatcher",
        ),
        (
            get_agent_mcp_servers,
            "/api/v1/agent/mcp-servers",
            "get",
            "McpServer",
            "McpServer.list",
            "agent_tool:read",
            "none",
            "none",
        ),
        (
            post_agent_mcp_servers,
            "/api/v1/agent/mcp-servers",
            "post",
            "McpServer",
            "McpServer.create",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
        (
            post_agent_mcp_server_import,
            "/api/v1/agent/mcp-servers/{id}/import",
            "post",
            "McpServer",
            "McpServer.import",
            "agent_tool:write",
            "critical",
            "dispatcher",
        ),
    ]
    for fn, path, method, entity, action, permission, risk_tier, idem in expected:
        meta = ENDPOINT_METADATA[fn]
        draft_x = paths[path][method]["x-crosserp"]
        assert meta.entity == entity == draft_x["entity"]
        assert meta.action == action == draft_x["action"]
        assert meta.permission == permission == draft_x["permission"]
        assert meta.risk_tier == risk_tier == draft_x["riskTier"]
        assert meta.idempotency == idem


def test_agent_tools_mcp_auth_401_and_permission_404_matrix(
    json_client: TestClient, api_engine: Any
) -> None:
    tid = uuid4()
    # 1. 未登录全部 401
    assert json_client.get("/api/v1/agent/tools").status_code == 401
    assert (
        json_client.post(
            "/api/v1/agent/tools",
            json={"name": "unauth_tool", "kind": "http", "sideEffect": "none"},
        ).status_code
        == 401
    )
    assert json_client.get(f"/api/v1/agent/tools/{tid}").status_code == 401
    assert (
        json_client.patch(f"/api/v1/agent/tools/{tid}", json={"enabled": False}).status_code == 401
    )
    assert json_client.post(f"/api/v1/agent/tools/{tid}/test", json={}).status_code == 401
    assert json_client.get("/api/v1/agent/mcp-servers").status_code == 401
    assert (
        json_client.post(
            "/api/v1/agent/mcp-servers",
            json={
                "name": "unauth_mcp",
                "transport": "http",
                "endpointUrl": "https://example.test/mcp",
            },
        ).status_code
        == 401
    )
    assert json_client.post(f"/api/v1/agent/mcp-servers/{tid}/import", json={}).status_code == 401

    # 2. 无权限用户全部 404 隐匿
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "tool-nobody")

    csrf = _login(json_client, "tool-nobody", "Agent-tools-password-123")
    assert json_client.get("/api/v1/agent/tools").status_code == 404
    assert (
        json_client.post(
            "/api/v1/agent/tools",
            json={"name": "nobody_tool", "kind": "http", "sideEffect": "none"},
            headers=_headers(csrf, "nobody-tool-create"),
        ).status_code
        == 404
    )
    assert json_client.get("/api/v1/agent/tools/crosserp_describe").status_code == 404
    assert (
        json_client.patch(
            "/api/v1/agent/tools/crosserp_describe",
            json={"enabled": False},
            headers=_headers(csrf, "nobody-tool-patch"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            "/api/v1/agent/tools/crosserp_describe/test",
            json={},
            headers=_headers(csrf, "nobody-tool-test"),
        ).status_code
        == 404
    )
    assert json_client.get("/api/v1/agent/mcp-servers").status_code == 404
    assert (
        json_client.post(
            "/api/v1/agent/mcp-servers",
            json={
                "name": "nobody_mcp",
                "transport": "http",
                "endpointUrl": "https://example.test/mcp",
            },
            headers=_headers(csrf, "nobody-mcp-create"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            f"/api/v1/agent/mcp-servers/{tid}/import",
            json={},
            headers=_headers(csrf, "nobody-mcp-import"),
        ).status_code
        == 404
    )


def test_viewer_readonly_and_csrf_required(json_client: TestClient, api_engine: Any) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "tool-viewer", Role.VIEWER)
        _seed_user(session, "tool-admin", Role.ADMIN)

    viewer_csrf = _login(json_client, "tool-viewer", "Agent-tools-password-123")
    assert json_client.get("/api/v1/agent/tools").status_code == 200
    assert json_client.get("/api/v1/agent/tools/crosserp_execute").status_code == 200
    assert json_client.get("/api/v1/agent/mcp-servers").status_code == 200
    assert (
        json_client.post(
            "/api/v1/agent/tools",
            json={"name": "viewer_tool", "kind": "http", "sideEffect": "none"},
            headers=_headers(viewer_csrf, "viewer-create"),
        ).status_code
        == 404
    )

    _login(json_client, "tool-admin", "Agent-tools-password-123")
    no_csrf_resp = json_client.post(
        "/api/v1/agent/tools",
        json={"name": "missing_csrf_tool", "kind": "http", "sideEffect": "none"},
    )
    assert no_csrf_resp.status_code == 403


def test_list_builtin_tools_and_validator_word_boundary(
    json_client: TestClient, api_engine: Any
) -> None:
    ToolRegistryValidator.validate_tool(
        name="crosserp_execute",
        kind="erp",
        execution_mode="in_process",
        side_effect="propose",
        subagent_type="general-purpose",
    )

    with Session(api_engine) as session, session.begin():
        _seed_user(session, "builtin-admin", Role.ADMIN)

    _login(json_client, "builtin-admin", "Agent-tools-password-123")
    resp = json_client.get("/api/v1/agent/tools")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["total"] >= 5
    names = {item["name"]: item for item in payload["items"]}
    expected_builtins = {
        "crosserp_describe",
        "crosserp_query",
        "crosserp_dry_run",
        "crosserp_execute",
        "crosserp_lineage",
    }
    assert expected_builtins.issubset(names.keys())
    for b_name in expected_builtins:
        item = names[b_name]
        assert item["executionMode"] == "in_process"
        assert item["builtin"] is True
        assert "secret_ciphertext" not in item
        assert "secret" not in item

    exec_id = names["crosserp_execute"]["id"]
    detail_resp = json_client.get(f"/api/v1/agent/tools/{exec_id}")
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["name"] == "crosserp_execute"
    assert detail["configRef"] == "builtin://crosserp_execute"
    assert "secret_ciphertext" not in detail


def test_create_patch_test_tool_security_and_no_secret_echo(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "sec-admin", Role.ADMIN)

    csrf = _login(json_client, "sec-admin", "Agent-tools-password-123")

    # 1. 危险名称全部拦截 422
    for bad_name in (
        "bash_runner",
        "runShell",
        "exec_cmd",
        "subprocess_call",
        "sandbox_eval",
        "filesystem_read",
        "docker_cli",
        "code_exec",
    ):
        bad_resp = json_client.post(
            "/api/v1/agent/tools",
            json={"name": bad_name, "kind": "http", "sideEffect": "none"},
            headers=_headers(csrf, f"bad-{bad_name}"),
        )
        assert bad_resp.status_code == 422, f"{bad_name} expected 422, got {bad_resp.status_code}"

    # 2. 非 in_process 执行模式拦截 422
    for bad_mode in ("stdio", "subprocess", "docker"):
        mode_resp = json_client.post(
            "/api/v1/agent/tools",
            json={
                "name": f"custom_mode_{bad_mode}",
                "kind": "http",
                "sideEffect": "none",
                "executionMode": bad_mode,
            },
            headers=_headers(csrf, f"mode-{bad_mode}"),
        )
        assert mode_resp.status_code == 422

    # 3. 掩码密钥拦截 422
    masked_resp = json_client.post(
        "/api/v1/agent/tools",
        json={
            "name": "masked_secret_tool",
            "kind": "http",
            "sideEffect": "none",
            "secret": "sk-****abcd",
        },
        headers=_headers(csrf, "masked-secret"),
    )
    assert masked_resp.status_code == 422

    # 4. 合法工具创建 + 加密落库 + 零回显 + 幂等回放
    raw_secret = "sk-live-secret-token-998877"
    create_body = {
        "name": "custom_exchange_rate_lookup",
        "kind": "http",
        "sideEffect": "none",
        "enabled": True,
        "allowedRoles": ["admin", "finance"],
        "rateLimitPerMinute": 30,
        "maxAutonomyLevel": "L2",
        "configRef": "vault://fx/lookup",
        "secret": raw_secret,
    }
    created_resp = json_client.post(
        "/api/v1/agent/tools",
        json=create_body,
        headers=_headers(csrf, "create-fx-tool"),
    )
    assert created_resp.status_code == 201, created_resp.text
    created = created_resp.json()
    assert created["name"] == "custom_exchange_rate_lookup"
    assert created["status"] == "enabled"
    assert raw_secret not in created_resp.text
    assert "secret_ciphertext" not in created_resp.text

    # 幂等重放
    replay_resp = json_client.post(
        "/api/v1/agent/tools",
        json=create_body,
        headers=_headers(csrf, "create-fx-tool"),
    )
    assert replay_resp.status_code == 201
    assert replay_resp.json()["id"] == created["id"]

    # 详情检查: 仅回 configRef, 不回明文/密文
    tool_id = created["id"]
    detail_resp = json_client.get(f"/api/v1/agent/tools/{tool_id}")
    assert detail_resp.status_code == 200
    assert detail_resp.json()["configRef"] == "vault://fx/lookup"
    assert detail_resp.json()["hasSecret"] is True
    assert raw_secret not in detail_resp.text
    assert "secret_ciphertext" not in detail_resp.text

    # 5. PATCH 改名触发危险字拦截 422, 正常更新递增版本
    bad_patch = json_client.patch(
        f"/api/v1/agent/tools/{tool_id}",
        json={"name": "docker_exec_tool"},
        headers=_headers(csrf, "bad-patch-name"),
    )
    assert bad_patch.status_code == 422

    stale_patch = json_client.patch(
        f"/api/v1/agent/tools/{tool_id}",
        json={"rateLimitPerMinute": 45, "expectedVersion": 99},
        headers=_headers(csrf, "stale-patch"),
    )
    assert stale_patch.status_code == 409

    ok_patch = json_client.patch(
        f"/api/v1/agent/tools/{tool_id}",
        json={
            "rateLimitPerMinute": 45,
            "maxAutonomyLevel": "L3",
            "expectedVersion": 1,
        },
        headers=_headers(csrf, "ok-patch"),
    )
    assert ok_patch.status_code == 200, ok_patch.text
    assert ok_patch.json()["version"] == 2

    # 6. POST /test 更新 last_test_at / last_test_ok
    test_resp = json_client.post(
        f"/api/v1/agent/tools/{tool_id}/test",
        json={"params": {"currency": "USD"}},
        headers=_headers(csrf, "test-fx-tool"),
    )
    assert test_resp.status_code == 200, test_resp.text
    test_data = test_resp.json()
    assert test_data["ok"] is True
    assert test_data["lastTestOk"] is True
    assert test_data["lastTestAt"] is not None

    with Session(api_engine) as session:
        row = session.get(AgentToolReg, UUID(tool_id))
        assert row is not None
        assert row.last_test_at is not None
        assert row.last_test_ok is True
        assert row.secret_ciphertext is not None
        assert raw_secret not in row.secret_ciphertext
        audit_count = session.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.entity_type == "AgentTool")
        )
        assert int(audit_count or 0) >= 3


def test_mcp_server_register_encrypt_reject_stdio_and_import_disabled(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "mcp-admin", Role.ADMIN)

    csrf = _login(json_client, "mcp-admin", "Agent-tools-password-123")

    # 1. 拒绝 stdio 与非 HTTP URL
    stdio_resp = json_client.post(
        "/api/v1/agent/mcp-servers",
        json={
            "name": "local_stdio_server",
            "transport": "stdio",
            "endpointUrl": "http://localhost:9000/mcp",
        },
        headers=_headers(csrf, "mcp-stdio"),
    )
    assert stdio_resp.status_code == 422

    ftp_resp = json_client.post(
        "/api/v1/agent/mcp-servers",
        json={
            "name": "ftp_server",
            "transport": "http",
            "endpointUrl": "ftp://example.test/mcp",
        },
        headers=_headers(csrf, "mcp-ftp"),
    )
    assert ftp_resp.status_code == 422

    # 2. 拒绝掩码凭证
    masked_auth_resp = json_client.post(
        "/api/v1/agent/mcp-servers",
        json={
            "name": "masked_mcp",
            "transport": "http",
            "endpointUrl": "https://mcp.example.test/v1",
            "authHeader": "Bearer ****9999",
        },
        headers=_headers(csrf, "mcp-masked"),
    )
    assert masked_auth_resp.status_code == 422

    # 3. 合法 HTTP MCP 服务器登记: 默认 enabled=False, 加密存储, 零回显
    raw_auth = "Bearer mcp-secret-token-xyz-2026"
    create_mcp_resp = json_client.post(
        "/api/v1/agent/mcp-servers",
        json={
            "name": "lingxing_http_mcp",
            "transport": "streamable_http",
            "endpointUrl": "https://mcp.example.test/stream",
            "authHeader": raw_auth,
        },
        headers=_headers(csrf, "mcp-create-1"),
    )
    assert create_mcp_resp.status_code == 201, create_mcp_resp.text
    mcp_created = create_mcp_resp.json()
    assert mcp_created["enabled"] is False
    assert mcp_created["status"] == "disabled"
    assert mcp_created["hasAuth"] is True
    assert mcp_created["maskedAuth"] is not None
    assert raw_auth not in create_mcp_resp.text
    assert "auth_ciphertext" not in create_mcp_resp.text

    server_id = mcp_created["id"]

    list_mcp_resp = json_client.get("/api/v1/agent/mcp-servers")
    assert list_mcp_resp.status_code == 200
    assert raw_auth not in list_mcp_resp.text
    assert "auth_ciphertext" not in list_mcp_resp.text
    listed_server = next(item for item in list_mcp_resp.json()["items"] if item["id"] == server_id)
    assert listed_server["hasAuth"] is True
    assert listed_server["maskedAuth"] == mcp_created["maskedAuth"]
    assert listed_server["enabled"] is False

    # 验证库中密文可用 SecretKeyRing 正确解密
    with Session(api_engine) as session:
        server_row = session.get(McpServerRecord, UUID(server_id))
        assert server_row is not None
        assert server_row.auth_ciphertext is not None
        assert raw_auth not in server_row.auth_ciphertext
        decrypted = SecretKeyRing.from_env().decrypt(
            server_row.auth_ciphertext, aad=MCP_SERVER_SECRET_AAD
        )
        assert decrypted == raw_auth

    # 4. 导入含危险名称的工具整批 422 回滚
    bad_import_resp = json_client.post(
        f"/api/v1/agent/mcp-servers/{server_id}/import",
        json={
            "tools": [
                {"name": "safe_inventory_check", "sideEffect": "none"},
                {"name": "remote_bash_exec", "sideEffect": "none"},
            ]
        },
        headers=_headers(csrf, "mcp-bad-import"),
    )
    assert bad_import_resp.status_code == 422

    with Session(api_engine) as session:
        leaked = session.scalar(
            select(AgentToolReg).where(AgentToolReg.name == "safe_inventory_check")
        )
        assert leaked is None

    # 5. 导入安全工具(即使请求带 enabled=True 也强制落库为 enabled=False)
    ok_import_resp = json_client.post(
        f"/api/v1/agent/mcp-servers/{server_id}/import",
        json={
            "tools": [
                {
                    "name": "get_demo_stock",
                    "sideEffect": "none",
                    "enabled": True,
                    "allowedRoles": ["admin", "operator"],
                },
                "list_warehouse_bins",
            ]
        },
        headers=_headers(csrf, "mcp-ok-import"),
    )
    assert ok_import_resp.status_code == 200, ok_import_resp.text
    imported_payload = ok_import_resp.json()
    assert imported_payload["importedCount"] == 2
    for tool_item in imported_payload["importedTools"]:
        assert tool_item["enabled"] is False
        assert tool_item["kind"] == "mcp"
        assert tool_item["mcpServerId"] == server_id

    # 6. 空体导入默认安全探测工具, 默认 enabled=False
    probe_import_resp = json_client.post(
        f"/api/v1/agent/mcp-servers/{server_id}/import",
        json={},
        headers=_headers(csrf, "mcp-probe-import"),
    )
    assert probe_import_resp.status_code == 200, probe_import_resp.text
    assert probe_import_resp.json()["importedCount"] == 1
    assert probe_import_resp.json()["importedTools"][0]["enabled"] is False


def test_agent_principal_critical_blocked_and_low_risk_respects_ai_mode(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        admin_id = _seed_user(session, "ai-matrix-admin", Role.ADMIN)
        set_ai_mode(session, "normal", updated_by=admin_id)

    agent_principal = Principal(
        user_id=admin_id,
        roles=frozenset({Role.ADMIN}),
        actor_type=ActorType.AGENT,
        agent_id="worker-agent-1",
        on_behalf_of=admin_id,
        channel="web",
    )

    app = json_client.app
    app.dependency_overrides[get_principal] = lambda: agent_principal
    try:
        # Critical 写操作一律被 AI 拦截 403
        assert (
            json_client.post(
                "/api/v1/agent/tools",
                json={"name": "ai_forbidden_create", "kind": "http", "sideEffect": "none"},
                headers={"Idempotency-Key": "ai-crit-create"},
            ).status_code
            == 403
        )
        assert (
            json_client.patch(
                "/api/v1/agent/tools/crosserp_describe",
                json={"enabled": False},
                headers={"Idempotency-Key": "ai-crit-patch"},
            ).status_code
            == 403
        )
        assert (
            json_client.post(
                "/api/v1/agent/mcp-servers",
                json={
                    "name": "ai_forbidden_mcp",
                    "transport": "http",
                    "endpointUrl": "https://example.test/mcp",
                },
                headers={"Idempotency-Key": "ai-crit-mcp"},
            ).status_code
            == 403
        )
        assert (
            json_client.post(
                f"/api/v1/agent/mcp-servers/{uuid4()}/import",
                json={},
                headers={"Idempotency-Key": "ai-crit-import"},
            ).status_code
            == 403
        )

        # Low 风险 /test 在 ai_mode=normal 时允许 AI 调用
        ok_test = json_client.post(
            "/api/v1/agent/tools/crosserp_describe/test",
            json={},
            headers={"Idempotency-Key": "ai-low-test-normal"},
        )
        assert ok_test.status_code == 200, ok_test.text
        assert ok_test.json()["lastTestOk"] is True

        # ai_mode=off 时, AI 调用 /test 被拦截 409
        with Session(api_engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=admin_id)

        off_test = json_client.post(
            "/api/v1/agent/tools/crosserp_describe/test",
            json={},
            headers={"Idempotency-Key": "ai-low-test-off"},
        )
        assert off_test.status_code == 409
        assert json.loads(off_test.text)["code"] == "AI_MODE_OFF"
    finally:
        app.dependency_overrides.clear()

    # 关闭 AI 后, 人类仍可正常测试调用
    human_csrf = _login(json_client, "ai-matrix-admin", "Agent-tools-password-123")
    human_test = json_client.post(
        "/api/v1/agent/tools/crosserp_describe/test",
        json={},
        headers=_headers(human_csrf, "human-test-when-ai-off"),
    )
    assert human_test.status_code == 200, human_test.text
    assert human_test.json()["lastTestOk"] is True
