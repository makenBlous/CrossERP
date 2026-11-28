"""P2-02-notify 站内消息 3 接口、本人隔离、维度拦截、转交通知联调与 AI 幂等审计测试."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.notify_messages import (
    get_notify_messages,
    post_notify_messages_by_id_read,
    post_notify_messages_read_all,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AuditLog,
    CleansingIssue,
    CleansingIssueTransfer,
    EntityEvent,
    EntityVersion,
    IamPermissionOverride,
    ImportBatch,
    Notification,
    RawRow,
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
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    store_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Notify-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="notify api test",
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


def _login(client: TestClient, username: str, password: str = "Notify-test-password-123") -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["csrfToken"])


def _seed_notification(
    session: Session,
    *,
    recipient_user_id: UUID,
    kind: str = "approval",
    status: str = "unread",
    ref_entity: str | None = "CleansingIssue",
    ref_id: str | None = None,
    payload_json: dict[str, Any] | None = None,
    read_at: datetime | None = None,
    created_at: datetime | None = None,
) -> Notification:
    now = datetime.now(UTC) if created_at is None else created_at
    row = Notification(
        id=uuid4(),
        recipient_user_id=recipient_user_id,
        kind=kind,
        status=status,
        ref_entity=ref_entity,
        ref_id=ref_id,
        payload_json={} if payload_json is None else payload_json,
        read_at=read_at,
        created_at=now,
    )
    session.add(row)
    session.flush()
    return row


def test_notify_messages_openapi_contract(api_database: str) -> None:
    app = create_app(api_database)
    spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated = app.openapi()["paths"]

    expected = [
        (
            "/api/v1/notify/messages",
            "get",
            get_notify_messages,
            "Notification",
            "Notification.list",
            "notification:read",
            "none",
            "none",
            "200",
        ),
        (
            "/api/v1/notify/messages/{id}/read",
            "post",
            post_notify_messages_by_id_read,
            "Notification",
            "Notification.read",
            "notification:read",
            "low",
            "dispatcher",
            "200",
        ),
        (
            "/api/v1/notify/messages/read-all",
            "post",
            post_notify_messages_read_all,
            "Notification",
            "Notification.read_all",
            "notification:read",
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


def test_notify_messages_auth_csrf_permissions_validation_and_unimplemented_scope(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    admin_name = f"notify-admin-{uuid4().hex[:8]}"
    auditor_name = f"notify-auditor-{uuid4().hex[:8]}"
    purchaser_name = f"notify-purchaser-{uuid4().hex[:8]}"
    ops_name = f"notify-ops-{uuid4().hex[:8]}"

    admin = _make_user(engine, admin_name, roles=("owner_manager",))
    _make_user(engine, auditor_name, roles=("auditor_template",))
    _make_user(engine, purchaser_name, roles=("purchaser",))
    _make_user(engine, ops_name, roles=("operations_manager",))

    with Session(engine, expire_on_commit=False) as session, session.begin():
        msg = _seed_notification(
            session,
            recipient_user_id=admin.user_id,
            kind="channel_test",
            ref_entity=None,
            ref_id=None,
        )
        msg_id = msg.id

    with TestClient(app) as client:
        # 1. 未登录 -> 401
        assert client.get("/api/v1/notify/messages").status_code == 401
        assert client.post(f"/api/v1/notify/messages/{msg_id}/read", json={}).status_code == 401
        assert client.post("/api/v1/notify/messages/read-all", json={}).status_code == 401

        # 2. 无权用户 (auditor_template 不含 notification:read) -> 404
        csrf_auditor = _login(client, auditor_name)
        assert client.get("/api/v1/notify/messages").status_code == 404
        assert (
            client.post(
                f"/api/v1/notify/messages/{msg_id}/read",
                headers={"X-CSRF-Token": csrf_auditor},
                json={},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/notify/messages/read-all",
                headers={"X-CSRF-Token": csrf_auditor},
                json={},
            ).status_code
            == 404
        )

        # 3. Cookie 登录缺 CSRF -> 403 CSRF_INVALID
        csrf_admin = _login(client, admin_name)
        no_csrf_read = client.post(f"/api/v1/notify/messages/{msg_id}/read", json={})
        assert no_csrf_read.status_code == 403
        assert no_csrf_read.json()["code"] == "CSRF_INVALID"
        no_csrf_all = client.post("/api/v1/notify/messages/read-all", json={})
        assert no_csrf_all.status_code == 403
        assert no_csrf_all.json()["code"] == "CSRF_INVALID"

        # 4. extra="forbid" 与不支持 sort -> 422
        for bad_body in ({"unexpected": 1}, {"expectedVersion": -1}):
            r1 = client.post(
                f"/api/v1/notify/messages/{msg_id}/read",
                headers={"X-CSRF-Token": csrf_admin},
                json=bad_body,
            )
            r2 = client.post(
                "/api/v1/notify/messages/read-all",
                headers={"X-CSRF-Token": csrf_admin},
                json=bad_body,
            )
            assert r1.status_code == 422, r1.text
            assert r2.status_code == 422, r2.text
        for bad_sort in ("invalid", "-", "-refId"):
            bad_sort_resp = client.get(f"/api/v1/notify/messages?sort={bad_sort}")
            assert bad_sort_resp.status_code == 422, bad_sort_resp.text

        # 5. 不存在的消息 ID / 非法 UUID -> 404
        assert (
            client.post(
                f"/api/v1/notify/messages/{uuid4()}/read",
                headers={"X-CSRF-Token": csrf_admin},
                json={},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/notify/messages/not-a-uuid/read",
                headers={"X-CSRF-Token": csrf_admin},
                json={},
            ).status_code
            == 404
        )

        # 6. 未实现维度拦截 (purchaser 与 operations_manager 在 3 接口均返回 403)
        for blocked_name in (purchaser_name, ops_name):
            csrf_blocked = _login(client, blocked_name)
            r_list = client.get("/api/v1/notify/messages")
            r_read = client.post(
                f"/api/v1/notify/messages/{msg_id}/read",
                headers={"X-CSRF-Token": csrf_blocked},
                json={},
            )
            r_all = client.post(
                "/api/v1/notify/messages/read-all",
                headers={"X-CSRF-Token": csrf_blocked},
                json={},
            )
            for resp in (r_list, r_read, r_all):
                assert resp.status_code == 403, resp.text
                body = resp.json()
                assert body["code"] == "DATA_SCOPE_DENIED"
                assert body["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"

    engine.dispose()


def test_notify_messages_user_isolation_schema_sort_and_read_all(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    store_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Store(
                id=store_id,
                name="消息测试店铺",
                platform="amazon",
                marketplace="US",
                currency="USD",
            )
        )
    user_a = _make_user(
        engine,
        f"notify-user-a-{uuid4().hex[:8]}",
        roles=("store_operator",),
        store_ids=[store_id],
    )
    user_b = _make_user(
        engine,
        f"notify-user-b-{uuid4().hex[:8]}",
        roles=("store_operator",),
        store_ids=[store_id],
    )

    t0 = datetime(2026, 11, 28, 1, 0, tzinfo=UTC)
    ref_issue_id = str(uuid4())
    with Session(engine, expire_on_commit=False) as session, session.begin():
        a1 = _seed_notification(
            session,
            recipient_user_id=user_a.user_id,
            kind="channel_test",
            status="unread",
            ref_entity=None,
            ref_id=None,
            created_at=t0,
        )
        a2 = _seed_notification(
            session,
            recipient_user_id=user_a.user_id,
            kind="approval",
            status="unread",
            ref_entity="CleansingIssue",
            ref_id=ref_issue_id,
            created_at=t0 + timedelta(minutes=1),
        )
        a3 = _seed_notification(
            session,
            recipient_user_id=user_a.user_id,
            kind="rfq_recorded",
            status="read",
            ref_entity="Rfq",
            ref_id=str(uuid4()),
            read_at=t0 + timedelta(minutes=2),
            created_at=t0 + timedelta(minutes=2),
        )
        b1 = _seed_notification(
            session,
            recipient_user_id=user_b.user_id,
            kind="approval",
            status="unread",
            ref_entity="CleansingIssue",
            ref_id=str(uuid4()),
            created_at=t0 + timedelta(minutes=3),
        )

    with TestClient(app) as client:
        app.dependency_overrides[get_principal] = lambda: user_a

        # 1. GET /messages 严格只看自己的消息 + NotificationMessage 字段严格对齐
        page1 = client.get("/api/v1/notify/messages?page=1&pageSize=2&sort=-createdAt")
        assert page1.status_code == 200, page1.text
        data1 = page1.json()
        assert set(data1.keys()) == {"items", "page", "pageSize", "total"}
        assert data1["page"] == 1
        assert data1["pageSize"] == 2
        assert data1["total"] == 3
        assert [item["messageId"] for item in data1["items"]] == [str(a3.id), str(a2.id)]

        for item in data1["items"]:
            assert set(item.keys()) == {
                "messageId",
                "kind",
                "status",
                "createdAt",
                "refEntity",
                "refId",
            }
            assert item["createdAt"].endswith("+00:00") or item["createdAt"].endswith("Z")

        # refEntity / refId 为空时严禁输出该键
        page2 = client.get("/api/v1/notify/messages?page=2&pageSize=2&sort=-createdAt")
        assert page2.status_code == 200
        assert len(page2.json()["items"]) == 1
        item_a1 = page2.json()["items"][0]
        assert item_a1["messageId"] == str(a1.id)
        assert set(item_a1.keys()) == {"messageId", "kind", "status", "createdAt"}

        # q 搜索与多字段 sort
        q_resp = client.get("/api/v1/notify/messages?q=CleansingIssue&sort=createdAt")
        assert q_resp.status_code == 200
        assert q_resp.json()["total"] == 1
        assert q_resp.json()["items"][0]["refId"] == ref_issue_id

        for valid_sort in ("createdAt", "-createdAt", "status", "-status", "kind", "-kind", "id"):
            s_resp = client.get(f"/api/v1/notify/messages?sort={valid_sort}")
            assert s_resp.status_code == 200, valid_sort

        # 2. user_a 试图读取 user_b 的消息 -> 必返 404, 且不改变 b1 状态
        cross_read = client.post(f"/api/v1/notify/messages/{b1.id}/read")
        assert cross_read.status_code == 404
        with Session(engine) as fresh:
            b1_db = fresh.get(Notification, b1.id)
            assert b1_db is not None and b1_db.status == "unread" and b1_db.read_at is None

        # 3. user_a 兼容无 body 标为已读单条 a1 + 幂等重调安全
        read_a1 = client.post(f"/api/v1/notify/messages/{a1.id}/read")
        assert read_a1.status_code == 200, read_a1.text
        read_a1_body = read_a1.json()
        assert read_a1_body["id"] == str(a1.id)
        assert read_a1_body["status"] == "read"
        assert read_a1_body["approvalId"] is None
        assert read_a1_body["auditLogId"]

        with Session(engine) as fresh:
            a1_db = fresh.get(Notification, a1.id)
            assert a1_db is not None and a1_db.status == "read" and a1_db.read_at is not None
            first_read_at = a1_db.read_at

        reread_a1 = client.post(
            f"/api/v1/notify/messages/{a1.id}/read",
            json={"comment": "重复已读"},
        )
        assert reread_a1.status_code == 200, reread_a1.text
        assert reread_a1.json()["status"] == "read"
        with Session(engine) as fresh:
            a1_db2 = fresh.get(Notification, a1.id)
            assert a1_db2 is not None and a1_db2.read_at == first_read_at

        # 4. user_a 调用 read-all: 仅将 a2 置为 read, 写唯一 1 条 AuditLog 与汇总事件, 不影响 b1
        read_all_resp = client.post(
            "/api/v1/notify/messages/read-all",
            headers={"X-Request-ID": "req-notify-read-all"},
            json={"reason": "全部标为已读"},
        )
        assert read_all_resp.status_code == 200, read_all_resp.text
        read_all_body = read_all_resp.json()
        assert read_all_body["status"] == "read"
        assert read_all_body["approvalId"] is None
        assert read_all_body["updatedCount"] == 1
        assert read_all_body["auditLogId"]

        with Session(engine) as fresh:
            a2_db = fresh.get(Notification, a2.id)
            b1_db = fresh.get(Notification, b1.id)
            assert a2_db is not None and a2_db.status == "read" and a2_db.read_at is not None
            assert b1_db is not None and b1_db.status == "unread" and b1_db.read_at is None

            read_all_audits = list(
                fresh.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "Notification.read_all",
                        AuditLog.request_id == "req-notify-read-all",
                    )
                )
            )
            assert len(read_all_audits) == 1
            read_all_events = list(
                fresh.scalars(
                    select(EntityEvent).where(
                        EntityEvent.event_type == "notification.read_all.done",
                        EntityEvent.entity_id == str(read_all_audits[0].id),
                    )
                )
            )
            assert len(read_all_events) == 1
            assert read_all_events[0].payload_json["updatedCount"] == 1
            assert read_all_events[0].payload_json["messageIds"] == [str(a2.id)]

        # user_b 仍能看到自己的 1 条未读消息
        app.dependency_overrides[get_principal] = lambda: user_b
        b_list = client.get("/api/v1/notify/messages")
        assert b_list.status_code == 200
        assert b_list.json()["total"] == 1
        assert b_list.json()["items"][0]["messageId"] == str(b1.id)
        assert b_list.json()["items"][0]["status"] == "unread"

    engine.dispose()


def test_escalate_creates_real_notification_and_undo_cleans_unread_notification(
    api_database: str,
) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine

    uploader_name = f"notify-uploader-{uuid4().hex[:8]}"
    handler_name = f"notify-handler-{uuid4().hex[:8]}"
    uploader_principal = _make_user(engine, uploader_name, roles=("owner_manager",))
    handler_principal = _make_user(
        engine,
        handler_name,
        roles=("owner_manager",),
        permissions=("integration:import", "agent_suggestion:create"),
    )

    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        batch = ImportBatch(
            id=uuid4(),
            connector_id="orders",
            connector_version="v1",
            file_name="notify-escalate.csv",
            file_sha256=uuid4().hex + "b" * 32,
            imported_at=now,
            row_count=1,
            status="cleansed",
            error_count=1,
            kind="order",
            mapping_rule_version="v1",
            created_by=uploader_principal.user_id,
            received_at=now,
            landed_count=1,
            quarantined_count=1,
            counts_json={"landed": 1, "valid": 0, "duplicate": 0, "quarantined": 1, "projected": 0},
        )
        session.add(batch)
        session.flush()
        raw = RawRow(
            batch_id=batch.id,
            row_no=1,
            payload_json={"sku": "BAD-SKU"},
            sha256="b" * 64,
            received_at=now,
        )
        session.add(raw)
        session.flush()
        issue = CleansingIssue(
            id=uuid4(),
            batch_id=batch.id,
            raw_record_id=raw.id,
            row_no=1,
            kind="invalid",
            field="sku",
            message="SKU 无法映射",
            suggestion_json={"sku": "BAD-SKU"},
            status="open",
            money_impact=False,
            created_at=now,
        )
        session.add(issue)
        batch_id = batch.id
        issue_id = issue.id

        # 另预置一条与不同 transferId 关联的旧未读通知, 撤销本次 escalate 时不得误删
        other_notif = _seed_notification(
            session,
            recipient_user_id=uploader_principal.user_id,
            kind="approval",
            status="unread",
            ref_entity="CleansingIssue",
            ref_id=str(issue_id),
            payload_json={
                "transferId": str(uuid4()),
                "batchId": str(batch_id),
                "reason": "历史转交",
            },
        )
        other_notif_id = other_notif.id

    with TestClient(app) as client:
        # 1. handler(或 Agent) 发起 escalate 转交给批次上传人
        csrf_handler = _login(client, handler_name)
        esc_resp = client.post(
            f"/api/v1/ingest/batches/{batch_id}/issues/{issue_id}/escalate",
            json={
                "reason": "请核对 SKU 映射",
                "attempts": [{"action": "补映射", "result": "未命中"}],
                "evidence": [{"rowNo": 1}],
                "suggestion": {"next": "人工确认"},
                "expectedVersion": 0,
            },
            headers={"X-CSRF-Token": csrf_handler, "Idempotency-Key": "esc-notify-1"},
        )
        assert esc_resp.status_code == 200, esc_resp.text
        esc_body = esc_resp.json()
        assert esc_body["status"] == "escalated"
        assert esc_body["assigneeUserId"] == str(uploader_principal.user_id)
        transfer_id = esc_body["transferId"]
        undo_id = esc_body["undoId"]

        with Session(engine) as fresh:
            transfer = fresh.get(CleansingIssueTransfer, UUID(transfer_id))
            assert transfer is not None
            assert transfer.assignee_user_id == uploader_principal.user_id

        # 2. 执行转交的非上传人看不到上传人的待办通知
        handler_list = client.get("/api/v1/notify/messages")
        assert handler_list.status_code == 200
        assert handler_list.json()["total"] == 0

        # 3. 批次上传人通过 GET /notify/messages 真实查到 kind="approval" 通知
        _login(client, uploader_name)
        up_list = client.get("/api/v1/notify/messages")
        assert up_list.status_code == 200, up_list.text
        items = up_list.json()["items"]
        assert up_list.json()["total"] == 2
        created_notifs = [item for item in items if item["messageId"] != str(other_notif_id)]
        assert len(created_notifs) == 1
        notif_item = created_notifs[0]
        assert notif_item["kind"] == "approval"
        assert notif_item["status"] == "unread"
        assert notif_item["refEntity"] == "CleansingIssue"
        assert notif_item["refId"] == str(issue_id)
        escalated_notif_id = UUID(notif_item["messageId"])

        with Session(engine) as fresh:
            notif_row = fresh.get(Notification, escalated_notif_id)
            assert notif_row is not None
            assert notif_row.payload_json == {
                "transferId": transfer_id,
                "batchId": str(batch_id),
                "reason": "请核对 SKU 映射",
            }

        # 4. 24h 内撤销 CleansingIssue.escalate -> 同步清理关联本次 transferId 的未读通知
        app.dependency_overrides[get_principal] = lambda: handler_principal
        undo_resp = client.post(
            f"/api/v1/agent/suggestions/{undo_id}/undo",
            headers={"Idempotency-Key": "undo-esc-notify-1"},
        )
        assert undo_resp.status_code == 200, undo_resp.text
        assert undo_resp.json()["undone"] is True
        app.dependency_overrides.pop(get_principal, None)

        with Session(engine) as fresh:
            issue_db = fresh.get(CleansingIssue, issue_id)
            assert issue_db is not None
            assert issue_db.status == "open"
            assert issue_db.handler is None
            assert issue_db.assignee_user_id is None
            assert issue_db.escalation_json is None
            assert fresh.get(Notification, escalated_notif_id) is None
            assert fresh.get(Notification, other_notif_id) is not None

        # 上传人再次查询仅剩非本次撤销的旧通知
        _login(client, uploader_name)
        up_list_after = client.get("/api/v1/notify/messages")
        assert up_list_after.status_code == 200
        assert [item["messageId"] for item in up_list_after.json()["items"]] == [
            str(other_notif_id)
        ]

    engine.dispose()


def test_notify_messages_low_risk_ai_idempotency_revocation_and_audit(api_database: str) -> None:
    app = create_app(api_database)
    engine = app.state.database_engine
    user_a = _make_user(engine, f"notify-ai-a-{uuid4().hex[:8]}", roles=("owner_manager",))
    user_b = _make_user(engine, f"notify-ai-b-{uuid4().hex[:8]}", roles=("owner_manager",))
    agent_a = Principal(
        user_id=user_a.user_id,
        roles=user_a.roles,
        actor_type=ActorType.AGENT,
        agent_id="notify-agent-1",
        on_behalf_of=user_a.user_id,
    )

    with Session(engine, expire_on_commit=False) as session, session.begin():
        a1 = _seed_notification(session, recipient_user_id=user_a.user_id, kind="approval")
        a2 = _seed_notification(session, recipient_user_id=user_a.user_id, kind="replenishment")
        b1 = _seed_notification(session, recipient_user_id=user_b.user_id, kind="approval")

    with TestClient(app) as client:
        # 1. low 风险 AI (Agent) 可直接标记单条 read + 幂等回放 + 同键不同体 409
        app.dependency_overrides[get_principal] = lambda: agent_a
        ai_read = client.post(
            f"/api/v1/notify/messages/{a1.id}/read",
            headers={"Idempotency-Key": "notify-read-idem-1", "X-Request-ID": "req-notify-ai-read"},
            json={"comment": "AI 标已读"},
        )
        assert ai_read.status_code == 200, ai_read.text
        ai_read_data = ai_read.json()
        assert ai_read_data["status"] == "read"
        assert ai_read_data["approvalId"] is None
        assert ai_read_data["version"] == 1

        replay_read = client.post(
            f"/api/v1/notify/messages/{a1.id}/read",
            headers={"Idempotency-Key": "notify-read-idem-1"},
            json={"comment": "AI 标已读"},
        )
        assert replay_read.status_code == 200
        assert replay_read.json() == ai_read_data

        conflict_read = client.post(
            f"/api/v1/notify/messages/{a1.id}/read",
            headers={"Idempotency-Key": "notify-read-idem-1"},
            json={"comment": "另一条注释"},
        )
        assert conflict_read.status_code == 409
        assert conflict_read.json()["code"] == "IDEMPOTENCY_CONFLICT"

        # 2. AI 不可读他人消息 -> 404
        assert client.post(f"/api/v1/notify/messages/{b1.id}/read").status_code == 404

        # 3. low 风险 AI (Agent) 可直接执行 read-all + 幂等回放 + 同键不同体 409
        ai_all = client.post(
            "/api/v1/notify/messages/read-all",
            headers={"Idempotency-Key": "notify-all-idem-1", "X-Request-ID": "req-notify-ai-all"},
            json={"reason": "AI 全部已读"},
        )
        assert ai_all.status_code == 200, ai_all.text
        ai_all_data = ai_all.json()
        assert ai_all_data["status"] == "read"
        assert ai_all_data["approvalId"] is None
        assert ai_all_data["updatedCount"] == 1

        replay_all = client.post(
            "/api/v1/notify/messages/read-all",
            headers={"Idempotency-Key": "notify-all-idem-1"},
            json={"reason": "AI 全部已读"},
        )
        assert replay_all.status_code == 200
        assert replay_all.json() == ai_all_data

        conflict_all = client.post(
            "/api/v1/notify/messages/read-all",
            headers={"Idempotency-Key": "notify-all-idem-1"},
            json={"reason": "修改原因"},
        )
        assert conflict_all.status_code == 409
        assert conflict_all.json()["code"] == "IDEMPOTENCY_CONFLICT"

        # 4. 他人 (及被代表人本人) 同键各自独立执行, 看不到 Agent 结果
        app.dependency_overrides[get_principal] = lambda: user_a
        hum_all = client.post(
            "/api/v1/notify/messages/read-all",
            headers={"Idempotency-Key": "notify-all-idem-1", "X-Request-ID": "req-notify-hum-all"},
            json={"reason": "AI 全部已读"},
        )
        assert hum_all.status_code == 200
        assert hum_all.json()["auditLogId"] != ai_all_data["auditLogId"]
        assert hum_all.json()["updatedCount"] == 0

        app.dependency_overrides[get_principal] = lambda: user_b
        b_all = client.post(
            "/api/v1/notify/messages/read-all",
            headers={"Idempotency-Key": "notify-all-idem-1"},
            json={"reason": "AI 全部已读"},
        )
        assert b_all.status_code == 200
        assert b_all.json()["auditLogId"] != ai_all_data["auditLogId"]
        assert b_all.json()["updatedCount"] == 1

        # 5. 撤回 user_a 权限后, 同键回放返回 404
        with Session(engine, expire_on_commit=False) as session, session.begin():
            for ur in session.scalars(select(UserRole).where(UserRole.user_id == user_a.user_id)):
                session.delete(ur)
        user_a_no_role = Principal(user_id=user_a.user_id, roles=frozenset())
        app.dependency_overrides[get_principal] = lambda: user_a_no_role
        assert (
            client.post(
                f"/api/v1/notify/messages/{a1.id}/read",
                headers={"Idempotency-Key": "notify-read-idem-1"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/notify/messages/read-all",
                headers={"Idempotency-Key": "notify-all-idem-1"},
            ).status_code
            == 404
        )

    # 6. 全新 Session 核验审计、版本与事件
    with Session(engine) as fresh:
        a1_db = fresh.get(Notification, a1.id)
        a2_db = fresh.get(Notification, a2.id)
        b1_db = fresh.get(Notification, b1.id)
        assert a1_db is not None and a1_db.status == "read"
        assert a2_db is not None and a2_db.status == "read"
        assert b1_db is not None and b1_db.status == "read"

        ai_read_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "Notification",
                AuditLog.action == "Notification.read",
                AuditLog.request_id == "req-notify-ai-read",
            )
        )
        assert ai_read_audit is not None
        assert ai_read_audit.actor_type == "agent"
        assert ai_read_audit.on_behalf_of == str(user_a.user_id)

        ai_all_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.target_type == "Notification",
                AuditLog.action == "Notification.read_all",
                AuditLog.request_id == "req-notify-ai-all",
            )
        )
        assert ai_all_audit is not None
        assert ai_all_audit.actor_type == "agent"
        assert ai_all_audit.on_behalf_of == str(user_a.user_id)

        ver_count = fresh.scalar(
            select(func.count())
            .select_from(EntityVersion)
            .where(
                EntityVersion.entity_type == "Notification",
                EntityVersion.entity_id == str(a1.id),
            )
        )
        assert ver_count == 1

        read_events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(EntityEvent.entity_type == "Notification")
            )
        )
        assert read_events.count("notification.read") == 1
        assert read_events.count("notification.read_all.done") == 3

    engine.dispose()
