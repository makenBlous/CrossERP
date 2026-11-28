"""Stage 8B P4 密钥安全、密文表隔离与端到端零泄露守卫测试。"""

# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.agent.crypto import (
    DEFAULT_MODEL_CONFIG_AAD,
    SecretKeyRing,
    reject_masked_secret_input,
)
from crosserp.agent.tools_registry_service import AGENT_TOOL_SECRET_AAD, MCP_SERVER_SECRET_AAD
from crosserp.api.errors import APIError, ErrorCode
from crosserp.auth.roles import Role
from crosserp.db.migrate import downgrade_base, upgrade_head
from crosserp.db.repo.users import create_user, grant_role
from crosserp.db.schema import (
    ActionExecution,
    AgentToolReg,
    AuditLog,
    IdempotencyKey,
    McpServerRecord,
    ModelConfigRecord,
)
from crosserp.db.session import sqlite_file_url
from crosserp.web.app import create_app

ROOT = Path(__file__).resolve().parents[2]
SECRET_CIPHERTEXT_TABLES: tuple[str, ...] = (
    "model_config",
    "agent_tool_reg",
    "mcp_server",
    "platform_auth",
    "ledger_target_config",
)


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


@pytest.fixture
def secret_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """构建隔离 SQLite 数据库与 FastAPI TestClient。"""
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path))
    url = sqlite_file_url(tmp_path / "p4_secret_e2e.db")
    monkeypatch.setenv("CROSSERP_AGENT_DATABASE_URL", url)
    upgrade_head(url)
    try:
        with TestClient(create_app(url)) as client:
            yield client
    finally:
        downgrade_base(url)


def _db_engine(client: TestClient) -> Engine:
    app = cast(FastAPI, client.app)
    return cast(Engine, app.state.database_engine)


def test_aes_256_gcm_tamper_wrong_aad_and_keyring_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 AES-256-GCM 篡改/错 AAD 拦截、v1->v2 密钥环轮换重加密及掩码输入拒收。"""
    key_v1 = bytes(range(1, 33))
    key_v2 = bytes(range(101, 133))
    k1_b64 = _b64u_encode(key_v1)
    k2_b64 = _b64u_encode(key_v2)

    # 1) 初始仅配置 v1 主密钥
    monkeypatch.setenv(
        "CROSSERP_SECRET_KEYRING",
        json.dumps({"active": "v1", "keys": {"v1": k1_b64}}),
    )
    ring_v1 = SecretKeyRing.from_env()
    plaintext = "sk-live-p4-secret-rotation-20261128"
    ver, token_v1 = ring_v1.encrypt(plaintext, aad=DEFAULT_MODEL_CONFIG_AAD)
    assert ver == "v1"
    assert token_v1.startswith("v1:")
    assert plaintext not in token_v1
    assert ring_v1.decrypt(token_v1, aad=DEFAULT_MODEL_CONFIG_AAD) == plaintext

    # 2) 篡改密文或 GCM Tag -> 完整性校验失败
    _, encoded_body = token_v1.split(":", 1)
    raw_blob = bytearray(_b64u_decode(encoded_body))
    tampered_tag = bytearray(raw_blob)
    tampered_tag[-1] ^= 0xFF
    with pytest.raises(APIError) as exc_tag:
        ring_v1.decrypt(f"v1:{_b64u_encode(bytes(tampered_tag))}", aad=DEFAULT_MODEL_CONFIG_AAD)
    assert exc_tag.value.code is ErrorCode.VALIDATION_FAILED

    tampered_ct = bytearray(raw_blob)
    tampered_ct[13] ^= 0x01
    with pytest.raises(APIError) as exc_ct:
        ring_v1.decrypt(f"v1:{_b64u_encode(bytes(tampered_ct))}", aad=DEFAULT_MODEL_CONFIG_AAD)
    assert exc_ct.value.code is ErrorCode.VALIDATION_FAILED

    # 3) 错误 AAD -> 完整性校验失败
    for wrong_aad in (MCP_SERVER_SECRET_AAD, AGENT_TOOL_SECRET_AAD, b"crosserp:wrong:v1"):
        with pytest.raises(APIError) as exc_aad:
            ring_v1.decrypt(token_v1, aad=wrong_aad)
        assert exc_aad.value.code is ErrorCode.VALIDATION_FAILED

    # 4) 轮换密钥环 v1 -> v2：共存期可解 v1 并重加密为 v2
    monkeypatch.setenv(
        "CROSSERP_SECRET_KEYRING",
        json.dumps({"active": "v2", "keys": {"v1": k1_b64, "v2": k2_b64}}),
    )
    ring_v12 = SecretKeyRing.from_env()
    assert ring_v12.decrypt(token_v1, aad=DEFAULT_MODEL_CONFIG_AAD) == plaintext
    new_ver, token_v2 = ring_v12.rotate_ciphertext(token_v1, aad=DEFAULT_MODEL_CONFIG_AAD)
    assert new_ver == "v2"
    assert token_v2.startswith("v2:")
    assert token_v2 != token_v1

    # 5) 剔除旧版本 v1 后：旧密文无法解密，轮换后的 v2 密文仍可正常解密
    monkeypatch.setenv(
        "CROSSERP_SECRET_KEYRING",
        json.dumps({"active": "v2", "keys": {"v2": k2_b64}}),
    )
    ring_v2_only = SecretKeyRing.from_env()
    with pytest.raises(APIError) as exc_old_ver:
        ring_v2_only.decrypt(token_v1, aad=DEFAULT_MODEL_CONFIG_AAD)
    assert exc_old_ver.value.code is ErrorCode.VALIDATION_FAILED
    assert ring_v2_only.decrypt(token_v2, aad=DEFAULT_MODEL_CONFIG_AAD) == plaintext

    # 6) 掩码输入拒收
    for masked in ("sk-****1234", "****", "sk-•••1234", "Bearer ***9999", "   "):
        with pytest.raises(APIError) as exc_mask:
            reject_masked_secret_input(masked)
        assert exc_mask.value.status_code == 422
        assert exc_mask.value.code is ErrorCode.VALIDATION_FAILED


def _strip_sql_comments(sql_text: str) -> str:
    lines: list[str] = []
    for line in sql_text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("--") or stripped.startswith("#"):
            continue
        lines.append(line)
    return "\n".join(lines)


def _extract_table_names(clause: str) -> list[str]:
    names: list[str] = []
    for raw_item in clause.split(","):
        cleaned = raw_item.strip()
        if cleaned.upper().startswith("TABLE "):
            cleaned = cleaned[6:].strip()
        if "." in cleaned:
            cleaned = cleaned.split(".", 1)[1].strip()
        cleaned = cleaned.strip('`"')
        if cleaned:
            names.append(cleaned.casefold())
    return names


def test_sql_grants_isolate_five_secret_tables_from_agent() -> None:
    """静态解析 grant_mysql.sql 与 grant_pg.sql，断言 5 张敏感表不向 crosserp_agent 授 SELECT。"""
    mysql_sql = _strip_sql_comments(
        (ROOT / "scripts" / "sql" / "grant_mysql.sql").read_text("utf-8")
    )
    pg_sql = _strip_sql_comments((ROOT / "scripts" / "sql" / "grant_pg.sql").read_text("utf-8"))

    # 1) MySQL 授权模板解析：追踪 crosserp_agent 的有效 SELECT 表集合
    mysql_agent_tables: set[str] = set()
    mysql_any_secret_grant: list[str] = []
    mysql_grant_re = re.compile(
        r"^GRANT\s+(.+?)\s+ON\s+([^\s]+)\s+TO\s+'crosserp_agent'@",
        re.IGNORECASE | re.DOTALL,
    )
    mysql_revoke_all_re = re.compile(
        r"^REVOKE\s+ALL\s+PRIVILEGES\s+ON\s+crosserp\.\*\s+FROM\s+'crosserp_agent'@",
        re.IGNORECASE,
    )
    for raw_stmt in mysql_sql.split(";"):
        stmt = " ".join(raw_stmt.strip().split())
        if not stmt:
            continue
        if mysql_revoke_all_re.match(stmt):
            mysql_agent_tables.clear()
            continue
        m = mysql_grant_re.match(stmt)
        if not m:
            continue
        privs, target = m.group(1).upper(), m.group(2).casefold()
        if "SELECT" not in privs:
            continue
        if target == "crosserp.*":
            mysql_agent_tables.add("*")
        elif target.startswith("crosserp."):
            table_name = target.split(".", 1)[1].strip("`")
            mysql_agent_tables.add(table_name)
            if table_name in SECRET_CIPHERTEXT_TABLES:
                mysql_any_secret_grant.append(table_name)

    assert "*" not in mysql_agent_tables
    assert mysql_any_secret_grant == []
    for secret_table in SECRET_CIPHERTEXT_TABLES:
        assert secret_table not in mysql_agent_tables

    # 2) PostgreSQL 授权模板解析：断言 5 张敏感表均被 REVOKE SELECT 且未再授予 crosserp_agent
    pg_agent_all_tables = False
    pg_agent_tables: set[str] = set()
    pg_revoked_from_agent: set[str] = set()
    pg_grant_re = re.compile(
        r"^GRANT\s+(.+?)\s+ON\s+(.+?)\s+TO\s+crosserp_agent\b",
        re.IGNORECASE | re.DOTALL,
    )
    pg_revoke_re = re.compile(
        r"^REVOKE\s+(.+?)\s+ON\s+(.+?)\s+FROM\s+crosserp_agent\b",
        re.IGNORECASE | re.DOTALL,
    )
    for raw_stmt in pg_sql.split(";"):
        stmt = " ".join(raw_stmt.strip().split())
        if not stmt:
            continue
        mg = pg_grant_re.match(stmt)
        if mg:
            privs, target_clause = mg.group(1).upper(), mg.group(2)
            if "SELECT" in privs:
                if "ALL TABLES IN SCHEMA" in target_clause.upper():
                    pg_agent_all_tables = True
                else:
                    for t in _extract_table_names(target_clause):
                        pg_agent_tables.add(t)
                        pg_revoked_from_agent.discard(t)
            continue
        mr = pg_revoke_re.match(stmt)
        if mr:
            privs, target_clause = mr.group(1).upper(), mr.group(2)
            if "SELECT" in privs or "ALL" in privs:
                for t in _extract_table_names(target_clause):
                    pg_agent_tables.discard(t)
                    pg_revoked_from_agent.add(t)

    assert pg_agent_all_tables is True
    for secret_table in SECRET_CIPHERTEXT_TABLES:
        assert secret_table in pg_revoked_from_agent, (
            f"grant_pg.sql 未对 crosserp_agent 显式 REVOKE SELECT: {secret_table}"
        )
        assert secret_table not in pg_agent_tables


def test_api_and_audit_logs_zero_secret_leak_e2e(secret_client: TestClient) -> None:
    """设置模型密钥、工具密钥与带鉴权 MCP 服务器后，严查响应体/AuditLog/IdempotencyKey 零泄露。"""
    engine = _db_engine(secret_client)
    password = "Secret-e2e-password-123!"
    with Session(engine) as session, session.begin():
        user = create_user(session, username="p4-secret-admin", password=password, roles=())
        grant_role(session, user.id, Role.ADMIN.value)

    login_resp = secret_client.post(
        "/api/v1/auth/login", json={"username": "p4-secret-admin", "password": password}
    )
    assert login_resp.status_code == 200, login_resp.text
    csrf = secret_client.cookies.get("crosserp_csrf")
    assert csrf is not None

    model_secret = "sk-live-e2e-model-secret-alpha-9911"
    tool_secret = "sk-live-e2e-tool-secret-beta-8822"
    mcp_auth = "Bearer mcp-e2e-auth-secret-gamma-7733"

    responses_text: list[str] = []

    # 掩码回写直接被 422 拒收
    masked_put = secret_client.put(
        "/api/v1/agent/model-config",
        json={
            "baseUrl": "https://api.example.test/v1",
            "model": "gpt-4o-mini",
            "apiKey": "sk-****1234",
        },
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": "e2e-mc-masked"},
    )
    assert masked_put.status_code == 422
    assert masked_put.json()["code"] == "VALIDATION_FAILED"

    # 1) 设置模型密钥
    put_mc = secret_client.put(
        "/api/v1/agent/model-config",
        json={
            "baseUrl": "https://api.example.test/v1",
            "model": "gpt-4o-mini",
            "apiKey": model_secret,
            "expectedRevision": 0,
        },
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": "e2e-mc-put"},
    )
    assert put_mc.status_code == 200, put_mc.text
    responses_text.append(put_mc.text)

    get_mc = secret_client.get("/api/v1/agent/model-config")
    assert get_mc.status_code == 200
    responses_text.append(get_mc.text)

    # 2) 创建带密钥的工具
    post_tool = secret_client.post(
        "/api/v1/agent/tools",
        json={
            "name": "e2e_fx_lookup_tool",
            "kind": "http",
            "sideEffect": "none",
            "configRef": "vault://fx/e2e",
            "secret": tool_secret,
        },
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": "e2e-tool-create"},
    )
    assert post_tool.status_code == 201, post_tool.text
    responses_text.append(post_tool.text)
    tool_id = post_tool.json()["id"]

    list_tools = secret_client.get("/api/v1/agent/tools")
    assert list_tools.status_code == 200
    responses_text.append(list_tools.text)

    get_tool = secret_client.get(f"/api/v1/agent/tools/{tool_id}")
    assert get_tool.status_code == 200
    responses_text.append(get_tool.text)

    # 3) 创建带鉴权 MCP 服务器
    post_mcp = secret_client.post(
        "/api/v1/agent/mcp-servers",
        json={
            "name": "e2e_secure_http_mcp",
            "transport": "streamable_http",
            "endpointUrl": "https://mcp.example.test/stream",
            "authHeader": mcp_auth,
        },
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": "e2e-mcp-create"},
    )
    assert post_mcp.status_code == 201, post_mcp.text
    responses_text.append(post_mcp.text)

    list_mcp = secret_client.get("/api/v1/agent/mcp-servers")
    assert list_mcp.status_code == 200
    responses_text.append(list_mcp.text)

    # 4) 从数据库取回密文并全面排查响应体、AuditLog 与 IdempotencyKey
    with Session(engine) as session:
        mc_row = session.scalar(
            select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
        )
        tool_row = session.scalar(
            select(AgentToolReg).where(AgentToolReg.name == "e2e_fx_lookup_tool")
        )
        mcp_row = session.scalar(
            select(McpServerRecord).where(McpServerRecord.name == "e2e_secure_http_mcp")
        )
        assert mc_row is not None and mc_row.api_key_ciphertext is not None
        assert tool_row is not None and tool_row.secret_ciphertext is not None
        assert mcp_row is not None and mcp_row.auth_ciphertext is not None

        forbidden_literals = (
            model_secret,
            tool_secret,
            mcp_auth,
            mc_row.api_key_ciphertext,
            tool_row.secret_ciphertext,
            mcp_row.auth_ciphertext,
        )

        # 确认密文可由对应 AAD 正常解密
        ring = SecretKeyRing.from_env()
        assert ring.decrypt(mc_row.api_key_ciphertext, aad=DEFAULT_MODEL_CONFIG_AAD) == model_secret
        assert ring.decrypt(tool_row.secret_ciphertext, aad=AGENT_TOOL_SECRET_AAD) == tool_secret
        assert ring.decrypt(mcp_row.auth_ciphertext, aad=MCP_SERVER_SECRET_AAD) == mcp_auth

        # 校验全部接口响应体零泄露
        for body in responses_text:
            for secret_val in forbidden_literals:
                assert secret_val not in body

        # 校验全部 AuditLog 行零泄露
        audit_rows = list(session.scalars(select(AuditLog)))
        assert len(audit_rows) >= 3
        for audit_row in audit_rows:
            dumped_audit = json.dumps(
                {
                    "action": audit_row.action,
                    "target_id": audit_row.target_id,
                    "before": audit_row.before_json,
                    "after": audit_row.after_json,
                    "diff": audit_row.diff_json,
                    "reason": audit_row.reason,
                },
                ensure_ascii=False,
            )
            for secret_val in forbidden_literals:
                assert secret_val not in dumped_audit

        # 校验全部幂等表 (ActionExecution 与 IdempotencyKey) 行零泄露
        action_exec_rows = list(session.scalars(select(ActionExecution)))
        assert len(action_exec_rows) >= 3
        for exec_row in action_exec_rows:
            dumped_exec = json.dumps(
                {
                    "idempotency_key": exec_row.idempotency_key,
                    "action_id": exec_row.action_id,
                    "entity_id": exec_row.entity_id,
                    "result": exec_row.result_json,
                },
                ensure_ascii=False,
            )
            for secret_val in forbidden_literals:
                assert secret_val not in dumped_exec

        idem_rows = list(session.scalars(select(IdempotencyKey)))
        for idem_row in idem_rows:
            dumped_idem = json.dumps(
                {
                    "key": idem_row.key,
                    "response_body": idem_row.response_body,
                    "response_headers": idem_row.response_headers,
                },
                ensure_ascii=False,
            )
            for secret_val in forbidden_literals:
                assert secret_val not in dumped_idem
