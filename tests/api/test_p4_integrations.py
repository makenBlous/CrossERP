"""P4-03a 平台连接器、平台授权、导入向导、同步沙盒与外部账套目标 13 接口完整集成与安全测试。"""

# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
import yaml  # type: ignore[import-untyped]
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import SecretKeyRing
from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.integrations import (
    delete_integrations_platform_auth_route,
    get_integrations_connectors_route,
    get_integrations_ledger_target_route,
    get_integrations_logs_route,
    get_integrations_platform_auths_route,
    get_integrations_sync_jobs_route,
    post_integrations_import_confirm_route,
    post_integrations_import_preview_route,
    post_integrations_imports_route,
    post_integrations_ledger_target_test_route,
    post_integrations_platform_auth_connect_route,
    post_integrations_sync_jobs_route,
    put_integrations_ledger_target_route,
)
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    EntityEvent,
    ImportBatch,
    IntegrationImportStaging,
    IntegrationLog,
    IntegrationSyncJob,
    LedgerTargetConfig,
    PlatformAuthRecord,
)
from crosserp.integrations.service import LEDGER_TARGET_AAD, PLATFORM_AUTH_AAD
from crosserp.platform.principal import ActorType, Principal, get_principal

_TEST_PASSWORD = "Integ-test-password-123"


def _app_of(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _login(client: TestClient, username: str, password: str = _TEST_PASSWORD) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(client.cookies["crosserp_csrf"])


def _headers(csrf: str, key: str) -> dict[str, str]:
    return {"X-CSRF-Token": csrf, "Idempotency-Key": key}


def _seed_user(
    session: Session,
    username: str,
    *roles: Role,
) -> UUID:
    user = create_user(
        session,
        username=username,
        password=_TEST_PASSWORD,
        roles=roles,
    )
    return user.id


def test_integrations_openapi_metadata_alignment(json_client: TestClient) -> None:
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    paths = spec["paths"]

    expected: list[tuple[Callable[..., Any], str, str, str, str, str, str, str]] = [
        (
            get_integrations_connectors_route,
            "/api/v1/integrations/connectors",
            "get",
            "Connector",
            "Connector.list",
            "integration:read",
            "none",
            "none",
        ),
        (
            get_integrations_platform_auths_route,
            "/api/v1/integrations/platform-auths",
            "get",
            "PlatformAuth",
            "PlatformAuth.list",
            "integration:read",
            "none",
            "none",
        ),
        (
            post_integrations_platform_auth_connect_route,
            "/api/v1/integrations/platform-auths/{platform}/connect",
            "post",
            "PlatformAuth",
            "PlatformAuth.connect",
            "integration:write",
            "critical",
            "dispatcher",
        ),
        (
            delete_integrations_platform_auth_route,
            "/api/v1/integrations/platform-auths/{platform}",
            "delete",
            "PlatformAuth",
            "PlatformAuth.delete",
            "integration:write",
            "critical",
            "dispatcher",
        ),
        (
            post_integrations_imports_route,
            "/api/v1/integrations/imports",
            "post",
            "IngestBatch",
            "IngestBatch.create",
            "integration:import",
            "medium",
            "dispatcher",
        ),
        (
            post_integrations_import_preview_route,
            "/api/v1/integrations/imports/{id}/preview",
            "post",
            "IngestBatch",
            "IngestBatch.preview",
            "integration:import",
            "low",
            "dispatcher",
        ),
        (
            post_integrations_import_confirm_route,
            "/api/v1/integrations/imports/{id}/confirm",
            "post",
            "IngestBatch",
            "IngestBatch.confirm",
            "integration:import",
            "medium",
            "dispatcher",
        ),
        (
            get_integrations_sync_jobs_route,
            "/api/v1/integrations/sync-jobs",
            "get",
            "SyncJob",
            "SyncJob.list",
            "integration:read",
            "none",
            "none",
        ),
        (
            post_integrations_sync_jobs_route,
            "/api/v1/integrations/sync-jobs",
            "post",
            "SyncJob",
            "SyncJob.create",
            "integration:write",
            "low",
            "dispatcher",
        ),
        (
            get_integrations_ledger_target_route,
            "/api/v1/integrations/ledger-targets/{target}",
            "get",
            "LedgerTarget",
            "LedgerTarget.get",
            "integration:read",
            "none",
            "none",
        ),
        (
            put_integrations_ledger_target_route,
            "/api/v1/integrations/ledger-targets/{target}",
            "put",
            "LedgerTarget",
            "LedgerTarget.update",
            "integration:write",
            "critical",
            "dispatcher",
        ),
        (
            post_integrations_ledger_target_test_route,
            "/api/v1/integrations/ledger-targets/{target}/test",
            "post",
            "LedgerTarget",
            "LedgerTarget.test",
            "integration:write",
            "low",
            "dispatcher",
        ),
        (
            get_integrations_logs_route,
            "/api/v1/integrations/logs",
            "get",
            "IntegrationLog",
            "IntegrationLog.list",
            "integration:read",
            "none",
            "none",
        ),
    ]

    for fn, path, method, entity, action, permission, risk_tier, idemp in expected:
        meta = ENDPOINT_METADATA[fn]
        assert meta.entity == entity
        assert meta.action == action
        assert meta.permission == permission
        assert meta.risk_tier == risk_tier
        assert meta.idempotency == idemp
        draft_x = paths[path][method]["x-crosserp"]
        assert draft_x["entity"] == entity
        assert draft_x["action"] == action
        assert draft_x["permission"] == permission
        assert draft_x["riskTier"] == risk_tier


def test_connectors_priority_and_permission_404(json_client: TestClient, api_engine: Any) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "int-viewer", Role.VIEWER)
        _seed_user(session, "int-admin", Role.ADMIN)

    _login(json_client, "int-viewer")
    denied_connectors = json_client.get("/api/v1/integrations/connectors")
    assert denied_connectors.status_code == 404
    assert json_client.get("/api/v1/integrations/platform-auths").status_code == 404
    assert json_client.get("/api/v1/integrations/sync-jobs").status_code == 404
    assert json_client.get("/api/v1/integrations/ledger-targets/kingdee").status_code == 404
    assert json_client.get("/api/v1/integrations/logs").status_code == 404

    _login(json_client, "int-admin")
    resp = json_client.get("/api/v1/integrations/connectors")
    assert resp.status_code == 200, resp.text
    keys = [item["key"] for item in resp.json()["items"]]
    assert keys == ["file_import", "amazon_sp_api", "shopify", "lingxing", "sellfox"]
    first = resp.json()["items"][0]
    assert "capabilities" in first and "configSchema" in first


def test_platform_auth_aead_zero_leak_mask_reject_and_disconnect(
    json_client: TestClient, api_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CROSSERP_SECRET_KEY", "test-integ-secret-seed")
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "auth-admin", Role.ADMIN)
        _seed_user(session, "auth-viewer", Role.VIEWER)

    _login(json_client, "auth-viewer")
    csrf_v = str(json_client.cookies["crosserp_csrf"])
    denied_connect = json_client.post(
        "/api/v1/integrations/platform-auths/amazon_sp_api/connect",
        headers=_headers(csrf_v, "unauth-connect"),
        json={"accountAlias": "us-main", "credential": "amzn-sp-secret-999999"},
    )
    assert denied_connect.status_code == 404

    csrf = _login(json_client, "auth-admin")
    raw_secret = "amzn-sp-api-super-secret-token-7890"

    # 非法平台校验
    bad_plat = json_client.post(
        "/api/v1/integrations/platform-auths/unknown_plat/connect",
        headers=_headers(csrf, "bad-plat-1"),
        json={"accountAlias": "acc", "credential": raw_secret},
    )
    assert bad_plat.status_code == 422

    # extra="forbid" 422
    extra_field = json_client.post(
        "/api/v1/integrations/platform-auths/amazon_sp_api/connect",
        headers=_headers(csrf, "extra-field-1"),
        json={"accountAlias": "acc", "credential": raw_secret, "unexpectedField": True},
    )
    assert extra_field.status_code == 422

    # 掩码拒收
    masked_rej = json_client.post(
        "/api/v1/integrations/platform-auths/amazon_sp_api/connect",
        headers=_headers(csrf, "masked-1"),
        json={"accountAlias": "acc", "credential": "amz****7890"},
    )
    assert masked_rej.status_code == 422

    # 正常连接
    conn = json_client.post(
        "/api/v1/integrations/platform-auths/amazon_sp_api/connect",
        headers=_headers(csrf, "conn-amz-1"),
        json={
            "accountAlias": "us-store-main",
            "credential": raw_secret,
            "scopes": ["settlements:read", "orders:read"],
        },
    )
    assert conn.status_code == 200, conn.text
    body = conn.json()
    assert body["status"] == "connected"
    assert body["hasCredential"] is True
    assert raw_secret not in json.dumps(body, ensure_ascii=False)
    assert "credentialCiphertext" not in body

    # 幂等同键同体回放 & 同键不同体 409
    replay = json_client.post(
        "/api/v1/integrations/platform-auths/amazon_sp_api/connect",
        headers=_headers(csrf, "conn-amz-1"),
        json={
            "accountAlias": "us-store-main",
            "credential": raw_secret,
            "scopes": ["settlements:read", "orders:read"],
        },
    )
    assert replay.status_code == 200
    assert replay.json()["id"] == body["id"]

    mismatch = json_client.post(
        "/api/v1/integrations/platform-auths/amazon_sp_api/connect",
        headers=_headers(csrf, "conn-amz-1"),
        json={
            "accountAlias": "us-store-changed",
            "credential": raw_secret,
            "scopes": ["settlements:read"],
        },
    )
    assert mismatch.status_code == 409

    # 列表与日志零回显
    list_resp = json_client.get("/api/v1/integrations/platform-auths")
    assert list_resp.status_code == 200
    assert raw_secret not in list_resp.text
    amz_row = next(
        item for item in list_resp.json()["items"] if item["platform"] == "amazon_sp_api"
    )
    assert amz_row["status"] == "connected"
    assert amz_row["hasCredential"] is True
    assert amz_row["maskedCredential"] == "amz****7890"

    logs_resp = json_client.get("/api/v1/integrations/logs")
    assert logs_resp.status_code == 200
    assert raw_secret not in logs_resp.text

    # 验证数据库密文可用 AAD 解密，且 AuditLog / IntegrationLog 无明文与密文
    with Session(api_engine) as session:
        rec = session.scalar(
            select(PlatformAuthRecord).where(PlatformAuthRecord.platform == "amazon_sp_api")
        )
        assert rec is not None
        assert rec.credential_ciphertext is not None
        assert rec.credential_ciphertext != raw_secret
        assert (
            SecretKeyRing.from_env().decrypt(rec.credential_ciphertext, aad=PLATFORM_AUTH_AAD)
            == raw_secret
        )
        audits = list(session.scalars(select(AuditLog)))
        for audit in audits:
            dump = json.dumps(audit.diff_json, ensure_ascii=False)
            assert raw_secret not in dump
            assert rec.credential_ciphertext not in dump
        ilogs = list(session.scalars(select(IntegrationLog)))
        for ilog in ilogs:
            dump = json.dumps(ilog.detail_json, ensure_ascii=False) + ilog.message
            assert raw_secret not in dump
            assert rec.credential_ciphertext not in dump

    # 断开授权
    disc = json_client.delete(
        "/api/v1/integrations/platform-auths/amazon_sp_api",
        headers=_headers(csrf, "disc-amz-1"),
    )
    assert disc.status_code == 200, disc.text
    assert disc.json()["status"] == "disconnected"
    assert disc.json()["hasCredential"] is False
    assert disc.json()["maskedCredential"] is None
    with Session(api_engine) as session:
        rec = session.scalar(
            select(PlatformAuthRecord).where(PlatformAuthRecord.platform == "amazon_sp_api")
        )
        assert rec is not None
        assert rec.credential_ciphertext is None


def test_import_wizard_upload_preview_confirm_and_24h_undo(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "wiz-user", Role.ADMIN)
        _seed_user(session, "wiz-viewer", Role.VIEWER)

    _login(json_client, "wiz-viewer")
    csrf_v = str(json_client.cookies["crosserp_csrf"])
    assert (
        json_client.post(
            "/api/v1/integrations/imports",
            headers=_headers(csrf_v, "wiz-denied"),
            json={"platform": "lingxing", "kind": "orders"},
        ).status_code
        == 404
    )

    csrf = _login(json_client, "wiz-user")
    csv_bytes = (
        "TODO_订单号,TODO_MSKU,TODO_数量,TODO_订购时间,TODO_商品金额,TODO_币种\n"
        "ORD-1001,SKU-A,2,2026-11-01,19.99,USD\n"
        "ORD-1002,SKU-B,1,2026-11-02,29.50,USD\n"
    ).encode()

    # 1. multipart 上传
    upload_resp = json_client.post(
        "/api/v1/integrations/imports",
        headers=_headers(csrf, "wiz-upload-1"),
        files={"file": ("lingxing_orders_nov.csv", csv_bytes, "text/csv")},
        data={"meta": json.dumps({"platform": "lingxing", "kind": "orders"})},
    )
    assert upload_resp.status_code == 201, upload_resp.text
    up_data = upload_resp.json()
    batch_id = up_data["batchId"]
    staging_id = up_data["stagingId"]
    assert batch_id == staging_id
    assert up_data["status"] == "uploaded"
    assert up_data["reverseAction"] == "IngestBatch.cancel_staging"
    assert up_data["undoId"]

    # 幂等同键同体回放 & 同键不同体 409
    replay_up = json_client.post(
        "/api/v1/integrations/imports",
        headers=_headers(csrf, "wiz-upload-1"),
        files={"file": ("lingxing_orders_nov.csv", csv_bytes, "text/csv")},
        data={"meta": json.dumps({"platform": "lingxing", "kind": "orders"})},
    )
    assert replay_up.status_code == 201
    assert replay_up.json()["batchId"] == batch_id

    conflict_up = json_client.post(
        "/api/v1/integrations/imports",
        headers=_headers(csrf, "wiz-upload-1"),
        files={"file": ("other.csv", b"a,b\n1,2\n", "text/csv")},
        data={"meta": json.dumps({"platform": "sellfox", "kind": "orders"})},
    )
    assert conflict_up.status_code == 409

    # 2. 预览（不写正式业务表）
    preview_resp = json_client.post(
        f"/api/v1/integrations/imports/{staging_id}/preview",
        headers=_headers(csrf, "wiz-preview-1"),
        json={"maxSampleRows": 5},
    )
    assert preview_resp.status_code == 200, preview_resp.text
    prev_data = preview_resp.json()
    assert prev_data["status"] == "previewed"
    assert prev_data["counts"]["landed"] == 2
    assert len(prev_data["preview"]["sampleRows"]) == 2

    # 3. 确认导入（更新 Staging 与 ImportBatch.counts_json，生成 24h 撤销与每日摘要）
    confirm_resp = json_client.post(
        f"/api/v1/integrations/imports/{staging_id}/confirm",
        headers=_headers(csrf, "wiz-confirm-1"),
        json={"reason": "核对表头无误"},
    )
    assert confirm_resp.status_code == 200, confirm_resp.text
    conf_data = confirm_resp.json()
    assert conf_data["status"] == "confirmed"
    assert conf_data["reverseAction"] == "IngestBatch.revert_confirm"
    confirm_undo_id = conf_data["undoId"]
    assert confirm_undo_id

    with Session(api_engine) as session:
        batch_row = session.get(ImportBatch, UUID(batch_id))
        staging_row = session.get(IntegrationImportStaging, UUID(staging_id))
        assert batch_row is not None and staging_row is not None
        assert batch_row.status == "cleansed"
        assert batch_row.counts_json["landed"] == 2
        assert staging_row.status == "confirmed"
        daily_events = list(
            session.scalars(
                select(EntityEvent).where(
                    EntityEvent.event_type == "notification.daily_summary",
                    EntityEvent.entity_id == staging_id,
                )
            )
        )
        assert len(daily_events) >= 2

    # 4. 24h 撤销 confirm -> 同时将 Staging 置 undone 且 ImportBatch 置 superseded
    undo_resp = json_client.post(
        f"/api/v1/agent/suggestions/{confirm_undo_id}/undo",
        headers=_headers(csrf, "wiz-undo-1"),
    )
    assert undo_resp.status_code == 200, undo_resp.text
    assert undo_resp.json()["undone"] is True

    with Session(api_engine) as session:
        batch_row = session.get(ImportBatch, UUID(batch_id))
        staging_row = session.get(IntegrationImportStaging, UUID(staging_id))
        assert batch_row is not None and staging_row is not None
        assert staging_row.status == "undone"
        assert batch_row.status == "superseded"

    # 5. JSON 声明导入 + create 阶段的直接 24h 撤销
    json_up = json_client.post(
        "/api/v1/integrations/imports",
        headers=_headers(csrf, "wiz-json-1"),
        json={
            "platform": "sellfox",
            "kind": "orders",
            "fileName": "sellfox_orders.csv",
            "headers": ["TODO_订单号", "TODO_MSKU"],
            "rows": [{"TODO_订单号": "SF-1", "TODO_MSKU": "SKU-1"}],
        },
    )
    assert json_up.status_code == 201, json_up.text
    create_undo_id = json_up.json()["undoId"]
    create_staging_id = json_up.json()["stagingId"]
    undo_create = json_client.post(
        f"/api/v1/agent/suggestions/{create_undo_id}/undo",
        headers=_headers(csrf, "wiz-undo-create-1"),
    )
    assert undo_create.status_code == 200, undo_create.text
    with Session(api_engine) as session:
        st2 = session.get(IntegrationImportStaging, UUID(create_staging_id))
        b2 = session.get(ImportBatch, UUID(create_staging_id))
        assert st2 is not None and st2.status == "undone"
        assert b2 is not None and b2.status == "superseded"


def test_sync_jobs_sandbox_stub_no_external_network(
    json_client: TestClient, api_engine: Any
) -> None:
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "sync-admin", Role.ADMIN)

    csrf = _login(json_client, "sync-admin")
    # extra="forbid" 422
    bad = json_client.post(
        "/api/v1/integrations/sync-jobs",
        headers=_headers(csrf, "sync-bad-1"),
        json={"platform": "shopify", "extraBad": 1},
    )
    assert bad.status_code == 422

    created = json_client.post(
        "/api/v1/integrations/sync-jobs",
        headers=_headers(csrf, "sync-ok-1"),
        json={"platform": "shopify", "syncKind": "payouts", "windowDays": 14},
    )
    assert created.status_code == 200, created.text
    data = created.json()
    assert data["status"] == "sandbox_simulated"
    assert data["summary"]["networkCalled"] is False
    assert data["summary"]["simulatedRecords"] == 140

    # 幂等回放与同键异体 409
    replay = json_client.post(
        "/api/v1/integrations/sync-jobs",
        headers=_headers(csrf, "sync-ok-1"),
        json={"platform": "shopify", "syncKind": "payouts", "windowDays": 14},
    )
    assert replay.status_code == 200
    assert replay.json()["id"] == data["id"]

    mismatch = json_client.post(
        "/api/v1/integrations/sync-jobs",
        headers=_headers(csrf, "sync-ok-1"),
        json={"platform": "lingxing", "syncKind": "orders", "windowDays": 7},
    )
    assert mismatch.status_code == 409

    listed = json_client.get("/api/v1/integrations/sync-jobs")
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    with Session(api_engine) as session:
        assert session.get(IntegrationSyncJob, UUID(data["id"])) is not None


def test_ledger_targets_priority_secret_and_deterministic_test(
    json_client: TestClient, api_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CROSSERP_SECRET_KEY", "test-ledger-secret-seed")
    with Session(api_engine) as session, session.begin():
        _seed_user(session, "ledger-admin", Role.ADMIN)

    csrf = _login(json_client, "ledger-admin")

    # 顺序 kingdee -> yonyou -> erpnext，默认未配置时 kingdee enabled=True
    kd = json_client.get("/api/v1/integrations/ledger-targets/kingdee")
    yy = json_client.get("/api/v1/integrations/ledger-targets/yonyou")
    en = json_client.get("/api/v1/integrations/ledger-targets/erpnext")
    assert kd.status_code == 200 and yy.status_code == 200 and en.status_code == 200
    assert kd.json()["priorityOrder"] == 1
    assert yy.json()["priorityOrder"] == 2
    assert en.json()["priorityOrder"] == 3
    assert kd.json()["targetPriorityOrder"] == ["kingdee", "yonyou", "erpnext"]
    assert kd.json()["approvalGated"] is True
    assert json_client.get("/api/v1/integrations/ledger-targets/unknown").status_code == 404

    secret_val = "kingdee-app-secret-88888"
    # 掩码拒收
    masked = json_client.put(
        "/api/v1/integrations/ledger-targets/kingdee",
        headers=_headers(csrf, "kd-mask-1"),
        json={"mode": "xlsx_template", "enabled": True, "secret": "kin****8888"},
    )
    assert masked.status_code == 422

    # 正常保存
    saved = json_client.put(
        "/api/v1/integrations/ledger-targets/kingdee",
        headers=_headers(csrf, "kd-save-1"),
        json={
            "mode": "xlsx_template",
            "enabled": True,
            "config": {"bookCode": "ZT-001", "voucherWord": "记"},
            "secret": secret_val,
            "expectedVersion": 0,
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["hasSecret"] is True
    assert saved.json()["maskedSecret"] == "kin****8888"
    assert secret_val not in saved.text

    # 乐观锁冲突 409
    stale = json_client.put(
        "/api/v1/integrations/ledger-targets/kingdee",
        headers=_headers(csrf, "kd-stale-1"),
        json={"mode": "xlsx_template", "enabled": True, "expectedVersion": 0},
    )
    assert stale.status_code == 409

    # 确定性测试连通（无外网请求）
    tested = json_client.post(
        "/api/v1/integrations/ledger-targets/kingdee/test",
        headers=_headers(csrf, "kd-test-1"),
        json={"reason": "检查金蝶模板"},
    )
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is True
    assert tested.json()["networkCalled"] is False
    assert tested.json()["lastTestAt"] is not None

    with Session(api_engine) as session:
        cfg = session.scalar(
            select(LedgerTargetConfig).where(LedgerTargetConfig.target == "kingdee")
        )
        assert cfg is not None
        assert cfg.last_test_ok is True
        assert cfg.last_test_at is not None
        assert cfg.secret_ciphertext is not None
        assert (
            SecretKeyRing.from_env().decrypt(cfg.secret_ciphertext, aad=LEDGER_TARGET_AAD)
            == secret_val
        )

    logs = json_client.get("/api/v1/integrations/logs")
    assert logs.status_code == 200
    assert secret_val not in logs.text


def test_agent_principal_risk_gates_on_integrations(
    json_client: TestClient, api_engine: Any
) -> None:
    """critical 动作禁止 AI 调用，low/medium 动作允许在授权范围内由 AI 执行。"""
    counter = itertools.count(1)
    with Session(api_engine) as session, session.begin():
        admin_id = _seed_user(session, "ag-admin", Role.ADMIN)

    app = _app_of(json_client)
    agent = Principal(
        user_id=admin_id,
        roles=frozenset({Role.ADMIN.value}),
        actor_type=ActorType.AGENT,
        agent_id="s8b-test-agent",
        on_behalf_of=admin_id,
        channel="mcp",
    )
    app.dependency_overrides[get_principal] = lambda: agent
    try:
        # critical: 禁止 AI 执行
        r_crit = json_client.post(
            "/api/v1/integrations/platform-auths/shopify/connect",
            headers={"Idempotency-Key": f"ag-{next(counter)}"},
            json={"accountAlias": "shop-1", "credential": "shpat_secret_123456"},
        )
        assert r_crit.status_code == 403

        r_ledger = json_client.put(
            "/api/v1/integrations/ledger-targets/kingdee",
            headers={"Idempotency-Key": f"ag-{next(counter)}"},
            json={"mode": "xlsx_template", "enabled": True},
        )
        assert r_ledger.status_code == 403

        # low: 允许 AI 执行同步沙盒
        r_sync = json_client.post(
            "/api/v1/integrations/sync-jobs",
            headers={"Idempotency-Key": f"ag-{next(counter)}"},
            json={"platform": "amazon_sp_api", "syncKind": "orders", "windowDays": 3},
        )
        assert r_sync.status_code == 200
        assert r_sync.json()["status"] == "sandbox_simulated"
    finally:
        app.dependency_overrides.clear()
