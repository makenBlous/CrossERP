"""Stage 8B P4-01 包级安全红线测试: 委托通行证实时作废、静默续签、子智能体收窄与流式闭环。"""

# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.agent.crypto import DEFAULT_MODEL_CONFIG_AAD, SecretKeyRing
from crosserp.agent.guard import (
    BUILTIN_INPROCESS_TOOLS,
    CrossErpGuardMiddleware,
    DelegationManager,
    ToolRegistryValidator,
    get_ai_mode,
    set_ai_mode,
)
from crosserp.agent.worker_adapter import (
    DeterministicWorkerAdapter,
    WorkerRunRequest,
    save_checkpoint_optimistic,
)
from crosserp.api.errors import APIError, ErrorCode
from crosserp.auth.roles import Role
from crosserp.auth.sessions import _digest as hash_session_token
from crosserp.auth.sessions import create_session, revoke_session
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.migrate import downgrade_base, upgrade_head
from crosserp.db.repo.users import create_user, grant_role
from crosserp.db.schema import (
    AgentCheckpoint,
    AgentRun,
    AgentRunStep,
    AgentStoreScope,
    AgentThread,
    AgentWarehouseScope,
    AppUser,
    Delegation,
    IamPermissionOverride,
    LlmCall,
    LlmToolCall,
    ModelConfigRecord,
    Store,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.db.session import make_engine, sqlite_file_url
from crosserp.iam.service import IAMService
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import DefaultPermissionService
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app
from tests.agent.fake_openai_sse import FakeOpenAISSE

_TEST_PASSWORD = "P4-guard-test-password-123!"


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, Engine]]:
    """构造完全隔离的 SQLite 库并绑定只读 agent_session 环境变量。"""
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path))
    url = sqlite_file_url(tmp_path / "p4_delegation_guard.db")
    monkeypatch.setenv("CROSSERP_AGENT_DATABASE_URL", url)
    upgrade_head(url)
    engine = make_engine(url)
    try:
        yield url, engine
    finally:
        engine.dispose()
        downgrade_base(url)


@pytest.fixture
def p4_client(isolated_db: tuple[str, Engine]) -> Iterator[TestClient]:
    """基于隔离库构建 FastAPI TestClient。"""
    url, _ = isolated_db
    with TestClient(create_app(url)) as client:
        yield client


def _fastapi_app(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _db_engine(client: TestClient) -> Engine:
    return cast(Engine, _fastapi_app(client).state.database_engine)


def _seed_user(
    session: Session, username: str, role: Role | str, *, password: str = _TEST_PASSWORD
) -> AppUser:
    user = create_user(session, username=username, password=password, roles=())
    if isinstance(role, Role):
        grant_role(session, user.id, role)
    else:
        session.add(UserRole(user_id=user.id, role=role, granted_at=datetime.now(UTC)))
    session.flush()
    return user


def _login(client: TestClient, username: str, *, password: str = _TEST_PASSWORD) -> tuple[str, str]:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    raw_session = client.cookies.get("crosserp_session")
    csrf = client.cookies.get("crosserp_csrf")
    assert raw_session is not None and csrf is not None
    return raw_session, csrf


def _install_model_config(engine: Engine, *, base_url: str, model: str = "fake-gpt-4o") -> None:
    _, ciphertext = SecretKeyRing.from_env().encrypt(
        "sk-fake-p4-guard-secret", aad=DEFAULT_MODEL_CONFIG_AAD
    )
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        existing = session.scalar(
            select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
        )
        if existing is None:
            session.add(
                ModelConfigRecord(
                    id=uuid4(),
                    config_key="default",
                    base_url=base_url,
                    model=model,
                    api_key_ciphertext=ciphertext,
                    masked_api_key="sk-f****cret",
                    key_version="v1",
                    temperature_text="0.1",
                    max_tokens=1024,
                    revision=1,
                    last_test_at=now,
                    last_test_ok=True,
                    updated_by=None,
                    updated_at=now,
                )
            )
        else:
            existing.base_url = base_url
            existing.model = model
            existing.api_key_ciphertext = ciphertext
            existing.updated_at = now


def _seed_thread_and_run(
    session: Session,
    *,
    user: AppUser,
    session_id: str,
    scopes: list[str],
) -> tuple[AgentThread, AgentRun, Delegation]:
    now = datetime.now(UTC)
    thread = AgentThread(
        id=uuid4(),
        user_id=user.id,
        title="多步工具调用守卫线程",
        page_context_json={"page": "G01"},
        last_message_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(thread)
    session.flush()
    delegation = DelegationManager.issue_or_renew(
        session,
        user=user,
        session_id=session_id,
        thread_id=str(thread.id),
        run_id=None,
        scopes=scopes,
        max_autonomy="L3",
        ttl_minutes=60,
    )
    run = AgentRun(
        id=uuid4(),
        thread_id=thread.id,
        user_id=user.id,
        delegation_id=delegation.id,
        status="running",
        question="检查多步工具守卫",
        answer=None,
        initiator_json={"userId": str(user.id), "role": "admin"},
        page_context_json={"page": "G01"},
        error_code=None,
        error_message=None,
        version=1,
        started_at=now,
        finished_at=None,
        created_at=now,
        updated_at=now,
    )
    session.add(run)
    delegation.run_id = str(run.id)
    session.flush()
    return thread, run, delegation


def test_delegation_revoked_mid_chain_on_four_events_and_silent_renew(
    p4_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """实证 4 类事件在多步工具调用链中间实时阻断后续调用，并验证权限变化后下次消息静默续签。"""
    engine = _db_engine(p4_client)
    iam = IAMService(engine)
    perm_service = DefaultPermissionService(iam)

    with Session(engine) as session, session.begin():
        admin_user = _seed_user(session, "p4-guard-admin", Role.ADMIN)
        other_user = _seed_user(session, "p4-guard-other", Role.OPERATOR)
        admin_id = admin_user.id
        other_id = other_user.id

    original_check = CrossErpGuardMiddleware.check_before_call

    # 1) a) 登出 (revoke_session -> 401 SESSION_EXPIRED) 在两轮工具调用链中间立即阻断
    with FakeOpenAISSE(
        reply_text="不应到达第二轮",
        tool_call_name="crosserp_describe",
        tool_call_args={"entity": "AgentSuggestion"},
    ) as fake_llm:
        _install_model_config(engine, base_url=fake_llm.base_url, model="fake-guard-v1")

        with Session(engine) as session, session.begin():
            user_row = session.get(AppUser, admin_id)
            assert user_row is not None
            sess_a = create_session(session, user_row, ip="127.0.0.1", user_agent="pytest", hours=2)
            principal_a = Principal(
                user_id=admin_id,
                roles=frozenset({Role.ADMIN.value}),
                session_id=hash_session_token(sess_a.value),
                actor_type=ActorType.AGENT,
                agent_id="guard-mid-agent",
                on_behalf_of=admin_id,
                channel="web",
            )
            scopes = sorted(perm_service.current_permissions(principal_a))
            thread_a, run_a, dlg_a = _seed_thread_and_run(
                session,
                user=user_row,
                session_id=hash_session_token(sess_a.value),
                scopes=scopes,
            )
            dlg_a_id = dlg_a.id
            thread_a_id = thread_a.id
            run_a_id = run_a.id
            raw_token_a = sess_a.value

        calls_a = 0

        def hook_logout(
            sess: Session,
            *,
            permission_service: DefaultPermissionService,
            principal: Principal,
            delegation_id: UUID,
            raw_session_token: str | None,
            required_permission: str | None,
        ) -> Any:
            nonlocal calls_a
            calls_a += 1
            # 第 1 次在 adapter 入口放行、第 2 次在 round 0 循环入口放行；
            # 第 3 次恰在收到第 1 轮 SSE tool_calls 后、即将调用 _invoke_inprocess_tool 前触发登出！
            if calls_a == 3:
                revoke_session(sess, raw_token_a)
                sess.flush()
            return original_check(
                sess,
                permission_service=permission_service,
                principal=principal,
                delegation_id=delegation_id,
                raw_session_token=raw_session_token,
                required_permission=required_permission,
            )

        monkeypatch.setattr(CrossErpGuardMiddleware, "check_before_call", staticmethod(hook_logout))
        with Session(engine) as session:
            with pytest.raises(APIError) as exc_logout:
                DeterministicWorkerAdapter().execute(
                    session,
                    principal=principal_a,
                    permission_service=perm_service,
                    req=WorkerRunRequest(
                        run_id=run_a_id,
                        thread_id=thread_a_id,
                        delegation_id=dlg_a_id,
                        question="请查实体",
                        page_context={},
                        raw_session_token=raw_token_a,
                        model_override=None,
                    ),
                    on_delta=None,
                )
            session.commit()
        monkeypatch.undo()

        assert exc_logout.value.status_code == 401
        assert exc_logout.value.code is ErrorCode.SESSION_EXPIRED
        assert len(fake_llm.received_requests) == 1  # 第 2 轮被彻底阻断
        with Session(engine) as session:
            dlg_row = session.get(Delegation, dlg_a_id)
            assert dlg_row is not None
            assert dlg_row.status == "revoked"
            assert dlg_row.revoke_reason == "logout"

    # 2) b) 切换账号 (principal 变更 -> 401 DELEGATION_INVALID / switch_account)
    with FakeOpenAISSE(
        reply_text="不应到达第二轮",
        tool_call_name="crosserp_describe",
        tool_call_args={"entity": "AgentSuggestion"},
    ) as fake_llm:
        _install_model_config(engine, base_url=fake_llm.base_url, model="fake-guard-v1")

        with Session(engine) as session, session.begin():
            user_row = session.get(AppUser, admin_id)
            assert user_row is not None
            sess_b = create_session(session, user_row, ip="127.0.0.1", user_agent="pytest", hours=2)
            principal_b_orig = Principal(
                user_id=admin_id,
                roles=frozenset({Role.ADMIN.value}),
                session_id=hash_session_token(sess_b.value),
                actor_type=ActorType.AGENT,
                agent_id="guard-mid-agent",
                on_behalf_of=admin_id,
                channel="web",
            )
            principal_switched = Principal(
                user_id=other_id,
                roles=frozenset({Role.OPERATOR.value}),
                session_id=hash_session_token(sess_b.value),
                actor_type=ActorType.AGENT,
                agent_id="guard-mid-agent",
                on_behalf_of=other_id,
                channel="web",
            )
            thread_b, run_b, dlg_b = _seed_thread_and_run(
                session,
                user=user_row,
                session_id=hash_session_token(sess_b.value),
                scopes=sorted(perm_service.current_permissions(principal_b_orig)),
            )
            dlg_b_id = dlg_b.id
            thread_b_id = thread_b.id
            run_b_id = run_b.id
            raw_token_b = sess_b.value

        calls_b = 0

        def hook_switch(
            sess: Session,
            *,
            permission_service: DefaultPermissionService,
            principal: Principal,
            delegation_id: UUID,
            raw_session_token: str | None,
            required_permission: str | None,
        ) -> Any:
            nonlocal calls_b
            calls_b += 1
            active_principal = principal_switched if calls_b == 3 else principal
            return original_check(
                sess,
                permission_service=permission_service,
                principal=active_principal,
                delegation_id=delegation_id,
                raw_session_token=raw_session_token,
                required_permission=required_permission,
            )

        monkeypatch.setattr(CrossErpGuardMiddleware, "check_before_call", staticmethod(hook_switch))
        with Session(engine) as session:
            with pytest.raises(APIError) as exc_switch:
                DeterministicWorkerAdapter().execute(
                    session,
                    principal=principal_b_orig,
                    permission_service=perm_service,
                    req=WorkerRunRequest(
                        run_id=run_b_id,
                        thread_id=thread_b_id,
                        delegation_id=dlg_b_id,
                        question="切换账号后中断",
                        page_context={},
                        raw_session_token=raw_token_b,
                        model_override=None,
                    ),
                    on_delta=None,
                )
            session.commit()
        monkeypatch.undo()

        assert exc_switch.value.status_code == 401
        assert exc_switch.value.code is ErrorCode.DELEGATION_INVALID
        assert len(fake_llm.received_requests) == 1
        with Session(engine) as session:
            dlg_row = session.get(Delegation, dlg_b_id)
            assert dlg_row is not None
            assert dlg_row.status == "revoked"
            assert dlg_row.revoke_reason == "switch_account"

    # 3) c) 权限变化 (permission_version 递增 -> 404 PERMISSIONS_CHANGED) 在多步链中阻断
    with FakeOpenAISSE(
        reply_text="不应到达第二轮",
        tool_call_name="crosserp_describe",
        tool_call_args={"entity": "AgentSuggestion"},
    ) as fake_llm:
        _install_model_config(engine, base_url=fake_llm.base_url, model="fake-guard-v1")

        with Session(engine) as session, session.begin():
            user_row = session.get(AppUser, admin_id)
            assert user_row is not None
            sess_c = create_session(session, user_row, ip="127.0.0.1", user_agent="pytest", hours=2)
            principal_c = Principal(
                user_id=admin_id,
                roles=frozenset({Role.ADMIN.value}),
                session_id=hash_session_token(sess_c.value),
                actor_type=ActorType.AGENT,
                agent_id="guard-mid-agent",
                on_behalf_of=admin_id,
                channel="web",
            )
            thread_c, run_c, dlg_c = _seed_thread_and_run(
                session,
                user=user_row,
                session_id=hash_session_token(sess_c.value),
                scopes=sorted(perm_service.current_permissions(principal_c)),
            )
            dlg_c_id = dlg_c.id
            thread_c_id = thread_c.id
            run_c_id = run_c.id
            raw_token_c = sess_c.value

        calls_c = 0

        def hook_perm_change(
            sess: Session,
            *,
            permission_service: DefaultPermissionService,
            principal: Principal,
            delegation_id: UUID,
            raw_session_token: str | None,
            required_permission: str | None,
        ) -> Any:
            nonlocal calls_c
            calls_c += 1
            if calls_c == 3:
                u = sess.get(AppUser, admin_id)
                assert u is not None
                u.permission_version = int(u.permission_version) + 1
                sess.flush()
            return original_check(
                sess,
                permission_service=permission_service,
                principal=principal,
                delegation_id=delegation_id,
                raw_session_token=raw_session_token,
                required_permission=required_permission,
            )

        monkeypatch.setattr(
            CrossErpGuardMiddleware, "check_before_call", staticmethod(hook_perm_change)
        )
        with Session(engine) as session:
            with pytest.raises(APIError) as exc_perm:
                DeterministicWorkerAdapter().execute(
                    session,
                    principal=principal_c,
                    permission_service=perm_service,
                    req=WorkerRunRequest(
                        run_id=run_c_id,
                        thread_id=thread_c_id,
                        delegation_id=dlg_c_id,
                        question="权限变化后中断",
                        page_context={},
                        raw_session_token=raw_token_c,
                        model_override=None,
                    ),
                    on_delta=None,
                )
            session.commit()
        monkeypatch.undo()

        assert exc_perm.value.status_code == 404
        assert exc_perm.value.code is ErrorCode.PERMISSIONS_CHANGED
        assert len(fake_llm.received_requests) == 1
        with Session(engine) as session:
            dlg_row = session.get(Delegation, dlg_c_id)
            assert dlg_row is not None
            assert dlg_row.status == "revoked"
            assert dlg_row.revoke_reason == "permission_changed"

    # 4) d) 关闭 AI (set_ai_mode -> 409 AI_MODE_OFF, 活跃通行证立刻变为 revoked/ai_off)
    with FakeOpenAISSE(
        reply_text="不应到达第二轮",
        tool_call_name="crosserp_describe",
        tool_call_args={"entity": "AgentSuggestion"},
    ) as fake_llm:
        _install_model_config(engine, base_url=fake_llm.base_url, model="fake-guard-v1")

        with Session(engine) as session, session.begin():
            user_row = session.get(AppUser, admin_id)
            assert user_row is not None
            sess_d = create_session(session, user_row, ip="127.0.0.1", user_agent="pytest", hours=2)
            principal_d = Principal(
                user_id=admin_id,
                roles=frozenset({Role.ADMIN.value}),
                session_id=hash_session_token(sess_d.value),
                actor_type=ActorType.AGENT,
                agent_id="guard-mid-agent",
                on_behalf_of=admin_id,
                channel="web",
            )
            thread_d, run_d, dlg_d = _seed_thread_and_run(
                session,
                user=user_row,
                session_id=hash_session_token(sess_d.value),
                scopes=sorted(perm_service.current_permissions(principal_d)),
            )
            dlg_d_id = dlg_d.id
            thread_d_id = thread_d.id
            run_d_id = run_d.id
            raw_token_d = sess_d.value

        calls_d = 0

        def hook_ai_off(
            sess: Session,
            *,
            permission_service: DefaultPermissionService,
            principal: Principal,
            delegation_id: UUID,
            raw_session_token: str | None,
            required_permission: str | None,
        ) -> Any:
            nonlocal calls_d
            calls_d += 1
            if calls_d == 3:
                set_ai_mode(sess, "off", updated_by=admin_id)
            return original_check(
                sess,
                permission_service=permission_service,
                principal=principal,
                delegation_id=delegation_id,
                raw_session_token=raw_session_token,
                required_permission=required_permission,
            )

        monkeypatch.setattr(CrossErpGuardMiddleware, "check_before_call", staticmethod(hook_ai_off))
        with Session(engine) as session:
            with pytest.raises(APIError) as exc_off:
                DeterministicWorkerAdapter().execute(
                    session,
                    principal=principal_d,
                    permission_service=perm_service,
                    req=WorkerRunRequest(
                        run_id=run_d_id,
                        thread_id=thread_d_id,
                        delegation_id=dlg_d_id,
                        question="关闭 AI 中断",
                        page_context={},
                        raw_session_token=raw_token_d,
                        model_override=None,
                    ),
                    on_delta=None,
                )
            session.commit()
        monkeypatch.undo()

        assert exc_off.value.status_code == 409
        assert exc_off.value.code is ErrorCode.AI_MODE_OFF
        assert len(fake_llm.received_requests) == 1
        with Session(engine) as session:
            assert get_ai_mode(session) == "off"
            dlg_row = session.get(Delegation, dlg_d_id)
            assert dlg_row is not None
            assert dlg_row.status == "revoked"
            assert dlg_row.revoke_reason == "ai_off"

        with Session(engine) as session, session.begin():
            set_ai_mode(session, "normal", updated_by=admin_id)

    # 5) 端到端 HTTP：IAMService 变更导致 AppUser.permission_version 递增后，
    #    旧通行证失效 (404 PERMISSIONS_CHANGED)，合法会话下一条消息静默续签！
    with FakeOpenAISSE(
        reply_text="静默续签并完成查询",
        tool_call_name="crosserp_describe",
        tool_call_args={"entity": "AgentSuggestion"},
    ) as fake_llm:
        _install_model_config(engine, base_url=fake_llm.base_url, model="fake-guard-v1")
        raw_cookie, csrf = _login(p4_client, "p4-guard-admin")

        thread_resp = p4_client.post(
            "/api/v1/agent/threads",
            json={"title": "静默续签验证"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "p4-renew-thread"},
        )
        assert thread_resp.status_code == 201, thread_resp.text
        http_thread_id = thread_resp.json()["id"]

        msg1 = p4_client.post(
            f"/api/v1/agent/threads/{http_thread_id}/messages",
            json={
                "content": "首轮查询",
                "initiator": {"userId": str(admin_id), "role": "admin"},
                "stream": False,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "p4-renew-msg-1"},
        )
        assert msg1.status_code == 200, msg1.text
        delegation_1_id = UUID(msg1.json()["delegationId"])

        epoch_before = iam.permission_version(admin_id)
        with Session(engine) as session:
            dlg_1 = session.get(Delegation, delegation_1_id)
            assert dlg_1 is not None
            assert dlg_1.status == "active"
            assert int(dlg_1.permissions_epoch) == epoch_before

        # 通过 IAMService 变更权限，真实递增 AppUser.permission_version
        iam.set_override(
            admin_id,
            "profit:read",
            effect="allow",
            reason="触发 permission_version 递增并作废旧通行证",
        )
        epoch_after = iam.permission_version(admin_id)
        assert epoch_after == epoch_before + 1

        # 旧通行证立刻触发 404 PERMISSIONS_CHANGED
        with Session(engine) as session:
            with pytest.raises(APIError) as exc_stale:
                CrossErpGuardMiddleware.check_before_call(
                    session,
                    permission_service=perm_service,
                    principal=Principal(
                        user_id=admin_id,
                        roles=frozenset({Role.ADMIN.value}),
                        session_id=hash_session_token(raw_cookie),
                        actor_type=ActorType.AGENT,
                        agent_id="http-worker",
                        on_behalf_of=admin_id,
                        channel="web",
                    ),
                    delegation_id=delegation_1_id,
                    raw_session_token=raw_cookie,
                    required_permission=None,
                )
            session.commit()
        assert exc_stale.value.status_code == 404
        assert exc_stale.value.code is ErrorCode.PERMISSIONS_CHANGED

        # 同一合法会话无需重新登录，直接发送下一条消息完成静默续签
        msg2 = p4_client.post(
            f"/api/v1/agent/threads/{http_thread_id}/messages",
            json={
                "content": "权限变更后下一条消息",
                "initiator": {"userId": str(admin_id), "role": "admin"},
                "stream": False,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "p4-renew-msg-2"},
        )
        assert msg2.status_code == 200, msg2.text
        delegation_2_id = UUID(msg2.json()["delegationId"])
        assert delegation_2_id != delegation_1_id

        with Session(engine) as session:
            old_dlg = session.get(Delegation, delegation_1_id)
            new_dlg = session.get(Delegation, delegation_2_id)
            assert old_dlg is not None and old_dlg.status == "revoked"
            assert old_dlg.revoke_reason == "permission_changed"
            assert new_dlg is not None and new_dlg.status == "active"
            assert int(new_dlg.permissions_epoch) == epoch_after


def test_subagent_cannot_escalate_and_scope_narrowed_with_ai_off_blocks_all(
    p4_client: TestClient,
) -> None:
    """实证子智能体不可扩权、AgentStoreScope/AgentWarehouseScope 双受限与 ai_mode=off 全阻断。"""
    engine = _db_engine(p4_client)
    iam = IAMService(engine)
    perm_service = DefaultPermissionService(iam)

    with Session(engine) as session, session.begin():
        granter = _seed_user(session, "p4-sub-granter", Role.ADMIN)
        op_user = _seed_user(session, "p4-sub-op", "store_operator")
        now = datetime.now(UTC)
        session.add(UserRole(user_id=op_user.id, role="warehouse_logistics", granted_at=now))
        # 为测试用户补齐所需业务与智能体建议权限
        for perm_name in (
            "system:read",
            "agent_tool:read",
            "agent_tool:write",
            "agent_suggestion:create",
        ):
            session.add(
                IamPermissionOverride(
                    user_id=op_user.id,
                    permission=perm_name,
                    effect="allow",
                    reason="p4 subagent scope test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        store_1 = Store(
            id=uuid4(), platform="amazon", marketplace="US", name="SubStore1", currency="USD"
        )
        store_2 = Store(
            id=uuid4(), platform="amazon", marketplace="DE", name="SubStore2", currency="EUR"
        )
        wh_1 = Warehouse(
            id=uuid4(),
            name="SubWh1",
            kind="fba",
            country="US",
            owner=None,
            status="active",
            version=1,
            created_by=granter.id,
            created_at=now,
            updated_at=now,
        )
        wh_2 = Warehouse(
            id=uuid4(),
            name="SubWh2",
            kind="3pl",
            country="DE",
            owner=None,
            status="active",
            version=1,
            created_by=granter.id,
            created_at=now,
            updated_at=now,
        )
        session.add_all([store_1, store_2, wh_1, wh_2])
        session.flush()
        session.add_all(
            [
                UserStoreGrant(
                    user_id=op_user.id, store_id=store_1.id, granted_by=granter.id, granted_at=now
                ),
                UserStoreGrant(
                    user_id=op_user.id, store_id=store_2.id, granted_by=granter.id, granted_at=now
                ),
                UserWarehouseGrant(
                    user_id=op_user.id, warehouse_id=wh_1.id, granted_by=granter.id, granted_at=now
                ),
                UserWarehouseGrant(
                    user_id=op_user.id, warehouse_id=wh_2.id, granted_by=granter.id, granted_at=now
                ),
                AgentStoreScope(agent_id="sub-narrow-1", store_id=store_1.id),
                AgentWarehouseScope(agent_id="sub-narrow-1", warehouse_id=wh_1.id),
            ]
        )
        op_id = op_user.id
        store_1_id = store_1.id
        store_2_id = store_2.id
        wh_1_id = wh_1.id
        wh_2_id = wh_2.id

    parent_principal = Principal(
        user_id=op_id,
        roles=frozenset({"store_operator", "warehouse_logistics"}),
        session_id="sess-parent-1",
        actor_type=ActorType.AGENT,
        agent_id="parent-agent",
        on_behalf_of=op_id,
        delegation_id=str(uuid4()),
        run_id=str(uuid4()),
        is_subagent=False,
        channel="web",
    )
    parent_perms = perm_service.current_permissions(parent_principal)
    assert "batch:read" in parent_perms
    assert "voucher:post" not in parent_perms

    # 1) 请求交集成功
    sub_principal = CrossErpGuardMiddleware.narrow_subagent_principal(
        parent_principal,
        parent_permissions=parent_perms,
        requested_scopes=["system:read", "batch:read", "agent_tool:read"],
        requested_autonomy="L1",
        parent_max_autonomy="L2",
        subagent_id="sub-narrow-1",
        subagent_type="general-purpose",
    )
    assert sub_principal.is_subagent is True
    assert sub_principal.actor_type is ActorType.AGENT
    assert sub_principal.agent_id == "sub-narrow-1"
    assert sub_principal.permissions == frozenset({"system:read", "batch:read", "agent_tool:read"})
    assert sub_principal.represented_permissions == frozenset(
        {"system:read", "batch:read", "agent_tool:read"}
    )

    # 2) 请求超集权限 -> DELEGATION_SCOPE_EXCEEDED (404)
    with pytest.raises(APIError) as exc_superset:
        CrossErpGuardMiddleware.narrow_subagent_principal(
            parent_principal,
            parent_permissions=parent_perms,
            requested_scopes=["system:read", "voucher:post"],
            requested_autonomy="L1",
            parent_max_autonomy="L2",
            subagent_id="sub-narrow-1",
            subagent_type="general-purpose",
        )
    assert exc_superset.value.code is ErrorCode.DELEGATION_SCOPE_EXCEEDED
    assert exc_superset.value.status_code == 404

    # 3) 请求高于父级自主等级 -> DELEGATION_SCOPE_EXCEEDED (404)
    with pytest.raises(APIError) as exc_autonomy:
        CrossErpGuardMiddleware.narrow_subagent_principal(
            parent_principal,
            parent_permissions=parent_perms,
            requested_scopes=["system:read"],
            requested_autonomy="L3",
            parent_max_autonomy="L2",
            subagent_id="sub-narrow-1",
            subagent_type="general-purpose",
        )
    assert exc_autonomy.value.code is ErrorCode.DELEGATION_SCOPE_EXCEEDED
    assert exc_autonomy.value.status_code == 404

    # 4) 非 general-purpose 子智能体拒绝 -> DELEGATION_SCOPE_EXCEEDED (404)
    for forbidden_type in ("bash", "explore", "code_runner"):
        with pytest.raises(APIError) as exc_type:
            CrossErpGuardMiddleware.narrow_subagent_principal(
                parent_principal,
                parent_permissions=parent_perms,
                requested_scopes=["system:read"],
                requested_autonomy="L1",
                parent_max_autonomy="L2",
                subagent_id="sub-narrow-1",
                subagent_type=forbidden_type,
            )
        assert exc_type.value.code is ErrorCode.DELEGATION_SCOPE_EXCEEDED
        assert exc_type.value.status_code == 404

    # 5) 结合 AgentStoreScope / AgentWarehouseScope 与 ActionDispatcher 验证权限与范围双受限
    with Session(engine) as session:
        assert CrossErpGuardMiddleware.agent_store_narrowing(session, "sub-narrow-1") == frozenset(
            {store_1_id}
        )
        assert CrossErpGuardMiddleware.agent_warehouse_narrowing(
            session, "sub-narrow-1"
        ) == frozenset({wh_1_id})

    # 父代理可见 store_1 & store_2、wh_1 & wh_2；子代理仅可见收窄交集 store_1 与 wh_1
    assert perm_service.store_scope(parent_principal, "Sku") == frozenset({store_1_id, store_2_id})
    assert perm_service.store_scope(sub_principal, "Sku") == frozenset({store_1_id})
    assert store_2_id not in perm_service.store_scope(sub_principal, "Sku")  # type: ignore[operator]

    assert perm_service.warehouse_scope(parent_principal, "InventoryDoc") == frozenset(
        {wh_1_id, wh_2_id}
    )
    assert perm_service.warehouse_scope(sub_principal, "InventoryDoc") == frozenset({wh_1_id})
    assert wh_2_id not in perm_service.warehouse_scope(sub_principal, "InventoryDoc")  # type: ignore[operator]

    with Session(engine) as session, session.begin():
        dispatcher = make_action_dispatcher(
            session, perm_service, undo_restore=CATALOG_UNDO_RESTORE
        )
        # 子代理试图调用交集外权限 (agent_tool:write 父持有但子未获授) -> 被拒
        with pytest.raises(APIError) as exc_narrow_perm:
            dispatcher.dispatch(
                principal=sub_principal,
                permission="agent_tool:write",
                risk_tier=RiskTier.LOW,
                action="AgentTool.test",
                entity="AgentTool",
                payload={"tool": "crosserp_describe"},
                parent_permissions=sub_principal.permissions,
                represented_permissions=sub_principal.represented_permissions,
                business_action=lambda: {"ok": True},
            )
        assert exc_narrow_perm.value.code in {
            ErrorCode.FORBIDDEN,
            ErrorCode.PERMISSIONS_CHANGED,
            ErrorCode.DELEGATION_SCOPE_EXCEEDED,
        }

        # 子代理在交集权限下执行只读动作受控通过
        ok_res = dispatcher.dispatch(
            principal=sub_principal,
            permission="agent_tool:read",
            risk_tier=RiskTier.NONE,
            action="AgentTool.list",
            entity="AgentTool",
            payload={"q": "crosserp"},
            parent_permissions=parent_perms,
            represented_permissions=parent_perms,
            business_action=lambda: {"ok": True},
        )
        assert ok_res["ok"] is True

        # 子代理尝试声明父权限之外的权限扩权 -> 抛 DELEGATION_SCOPE_EXCEEDED
        escalated_sub = Principal(
            user_id=op_id,
            roles=frozenset({Role.ADMIN.value}),
            session_id="sess-parent-1",
            actor_type=ActorType.AGENT,
            agent_id="sub-narrow-1",
            on_behalf_of=op_id,
            is_subagent=True,
            channel="web",
            represented_permissions=None,
        )
        with pytest.raises(APIError) as exc_esc:
            dispatcher.dispatch(
                principal=escalated_sub,
                permission="agent_tool:read",
                risk_tier=RiskTier.NONE,
                action="AgentTool.list",
                entity="AgentTool",
                parent_permissions=sub_principal.permissions,
                represented_permissions=parent_perms,
                business_action=lambda: {"ok": True},
            )
        assert exc_esc.value.code is ErrorCode.DELEGATION_SCOPE_EXCEEDED

    # 6) ai_mode="off" 时所有工具测试 / 调用 / 对话均阻断
    with Session(engine) as session, session.begin():
        admin_row = _seed_user(session, "p4-off-admin", Role.ADMIN)
        admin_off_id = admin_row.id

    _, csrf = _login(p4_client, "p4-off-admin")
    app = _fastapi_app(p4_client)
    human_override = Principal(user_id=admin_off_id, roles=frozenset({Role.ADMIN.value}))
    app.dependency_overrides[get_principal] = lambda: human_override
    try:
        t_resp = p4_client.post(
            "/api/v1/agent/threads",
            json={"title": "AI关闭测试线程"},
            headers={"X-CSRF-Token": csrf},
        )
        assert t_resp.status_code == 201
        t_id = t_resp.json()["id"]

        with Session(engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=admin_off_id)

        # 对话接口全部 409 AI_MODE_OFF
        msg_off = p4_client.post(
            f"/api/v1/agent/threads/{t_id}/messages",
            json={"content": "hi", "initiator": {"userId": str(admin_off_id), "role": "admin"}},
            headers={"X-CSRF-Token": csrf},
        )
        assert msg_off.status_code == 409
        assert msg_off.json()["code"] == "AI_MODE_OFF"

        run_off = p4_client.post(
            "/api/v1/agent/runs",
            json={"question": "hi", "initiator": {"userId": str(admin_off_id), "role": "admin"}},
            headers={"X-CSRF-Token": csrf},
        )
        assert run_off.status_code == 409
        assert run_off.json()["code"] == "AI_MODE_OFF"

        # Agent 身份工具测试 / 模型测试全部 409 AI_MODE_OFF
        agent_override = Principal(
            user_id=admin_off_id,
            roles=frozenset({Role.ADMIN.value}),
            actor_type=ActorType.AGENT,
            agent_id="off-worker",
            on_behalf_of=admin_off_id,
            channel="web",
        )
        app.dependency_overrides[get_principal] = lambda: agent_override

        tool_test_off = p4_client.post(
            "/api/v1/agent/tools/crosserp_describe/test",
            json={},
            headers={"X-CSRF-Token": csrf},
        )
        assert tool_test_off.status_code == 409
        assert tool_test_off.json()["code"] == "AI_MODE_OFF"

        model_test_off = p4_client.post(
            "/api/v1/agent/model-config/test",
            json={},
            headers={"X-CSRF-Token": csrf},
        )
        assert model_test_off.status_code == 409
        assert model_test_off.json()["code"] == "AI_MODE_OFF"
    finally:
        app.dependency_overrides.clear()

    # Worker / Dispatcher / DelegationManager 在 ai_mode="off" 均阻断
    with Session(engine) as session:
        user_row = session.get(AppUser, admin_off_id)
        assert user_row is not None
        with pytest.raises(APIError) as exc_issue:
            DelegationManager.issue_or_renew(
                session,
                user=user_row,
                session_id="sess-off",
                thread_id=None,
                run_id=None,
                scopes=["system:read"],
                max_autonomy="L1",
                ttl_minutes=30,
            )
        assert exc_issue.value.code is ErrorCode.AI_MODE_OFF

        off_dispatcher = ActionDispatcher(
            session=session,
            permission_service=perm_service,
            audit_recorder=make_action_dispatcher(
                session, perm_service, undo_restore=CATALOG_UNDO_RESTORE
            ).audit_recorder,
            approval_gateway=make_action_dispatcher(
                session, perm_service, undo_restore=CATALOG_UNDO_RESTORE
            ).approval_gateway,
            undo_restore=CATALOG_UNDO_RESTORE,
            ai_mode="off",
        )
        with pytest.raises(APIError) as exc_disp_off:
            off_dispatcher.dispatch(
                principal=sub_principal,
                permission="agent_tool:read",
                risk_tier=RiskTier.LOW,
                action="AgentTool.test",
                entity="AgentTool",
                business_action=lambda: {"ok": True},
            )
        assert exc_disp_off.value.code is ErrorCode.AI_MODE_OFF


def test_zero_code_execution_word_boundary_guard(p4_client: TestClient) -> None:
    """实证 ToolRegistryValidator 词边界防线：放行 5 个内置安全工具，拦截代码执行词与 stdio MCP。"""
    engine = _db_engine(p4_client)

    # 1) 放行 5 个标准进程内工具（含带子串 exec 的 crosserp_execute）
    five_builtins = (
        "crosserp_describe",
        "crosserp_query",
        "crosserp_dry_run",
        "crosserp_execute",
        "crosserp_lineage",
    )
    assert set(five_builtins).issubset(BUILTIN_INPROCESS_TOOLS)
    for name in five_builtins:
        ToolRegistryValidator.validate_tool(
            name=name,
            kind="erp",
            execution_mode="in_process",
            side_effect="propose" if name == "crosserp_execute" else "none",
            subagent_type="general-purpose",
        )

    # 2) 严格拦截 8 个代码执行/沙箱关键字工具（含驼峰 myExecTool）
    forbidden_names = (
        "bash",
        "shell",
        "myExecTool",
        "subprocess_runner",
        "sandbox",
        "filesystem",
        "docker_run",
        "code_exec",
    )
    for bad_name in forbidden_names:
        with pytest.raises(APIError) as exc:
            ToolRegistryValidator.validate_tool(
                name=bad_name,
                kind="http",
                execution_mode="in_process",
                side_effect="none",
                subagent_type="general-purpose",
            )
        assert exc.value.status_code == 422
        assert exc.value.code is ErrorCode.VALIDATION_FAILED

    # 3) 严格拦截 stdio MCP 与非 HTTP endpoint
    with pytest.raises(APIError) as exc_tool_stdio:
        ToolRegistryValidator.validate_tool(
            name="safe_mcp_tool",
            kind="mcp",
            execution_mode="stdio",
            side_effect="none",
            subagent_type="general-purpose",
        )
    assert exc_tool_stdio.value.status_code == 422
    assert exc_tool_stdio.value.code is ErrorCode.VALIDATION_FAILED

    with pytest.raises(APIError) as exc_srv_stdio:
        ToolRegistryValidator.validate_mcp_server(
            name="safe_mcp_srv",
            transport="stdio",
            endpoint_url="https://mcp.example.test/v1",
        )
    assert exc_srv_stdio.value.status_code == 422
    assert exc_srv_stdio.value.code is ErrorCode.VALIDATION_FAILED

    with pytest.raises(APIError) as exc_srv_proto:
        ToolRegistryValidator.validate_mcp_server(
            name="safe_mcp_srv",
            transport="http",
            endpoint_url="file:///usr/bin/bash",
        )
    assert exc_srv_proto.value.status_code == 422

    # 4) HTTP 路由层实证拦截
    with Session(engine) as session, session.begin():
        _seed_user(session, "p4-word-admin", Role.ADMIN)
    _, csrf = _login(p4_client, "p4-word-admin")

    for idx, bad_name in enumerate(forbidden_names):
        resp = p4_client.post(
            "/api/v1/agent/tools",
            json={"name": bad_name, "kind": "http", "sideEffect": "none"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"wb-bad-{idx}"},
        )
        assert resp.status_code == 422, f"{bad_name} -> {resp.text}"
        assert resp.json()["code"] == "VALIDATION_FAILED"

    stdio_srv_resp = p4_client.post(
        "/api/v1/agent/mcp-servers",
        json={
            "name": "stdio_blocked_srv",
            "transport": "stdio",
            "endpointUrl": "https://mcp.example.test/v1",
        },
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": "wb-stdio-srv"},
    )
    assert stdio_srv_resp.status_code == 422
    assert stdio_srv_resp.json()["code"] == "VALIDATION_FAILED"


def test_checkpoint_optimistic_lock_and_sse_two_round_tool_loop(
    isolated_db: tuple[str, Engine],
) -> None:
    """实证 Checkpoint 并发乐观锁 409 CONFLICT_VERSION 与 FakeOpenAISSE 流式两轮工具闭环。"""
    _, engine = isolated_db
    iam = IAMService(engine)
    perm_service = DefaultPermissionService(iam)

    with Session(engine) as session, session.begin():
        admin_user = _seed_user(session, "p4-cp-admin", Role.ADMIN)
        now = datetime.now(UTC)
        cp_thread = AgentThread(
            id=uuid4(),
            user_id=admin_user.id,
            title="乐观锁测试线程",
            page_context_json={},
            last_message_at=now,
            created_at=now,
            updated_at=now,
        )
        session.add(cp_thread)
        session.flush()
        admin_id = admin_user.id
        cp_thread_id = cp_thread.id

    # 1) save_checkpoint_optimistic 首次非 0 版本冲突 & 正常创建 & 并发冲突 409
    with Session(engine) as session, session.begin():
        with pytest.raises(APIError) as exc_init_conflict:
            save_checkpoint_optimistic(
                session,
                thread_id=cp_thread_id,
                run_id=None,
                step_seq=1,
                state={"step": 1},
                expected_version=1,
            )
        assert exc_init_conflict.value.status_code == 409
        assert exc_init_conflict.value.code is ErrorCode.CONFLICT_VERSION

        cp1 = save_checkpoint_optimistic(
            session,
            thread_id=cp_thread_id,
            run_id=None,
            step_seq=1,
            state={"step": 1},
            expected_version=0,
        )
        assert int(cp1.expected_version) == 1

    # 并发场景：两方同读 version=1，第一方成功升至 2，第二方仍持 version=1 必抛 409 CONFLICT_VERSION
    with Session(engine) as session, session.begin():
        cp2 = save_checkpoint_optimistic(
            session,
            thread_id=cp_thread_id,
            run_id=None,
            step_seq=2,
            state={"step": 2, "winner": "worker-1"},
            expected_version=1,
        )
        assert int(cp2.expected_version) == 2

        with pytest.raises(APIError) as exc_race:
            save_checkpoint_optimistic(
                session,
                thread_id=cp_thread_id,
                run_id=None,
                step_seq=2,
                state={"step": 2, "winner": "worker-2"},
                expected_version=1,
            )
        assert exc_race.value.status_code == 409
        assert exc_race.value.code is ErrorCode.CONFLICT_VERSION

    with Session(engine) as session:
        persisted = session.scalar(
            select(AgentCheckpoint).where(AgentCheckpoint.thread_id == cp_thread_id)
        )
        assert persisted is not None
        assert int(persisted.expected_version) == 2
        assert persisted.state_json == {"step": 2, "winner": "worker-1"}

    # 2) DeterministicWorkerAdapter 对接 FakeOpenAISSE 完成两轮流式 tool_calls 闭环
    for tool_name, tool_args, expected_reply in (
        ("crosserp_query", {"target": "issues"}, "已完成 issues 异常查询汇总。"),
        ("crosserp_describe", {"entity": "Voucher"}, "已完成 Voucher 实体结构说明。"),
    ):
        with FakeOpenAISSE(
            reply_text=expected_reply,
            tool_call_name=tool_name,
            tool_call_args=tool_args,
        ) as fake_llm:
            _install_model_config(engine, base_url=fake_llm.base_url, model="fake-sse-loop-v1")

            with Session(engine) as session, session.begin():
                user_row = session.get(AppUser, admin_id)
                assert user_row is not None
                sess = create_session(
                    session, user_row, ip="127.0.0.1", user_agent="pytest", hours=2
                )
                sess_hash = hash_session_token(sess.value)
                principal = Principal(
                    user_id=admin_id,
                    roles=frozenset({Role.ADMIN.value}),
                    session_id=sess_hash,
                    actor_type=ActorType.AGENT,
                    agent_id="sse-loop-worker",
                    on_behalf_of=admin_id,
                    channel="web",
                )
                thread, run, dlg = _seed_thread_and_run(
                    session,
                    user=user_row,
                    session_id=sess_hash,
                    scopes=sorted(perm_service.current_permissions(principal)),
                )
                deltas: list[str] = []
                result = DeterministicWorkerAdapter().execute(
                    session,
                    principal=principal,
                    permission_service=perm_service,
                    req=WorkerRunRequest(
                        run_id=run.id,
                        thread_id=thread.id,
                        delegation_id=dlg.id,
                        question=f"执行 {tool_name}",
                        page_context={},
                        raw_session_token=sess.value,
                        model_override=None,
                    ),
                    on_delta=deltas.append,
                )
                run_id = run.id

            # 验证两轮 HTTP SSE 请求与工具闭环结果
            assert len(fake_llm.received_requests) == 2
            round_2_msgs = fake_llm.received_requests[1]["messages"]
            tool_msgs = [m for m in round_2_msgs if m.get("role") == "tool"]
            assert len(tool_msgs) == 1
            parsed_tool_content = json.loads(str(tool_msgs[0]["content"]))
            assert isinstance(parsed_tool_content, dict)

            assert result.answer == expected_reply
            assert "".join(deltas) == expected_reply
            assert len(result.steps) == 1
            assert result.steps[0].tool_name == tool_name
            assert result.steps[0].status == "succeeded"

            # 验证落库 LlmCall / LlmToolCall / AgentRunStep
            with Session(engine) as session:
                llm_row = session.get(LlmCall, result.llm_call_id)
                assert llm_row is not None
                assert llm_row.model == "fake-sse-loop-v1"
                assert llm_row.answer_text == expected_reply

                llm_tool_rows = list(
                    session.scalars(
                        select(LlmToolCall).where(LlmToolCall.llm_call_id == result.llm_call_id)
                    )
                )
                assert len(llm_tool_rows) == 1
                assert llm_tool_rows[0].tool_name == tool_name
                assert llm_tool_rows[0].status == "succeeded"

                step_count = session.scalar(
                    select(func.count(AgentRunStep.id)).where(AgentRunStep.run_id == run_id)
                )
                assert int(step_count or 0) == 1
                step_row = session.scalar(select(AgentRunStep).where(AgentRunStep.run_id == run_id))
                assert step_row is not None
                assert step_row.tool_name == tool_name
                assert step_row.step_kind == "tool"
                assert step_row.status == "succeeded"


def test_worker_adapter_tool_value_error_returns_structured_tool_error(
    isolated_db: tuple[str, Engine],
) -> None:
    """工具参数校验 ValueError 转为结构化错误回传模型并落库 failed, 避免 HTTP 500."""
    _, engine = isolated_db
    iam = IAMService(engine)
    perm_service = DefaultPermissionService(iam)

    with Session(engine) as session, session.begin():
        admin_user = _seed_user(session, "p4-tool-err-admin", Role.ADMIN)
        admin_id = admin_user.id

    expected_reply = "请补充会计期间 (如 2026-10) 后再查询对账汇总."
    with FakeOpenAISSE(
        reply_text=expected_reply,
        tool_call_name="crosserp_query",
        tool_call_args={"target": "recon", "store": "Amazon.com"},
    ) as fake_llm:
        _install_model_config(engine, base_url=fake_llm.base_url, model="fake-sse-err-v1")

        with Session(engine) as session, session.begin():
            user_row = session.get(AppUser, admin_id)
            assert user_row is not None
            sess = create_session(
                session, user_row, ip="127.0.0.1", user_agent="pytest", hours=2
            )
            sess_hash = hash_session_token(sess.value)
            principal = Principal(
                user_id=admin_id,
                roles=frozenset({Role.ADMIN.value}),
                session_id=sess_hash,
                actor_type=ActorType.AGENT,
                agent_id="sse-err-worker",
                on_behalf_of=admin_id,
                channel="web",
            )
            thread, run, dlg = _seed_thread_and_run(
                session,
                user=user_row,
                session_id=sess_hash,
                scopes=sorted(perm_service.current_permissions(principal)),
            )
            result = DeterministicWorkerAdapter().execute(
                session,
                principal=principal,
                permission_service=perm_service,
                req=WorkerRunRequest(
                    run_id=run.id,
                    thread_id=thread.id,
                    delegation_id=dlg.id,
                    question="汇总 Amazon.com 对账情况",
                    page_context={},
                    raw_session_token=sess.value,
                    model_override=None,
                ),
                on_delta=None,
            )
            run_id = run.id

        assert len(fake_llm.received_requests) == 2
        round_2_msgs = fake_llm.received_requests[1]["messages"]
        tool_msgs = [m for m in round_2_msgs if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        parsed_tool_content = json.loads(str(tool_msgs[0]["content"]))
        assert parsed_tool_content["ok"] is False
        assert "run_id 或 store+period 必须提供" in parsed_tool_content["error"]

        assert result.answer == expected_reply
        assert len(result.steps) == 1
        assert result.steps[0].tool_name == "crosserp_query"
        assert result.steps[0].status == "failed"

        with Session(engine) as session:
            step_row = session.scalar(select(AgentRunStep).where(AgentRunStep.run_id == run_id))
            assert step_row is not None
            assert step_row.status == "failed"

            llm_tool_row = session.scalar(
                select(LlmToolCall).where(LlmToolCall.llm_call_id == result.llm_call_id)
            )
            assert llm_tool_row is not None
            assert llm_tool_row.status == "failed"
