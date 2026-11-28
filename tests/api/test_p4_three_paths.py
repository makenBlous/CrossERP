"""Stage 8B 窗口 `S8B-5B`：`P4-01`/`P4-02`/`P4-03` 三路径一致性端到端测试套件。

覆盖三条执行路径：
1. Web 真人 Cookie 会话（带 CSRF 校验）；
2. 主智能体与子智能体（带有效 `Delegation` 委托通行证并经过交集收窄）；
3. Bearer API Token（无 Cookie/CSRF）。
"""

# 测试文案沿用项目中文口径。
# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.guard import (
    CrossErpGuardMiddleware,
    DelegationManager,
    set_ai_mode,
)
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentSuggestion,
    AgentUndo,
    Approval,
    AuditLog,
    CashTransaction,
    Delegation,
    EntityEvent,
    EntityVersion,
    ImportBatch,
    IntegrationImportStaging,
    KbPage,
    KbReview,
    KbSpace,
    UserRole,
    Voucher,
    VoucherLine,
    WorkflowRule,
)
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import ActorType, Principal, get_principal

_TEST_PASSWORD = "P4ThreePath-test-password-123!"
_SEQ = itertools.count(1)


@dataclass(frozen=True)
class _PathContext:
    """描述一次三路径请求所使用的身份上下文与预期审计指纹。"""

    label: str
    kind: str  # "web" | "agent" | "subagent" | "token"
    user_id: UUID
    username: str
    expected_actor_type: str
    expected_on_behalf_of: UUID | None
    expected_delegation_id: str | None
    expected_is_subagent: bool
    expected_channel: str
    csrf: str | None = None
    session_cookie: str | None = None
    bearer_token: str | None = None
    principal: Principal | None = None


def _app(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _permission_service(client: TestClient) -> PermissionService:
    return cast(PermissionService, _app(client).state.permission_service)


def _engine(client: TestClient) -> Any:
    return _app(client).state.database_engine


def _next_key(prefix: str) -> str:
    return f"{prefix}-{next(_SEQ)}-{uuid4().hex[:8]}"


def _create_user_with_roles(
    engine: Any,
    *,
    prefix: str,
    roles: tuple[str, ...],
) -> tuple[UUID, str]:
    now = datetime.now(UTC)
    username = f"{prefix}-{uuid4().hex[:10]}"
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(
            session,
            username=username,
            password=_TEST_PASSWORD,
            roles=(),
        )
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        return user.id, username


def _login_web_human(client: TestClient, username: str) -> str:
    """登录真人 Web 会话并返回 CSRF 令牌。"""
    _app(client).dependency_overrides.clear()
    client.cookies.clear()
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": _TEST_PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    csrf = client.cookies.get("crosserp_csrf")
    assert csrf is not None
    return str(csrf)


def _mint_bearer_token(client: TestClient, username: str) -> tuple[str, str, str]:
    """为指定用户登录并返回 (session_cookie, csrf_token, bearer_token)。"""
    csrf = _login_web_human(client, username)
    session_cookie = str(client.cookies["crosserp_session"])
    resp = client.post(
        "/api/v1/account/tokens",
        json={"name": f"p4-3p-{uuid4().hex[:8]}"},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 200, resp.text
    token = str(resp.json()["token"])
    client.cookies.clear()
    _app(client).dependency_overrides.clear()
    return session_cookie, csrf, token


def _issue_delegated_agent_principals(
    client: TestClient,
    *,
    user_id: UUID,
    roles: tuple[str, ...],
    parent_scopes: list[str],
    subagent_scopes: list[str],
    required_permission: str | None,
) -> tuple[Principal, Principal, Delegation]:
    """在数据库签发真实 Delegation 并通过 Guard 校验与子智能体交集收窄。"""
    engine = _engine(client)
    perm_service = _permission_service(client)
    run_id = f"run-{uuid4().hex[:8]}"
    with Session(engine, expire_on_commit=False) as session, session.begin():
        from crosserp.db.schema import AppUser

        user = session.get(AppUser, user_id)
        assert user is not None
        delegation = DelegationManager.issue_or_renew(
            session,
            user=user,
            session_id=f"sess-{uuid4().hex[:10]}",
            thread_id=None,
            run_id=run_id,
            scopes=parent_scopes,
            max_autonomy="L3",
            ttl_minutes=60,
        )
        parent_principal = Principal(
            user_id=user.id,
            roles=frozenset(roles),
            session_id=delegation.session_id,
            actor_type=ActorType.AGENT,
            agent_id=f"main-agent-{uuid4().hex[:6]}",
            on_behalf_of=user.id,
            delegation_id=str(delegation.id),
            run_id=run_id,
            is_subagent=False,
            channel="mcp",
        )
        guard_res = CrossErpGuardMiddleware.check_before_call(
            session,
            permission_service=perm_service,
            principal=parent_principal,
            delegation_id=delegation.id,
            raw_session_token=None,
            required_permission=required_permission,
        )
        main_principal = Principal(
            user_id=user.id,
            roles=frozenset(roles),
            session_id=delegation.session_id,
            actor_type=ActorType.AGENT,
            agent_id=parent_principal.agent_id,
            on_behalf_of=user.id,
            delegation_id=str(delegation.id),
            run_id=run_id,
            is_subagent=False,
            channel="mcp",
            permissions=guard_res.effective_permissions,
            represented_permissions=guard_res.effective_permissions,
        )
        subagent_principal = CrossErpGuardMiddleware.narrow_subagent_principal(
            main_principal,
            parent_permissions=guard_res.effective_permissions,
            requested_scopes=subagent_scopes,
            requested_autonomy="L2",
            parent_max_autonomy=guard_res.max_autonomy,
            subagent_id=f"subagent-{uuid4().hex[:6]}",
            subagent_type="general-purpose",
        )
        session.expunge(delegation)
        return main_principal, subagent_principal, delegation


def _activate_context(client: TestClient, ctx: _PathContext) -> dict[str, str]:
    """切换到目标执行路径并返回所需请求头。"""
    headers: dict[str, str] = {"Idempotency-Key": _next_key(ctx.kind)}
    if ctx.kind == "web":
        _app(client).dependency_overrides.clear()
        client.cookies.clear()
        if ctx.session_cookie is not None and ctx.csrf is not None:
            client.cookies.set("crosserp_session", ctx.session_cookie)
            client.cookies.set("crosserp_csrf", ctx.csrf)
            headers["X-CSRF-Token"] = ctx.csrf
        else:
            csrf = _login_web_human(client, ctx.username)
            headers["X-CSRF-Token"] = csrf
        return headers
    if ctx.kind == "token":
        _app(client).dependency_overrides.clear()
        client.cookies.clear()
        assert ctx.bearer_token is not None
        headers["Authorization"] = f"Bearer {ctx.bearer_token}"
        return headers
    if ctx.kind in {"agent", "subagent"}:
        client.cookies.clear()
        assert ctx.principal is not None
        principal = ctx.principal
        _app(client).dependency_overrides[get_principal] = lambda: principal
        return headers
    raise AssertionError(f"未知路径类型: {ctx.kind}")


def _seed_workflow_rule(engine: Any, approval_type: str, approver_id: UUID) -> None:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        existing = session.scalar(
            select(WorkflowRule).where(WorkflowRule.approval_type == approval_type)
        )
        if existing is not None:
            existing.enabled = True
            existing.steps_json = [{"kind": "specific_user", "userId": str(approver_id)}]
            existing.updated_at = now
            return
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type=approval_type,
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=now,
            )
        )


def _seed_kb_space(
    engine: Any,
    *,
    code: str,
    name: str,
    created_by: UUID,
    visibility: str = "public",
    sensitivity: str = "normal",
    reviewer_user_ids: list[str] | None = None,
) -> KbSpace:
    now = datetime.now(UTC)
    row = KbSpace(
        id=uuid4(),
        code=code,
        name=name,
        visibility=visibility,
        sensitivity=sensitivity,
        reviewer_user_ids_json=[] if reviewer_user_ids is None else reviewer_user_ids,
        acl_json={
            "viewRoles": [],
            "editRoles": [],
            "downloadRoles": [],
            "financeOnly": visibility == "finance_only",
            "department": None,
        },
        members_json=[],
        version=1,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(row)
    return row


def _assert_audit_chain_and_entry(
    engine: Any,
    *,
    request_id: str,
    action: str,
    entity_type: str,
    ctx: _PathContext,
) -> AuditLog:
    """验证整条 AuditLog 哈希链完整性，并校验目标审计行的身份与委托属性。"""
    with Session(engine) as session:
        chain_result = verify_chain(session)
        assert chain_result.ok, f"审计哈希链校验失败: {chain_result.reason}"
        audit = session.scalar(
            select(AuditLog)
            .where(
                AuditLog.request_id == request_id,
                AuditLog.action == action,
                AuditLog.target_type == entity_type,
            )
            .order_by(AuditLog.seq.desc())
        )
        assert audit is not None, (
            f"未找到审计日志: request_id={request_id}, action={action}, target={entity_type}"
        )
        assert len(audit.prev_hash) == 64
        assert len(audit.hash) == 64
        if audit.seq > 1:
            prev_row = session.scalar(select(AuditLog).where(AuditLog.seq == audit.seq - 1))
            assert prev_row is not None
            assert audit.prev_hash == prev_row.hash
        assert audit.actor_type == ctx.expected_actor_type
        assert audit.actor_user_id == ctx.user_id
        expected_obo = None if ctx.expected_on_behalf_of is None else str(ctx.expected_on_behalf_of)
        assert audit.on_behalf_of == expected_obo
        assert audit.delegation_id == ctx.expected_delegation_id
        assert bool(audit.is_subagent) is ctx.expected_is_subagent
        assert audit.channel == ctx.expected_channel
        return audit


def _build_three_path_contexts(
    client: TestClient,
    *,
    user_id: UUID,
    username: str,
    roles: tuple[str, ...],
    parent_scopes: list[str],
    subagent_scopes: list[str],
    required_permission: str | None,
) -> list[_PathContext]:
    session_cookie, csrf, bearer = _mint_bearer_token(client, username)
    main_agent, subagent, delegation = _issue_delegated_agent_principals(
        client,
        user_id=user_id,
        roles=roles,
        parent_scopes=parent_scopes,
        subagent_scopes=subagent_scopes,
        required_permission=required_permission,
    )
    return [
        _PathContext(
            label="Web 真人 Cookie",
            kind="web",
            user_id=user_id,
            username=username,
            expected_actor_type="human",
            expected_on_behalf_of=None,
            expected_delegation_id=None,
            expected_is_subagent=False,
            expected_channel="web",
            csrf=csrf,
            session_cookie=session_cookie,
        ),
        _PathContext(
            label="主智能体(带委托)",
            kind="agent",
            user_id=user_id,
            username=username,
            expected_actor_type="agent",
            expected_on_behalf_of=user_id,
            expected_delegation_id=str(delegation.id),
            expected_is_subagent=False,
            expected_channel="mcp",
            principal=main_principal_with_id(main_agent),
        ),
        _PathContext(
            label="子智能体(带委托交集收窄)",
            kind="subagent",
            user_id=user_id,
            username=username,
            expected_actor_type="agent",
            expected_on_behalf_of=user_id,
            expected_delegation_id=str(delegation.id),
            expected_is_subagent=True,
            expected_channel="mcp",
            principal=subagent,
        ),
        _PathContext(
            label="Bearer API Token",
            kind="token",
            user_id=user_id,
            username=username,
            expected_actor_type="human",
            expected_on_behalf_of=None,
            expected_delegation_id=None,
            expected_is_subagent=False,
            expected_channel="mcp",
            bearer_token=bearer,
        ),
    ]


def main_principal_with_id(principal: Principal) -> Principal:
    return principal


# ==============================================================================
# P4-01: 智能体中心三路径一致性
# ==============================================================================


def test_p4_01_agent_suggestions_three_paths_consistency(json_client: TestClient) -> None:
    """P4-01：POST /api/v1/agent/suggestions 在 Web/主子智能体/Token 三路径下一致。"""
    engine = _engine(json_client)
    approver_id, _ = _create_user_with_roles(engine, prefix="p401-apr", roles=(Role.FINANCE.value,))
    owner_id, owner_name = _create_user_with_roles(
        engine, prefix="p401-own", roles=(Role.ADMIN.value,)
    )
    viewer_id, viewer_name = _create_user_with_roles(
        engine, prefix="p401-vw", roles=(Role.VIEWER.value,)
    )
    _seed_workflow_rule(engine, "agent_suggestion", approver_id)

    try:
        # 1. Web 真人 Cookie 缺 CSRF 必须被 403 拒绝
        _login_web_human(json_client, owner_name)
        no_csrf = json_client.post(
            "/api/v1/agent/suggestions",
            json={"kind": "voucher.draft", "module": "gl", "payload": {"memo": "no-csrf"}},
            headers={"Idempotency-Key": _next_key("nocsrf")},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "CSRF_INVALID"

        # 2. 四上下文（Web 真人 / 主智能体 / 子智能体 / Bearer Token）均成功创建建议
        contexts = _build_three_path_contexts(
            json_client,
            user_id=owner_id,
            username=owner_name,
            roles=(Role.ADMIN.value,),
            parent_scopes=[
                "system:read",
                "agent_suggestion:read",
                "agent_suggestion:create",
            ],
            subagent_scopes=["agent_suggestion:read", "agent_suggestion:create"],
            required_permission="agent_suggestion:create",
        )

        for ctx in contexts:
            headers = _activate_context(json_client, ctx)
            resp = json_client.post(
                "/api/v1/agent/suggestions",
                json={
                    "kind": "voucher.draft",
                    "module": "gl",
                    "autonomyLevel": "L3",
                    "confidence": "high",
                    "payload": {"path": ctx.kind, "amountMinor": 125000, "currency": "CNY"},
                    "evidence": [{"table": "settlement", "rowId": f"row-{ctx.kind}"}],
                },
                headers=headers,
            )
            assert resp.status_code == 201, f"{ctx.label}: {resp.text}"
            body = resp.json()
            assert body["status"] == "submitted"
            assert body["origin"] == "agent"
            assert body["approvalId"]
            assert body["undoId"]
            req_id = resp.headers["X-Request-ID"]
            sug_id = UUID(str(body["id"]))
            approval_id = UUID(str(body["approvalId"]))
            undo_id = UUID(str(body["undoId"]))

            with Session(engine) as session:
                sug_row = session.get(AgentSuggestion, sug_id)
                assert sug_row is not None
                assert sug_row.status == "submitted"
                assert sug_row.on_behalf_of == owner_id
                assert sug_row.approval_id == approval_id
                assert sug_row.undo_id == undo_id

                approval_row = session.get(Approval, approval_id)
                assert approval_row is not None
                assert approval_row.state == "pending"
                assert approval_row.target_type == "AgentSuggestion"
                assert approval_row.target_id == str(sug_id)

                undo_row = session.get(AgentUndo, undo_id)
                assert undo_row is not None
                assert undo_row.entity_type == "AgentSuggestion"
                assert undo_row.entity_id == str(sug_id)
                assert undo_row.deadline_at >= undo_row.deadline_at - timedelta(hours=1)
                assert undo_row.undone_at is None

                summary_ev = session.scalar(
                    select(EntityEvent).where(
                        EntityEvent.event_type == "notification.daily_summary",
                        EntityEvent.entity_type == "AgentSuggestion",
                        EntityEvent.entity_id == str(sug_id),
                    )
                )
                assert summary_ev is not None
                assert summary_ev.payload_json["undoId"] == str(undo_id)

                # 不直接写入任何正式账务表
                assert session.scalar(select(func.count(Voucher.id))) == 0
                assert session.scalar(select(func.count(VoucherLine.id))) == 0
                assert session.scalar(select(func.count(CashTransaction.id))) == 0

            _assert_audit_chain_and_entry(
                engine,
                request_id=req_id,
                action="AgentSuggestion.create",
                entity_type="AgentSuggestion",
                ctx=ctx,
            )

        # 3. 缺权角色（VIEWER）在三条路径下同等返回 404
        viewer_contexts = _build_three_path_contexts(
            json_client,
            user_id=viewer_id,
            username=viewer_name,
            roles=(Role.VIEWER.value,),
            parent_scopes=["document:read"],
            subagent_scopes=[],
            required_permission=None,
        )
        for v_ctx in viewer_contexts:
            v_headers = _activate_context(json_client, v_ctx)
            denied = json_client.post(
                "/api/v1/agent/suggestions",
                json={"kind": "voucher.draft", "module": "gl", "payload": {"memo": "denied"}},
                headers=v_headers,
            )
            assert denied.status_code == 404, f"{v_ctx.label}: {denied.text}"

        # 4. 子智能体委托交集不包含 agent_suggestion:create 时返回 404
        main_only_read, narrowed_no_create, _ = _issue_delegated_agent_principals(
            json_client,
            user_id=owner_id,
            roles=(Role.ADMIN.value,),
            parent_scopes=["agent_suggestion:read", "agent_suggestion:create"],
            subagent_scopes=["agent_suggestion:read"],
            required_permission="agent_suggestion:read",
        )
        assert "agent_suggestion:create" not in narrowed_no_create.permissions
        assert "agent_suggestion:create" in main_only_read.permissions
        json_client.cookies.clear()
        _app(json_client).dependency_overrides[get_principal] = lambda: narrowed_no_create
        narrowed_denied = json_client.post(
            "/api/v1/agent/suggestions",
            json={"kind": "voucher.draft", "module": "gl", "payload": {"memo": "narrowed"}},
            headers={"Idempotency-Key": _next_key("narrow-sug")},
        )
        assert narrowed_denied.status_code == 404

        # 5. ai_mode="off" 时 Agent 调用应被阻断返回 409 AI_MODE_OFF，真人路径不受影响
        with Session(engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=owner_id)
        try:
            agent_ctx = contexts[1]
            off_headers = _activate_context(json_client, agent_ctx)
            off_resp = json_client.post(
                "/api/v1/agent/suggestions",
                json={"kind": "voucher.draft", "module": "gl", "payload": {"memo": "ai-off"}},
                headers=off_headers,
            )
            assert off_resp.status_code == 409, off_resp.text
            assert off_resp.json()["code"] == "AI_MODE_OFF"
        finally:
            with Session(engine) as session, session.begin():
                set_ai_mode(session, "normal", updated_by=owner_id)
    finally:
        _app(json_client).dependency_overrides.clear()
        json_client.cookies.clear()


# ==============================================================================
# P4-02: 知识库三路径一致性
# ==============================================================================


def test_p4_02_kb_three_paths_consistency(json_client: TestClient) -> None:
    """P4-02：知识库创建/提交审核/检索、finance_only ACL、EntityVersion 与 24h Undo 三路径一致。"""
    engine = _engine(json_client)
    admin_id, admin_name = _create_user_with_roles(
        engine, prefix="p402-adm", roles=(Role.ADMIN.value,)
    )
    reviewer_id, reviewer_name = _create_user_with_roles(
        engine, prefix="p402-rev", roles=(Role.ADMIN.value,)
    )
    finance_id, finance_name = _create_user_with_roles(
        engine, prefix="p402-fin", roles=(Role.FINANCE.value,)
    )
    viewer_id, viewer_name = _create_user_with_roles(
        engine, prefix="p402-vw", roles=(Role.VIEWER.value,)
    )

    pub_space = _seed_kb_space(
        engine,
        code=f"pub-{uuid4().hex[:6]}",
        name="公开运营知识空间",
        created_by=admin_id,
        visibility="public",
        reviewer_user_ids=[str(reviewer_id)],
    )
    fin_space = _seed_kb_space(
        engine,
        code=f"fin-{uuid4().hex[:6]}",
        name="仅财务机密空间",
        created_by=admin_id,
        visibility="finance_only",
        sensitivity="sensitive",
        reviewer_user_ids=[str(reviewer_id)],
    )

    fin_secret_kw = f"FIN-SECRET-P402-{uuid4().hex[:8]}"
    try:
        # 1. 先在 finance_only 空间写入一条机密知识页并发布
        csrf_adm = _login_web_human(json_client, admin_name)
        fin_doc_resp = json_client.post(
            "/api/v1/kb/docs",
            json={
                "spaceId": str(fin_space.id),
                "title": f"财务机密指引 {fin_secret_kw}",
                "contentMd": f"机密口径说明 {fin_secret_kw}",
            },
            headers={"X-CSRF-Token": csrf_adm, "Idempotency-Key": _next_key("fin-doc")},
        )
        assert fin_doc_resp.status_code == 201, fin_doc_resp.text
        fin_doc_id = str(fin_doc_resp.json()["id"])

        # 2. 三路径（Web / 主智能体 / 子智能体 / Token）创建、版本递增、提交审核与 24h Undo 联动
        admin_contexts = _build_three_path_contexts(
            json_client,
            user_id=admin_id,
            username=admin_name,
            roles=(Role.ADMIN.value,),
            parent_scopes=[
                "document:read",
                "document:create",
                "document:write",
                "document:submit",
                "agent_suggestion:create",
            ],
            subagent_scopes=[
                "document:read",
                "document:create",
                "document:write",
                "document:submit",
                "agent_suggestion:create",
            ],
            required_permission="document:create",
        )

        created_doc_ids: list[str] = []
        for ctx in admin_contexts:
            kw = f"P402-{ctx.kind}-{uuid4().hex[:6]}"
            # 2a. 创建草稿 -> EntityVersion v1
            h_create = _activate_context(json_client, ctx)
            create_resp = json_client.post(
                "/api/v1/kb/docs",
                json={
                    "spaceId": str(pub_space.id),
                    "title": f"对账规范 {kw}",
                    "contentMd": f"正文 {kw}",
                    "tags": ["三路径", ctx.kind],
                },
                headers=h_create,
            )
            assert create_resp.status_code == 201, f"{ctx.label}: {create_resp.text}"
            doc_id = str(create_resp.json()["id"])
            created_doc_ids.append(doc_id)
            _assert_audit_chain_and_entry(
                engine,
                request_id=create_resp.headers["X-Request-ID"],
                action="KnowledgePage.create",
                entity_type="KnowledgePage",
                ctx=ctx,
            )

            # 2b. 新建版本 -> EntityVersion 连续递增至 v2
            h_ver = _activate_context(json_client, ctx)
            ver_resp = json_client.post(
                f"/api/v1/kb/docs/{doc_id}/versions",
                json={"title": f"对账规范 v2 {kw}", "contentMd": f"修订正文 {kw}"},
                headers=h_ver,
            )
            assert ver_resp.status_code == 200, f"{ctx.label}: {ver_resp.text}"
            assert ver_resp.json()["currentVersionNo"] == 2
            _assert_audit_chain_and_entry(
                engine,
                request_id=ver_resp.headers["X-Request-ID"],
                action="KnowledgePage.versions",
                entity_type="KnowledgePage",
                ctx=ctx,
            )

            # 2c. 提交审核 -> 待审核状态（Web/Token 写 EntityVersion v3，Agent 生成 Approval 待审）
            h_sub = _activate_context(json_client, ctx)
            sub_resp = json_client.post(
                f"/api/v1/kb/docs/{doc_id}/submit",
                json={"comment": f"提交审核-{ctx.kind}"},
                headers=h_sub,
            )
            assert sub_resp.status_code == 200, f"{ctx.label}: {sub_resp.text}"
            sub_data = sub_resp.json()
            assert sub_data["reviewStatus"] == "pending"
            _assert_audit_chain_and_entry(
                engine,
                request_id=sub_resp.headers["X-Request-ID"],
                action="KnowledgePage.submit",
                entity_type="KnowledgePage",
                ctx=ctx,
            )

            with Session(engine) as session:
                ev_versions = list(
                    session.scalars(
                        select(EntityVersion.version)
                        .where(
                            EntityVersion.entity_type == "KnowledgePage",
                            EntityVersion.entity_id == doc_id,
                        )
                        .order_by(EntityVersion.version.asc())
                    )
                )
                expected_versions = [1, 2] if ctx.kind in {"agent", "subagent"} else [1, 2, 3]
                assert ev_versions == expected_versions
                rev_row = session.scalar(select(KbReview).where(KbReview.page_id == UUID(doc_id)))
                assert rev_row is not None and rev_row.status == "pending"

            # 2d. 在三条路径下检索刚提交的文档均能召回
            h_search = _activate_context(json_client, ctx)
            search_resp = json_client.get(
                "/api/v1/kb/search",
                params={"q": kw},
                headers={k: v for k, v in h_search.items() if k == "Authorization"},
            )
            assert search_resp.status_code == 200
            hit_ids = [item["id"] for item in search_resp.json()["items"]]
            assert doc_id in hit_ids

            # 2e. 另建一条草稿用于验证 24h /agent/suggestions/{id}/undo 撤销联动与版本连续递增
            h_draft = _activate_context(json_client, ctx)
            draft_resp = json_client.post(
                "/api/v1/kb/docs",
                json={"spaceId": str(pub_space.id), "title": f"可撤销 {kw}", "contentMd": "tmp"},
                headers=h_draft,
            )
            assert draft_resp.status_code == 201
            draft_id = str(draft_resp.json()["id"])
            draft_undo_id = str(draft_resp.json()["undoId"])

            # 撤销为 Critical 档：Web 真人 / API Token 可撤销；Agent 调用被阻断 403
            if ctx.kind in {"agent", "subagent"}:
                h_agent_undo = _activate_context(json_client, ctx)
                denied_undo = json_client.post(
                    f"/api/v1/agent/suggestions/{draft_undo_id}/undo",
                    headers=h_agent_undo,
                )
                assert denied_undo.status_code == 403
                assert denied_undo.json()["code"] == "AI_AUTONOMY_CAPPED"
                # 切回 Web 真人完成 24h 撤销
                csrf_undo = _login_web_human(json_client, admin_name)
                undo_resp = json_client.post(
                    f"/api/v1/agent/suggestions/{draft_undo_id}/undo",
                    headers={"X-CSRF-Token": csrf_undo, "Idempotency-Key": _next_key("kb-undo")},
                )
            else:
                h_human_undo = _activate_context(json_client, ctx)
                undo_resp = json_client.post(
                    f"/api/v1/agent/suggestions/{draft_undo_id}/undo",
                    headers=h_human_undo,
                )
            assert undo_resp.status_code == 200, undo_resp.text
            assert undo_resp.json()["undone"] is True
            with Session(engine) as session:
                archived_page = session.get(KbPage, UUID(draft_id))
                assert archived_page is not None and archived_page.status == "archived"
                draft_versions = list(
                    session.scalars(
                        select(EntityVersion.version)
                        .where(
                            EntityVersion.entity_type == "KnowledgePage",
                            EntityVersion.entity_id == draft_id,
                        )
                        .order_by(EntityVersion.version.asc())
                    )
                )
                assert draft_versions == [1, 2]
                assert verify_chain(session).ok

            # 撤销归档后不再被 /kb/search 召回
            h_search_after = _activate_context(json_client, ctx)
            search_after = json_client.get(
                "/api/v1/kb/search",
                params={"q": f"可撤销 {kw}"},
                headers={k: v for k, v in h_search_after.items() if k == "Authorization"},
            )
            assert search_after.status_code == 200
            assert search_after.json()["total"] == 0

        # 3. 空间 ACL 检索隔离三路径一致性：
        #    - finance 角色三条路径均可见 finance_only 文档并命中检索；
        #    - viewer 角色三条路径对 finance_only 文档均返回 404 且检索 0 召回。
        finance_contexts = _build_three_path_contexts(
            json_client,
            user_id=finance_id,
            username=finance_name,
            roles=(Role.FINANCE.value,),
            parent_scopes=["document:read"],
            subagent_scopes=["document:read"],
            required_permission="document:read",
        )
        for f_ctx in finance_contexts:
            h_fin = _activate_context(json_client, f_ctx)
            auth_h = {k: v for k, v in h_fin.items() if k == "Authorization"}
            detail = json_client.get(f"/api/v1/kb/docs/{fin_doc_id}", headers=auth_h)
            assert detail.status_code == 200, f"{f_ctx.label}: {detail.text}"
            sr = json_client.get("/api/v1/kb/search", params={"q": fin_secret_kw}, headers=auth_h)
            assert sr.status_code == 200
            assert [it["id"] for it in sr.json()["items"]] == [fin_doc_id]

        viewer_contexts = _build_three_path_contexts(
            json_client,
            user_id=viewer_id,
            username=viewer_name,
            roles=(Role.VIEWER.value,),
            parent_scopes=["document:read"],
            subagent_scopes=["document:read"],
            required_permission="document:read",
        )
        for v_ctx in viewer_contexts:
            h_vw = _activate_context(json_client, v_ctx)
            auth_h = {k: v for k, v in h_vw.items() if k == "Authorization"}
            assert (
                json_client.get(f"/api/v1/kb/docs/{fin_doc_id}", headers=auth_h).status_code == 404
            )
            sr = json_client.get("/api/v1/kb/search", params={"q": fin_secret_kw}, headers=auth_h)
            assert sr.status_code == 200
            assert sr.json()["total"] == 0
            assert sr.json()["items"] == []

        # 4. ai_mode="off" 阻断 Agent 创建/提交知识页，同时 Web/Token 真人仍可用
        with Session(engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=admin_id)
        try:
            off_ctx = admin_contexts[1]
            off_h = _activate_context(json_client, off_ctx)
            off_create = json_client.post(
                "/api/v1/kb/docs",
                json={"spaceId": str(pub_space.id), "title": "关闭态禁写", "contentMd": "x"},
                headers=off_h,
            )
            assert off_create.status_code == 409
            assert off_create.json()["code"] == "AI_MODE_OFF"

            off_h2 = _activate_context(json_client, off_ctx)
            off_submit = json_client.post(
                f"/api/v1/kb/docs/{created_doc_ids[0]}/submit",
                json={"comment": "off"},
                headers=off_h2,
            )
            assert off_submit.status_code == 409
            assert off_submit.json()["code"] == "AI_MODE_OFF"
        finally:
            with Session(engine) as session, session.begin():
                set_ai_mode(session, "normal", updated_by=admin_id)

        # 5. reviewer 审批其中一篇以确认审查闭环不影响审计哈希链
        csrf_rev = _login_web_human(json_client, reviewer_name)
        with Session(engine) as session:
            pending_rev = session.scalar(
                select(KbReview).where(KbReview.page_id == UUID(created_doc_ids[0]))
            )
            assert pending_rev is not None
            rev_id = str(pending_rev.id)
        decided = json_client.post(
            f"/api/v1/kb/reviews/{rev_id}/decide",
            json={"decision": "approve", "comment": "通过"},
            headers={"X-CSRF-Token": csrf_rev, "Idempotency-Key": _next_key("rev-ok")},
        )
        assert decided.status_code == 200
        with Session(engine) as session:
            assert verify_chain(session).ok
    finally:
        _app(json_client).dependency_overrides.clear()
        json_client.cookies.clear()


# ==============================================================================
# P4-03: 平台集成三路径一致性
# ==============================================================================


def test_p4_03_integrations_three_paths_consistency(json_client: TestClient) -> None:
    """P4-03：integrations/imports -> preview -> confirm 三路径溯源、版本、撤销与 AI 开关。"""
    engine = _engine(json_client)
    admin_id, admin_name = _create_user_with_roles(
        engine, prefix="p403-adm", roles=(Role.ADMIN.value,)
    )
    viewer_id, viewer_name = _create_user_with_roles(
        engine, prefix="p403-vw", roles=(Role.VIEWER.value,)
    )

    try:
        contexts = _build_three_path_contexts(
            json_client,
            user_id=admin_id,
            username=admin_name,
            roles=(Role.ADMIN.value,),
            parent_scopes=[
                "integration:read",
                "integration:write",
                "integration:import",
                "agent_suggestion:create",
            ],
            subagent_scopes=[
                "integration:read",
                "integration:import",
                "agent_suggestion:create",
            ],
            required_permission="integration:import",
        )

        staging_ids: list[str] = []
        for idx, ctx in enumerate(contexts, start=1):
            csv_bytes = (
                "TODO_订单号,TODO_MSKU,TODO_数量,TODO_订购时间,TODO_商品金额,TODO_币种\n"
                f"ORD-P403-{idx}-1,SKU-A,2,2026-11-01,19.99,USD\n"
                f"ORD-P403-{idx}-2,SKU-B,1,2026-11-02,29.50,USD\n"
            ).encode()

            # 1. 上传
            h_up = _activate_context(json_client, ctx)
            up_resp = json_client.post(
                "/api/v1/integrations/imports",
                headers=h_up,
                files={"file": (f"lingxing_orders_{ctx.kind}_{idx}.csv", csv_bytes, "text/csv")},
                data={"meta": json.dumps({"platform": "lingxing", "kind": "orders"})},
            )
            assert up_resp.status_code == 201, f"{ctx.label}: {up_resp.text}"
            up_data = up_resp.json()
            batch_id = str(up_data["batchId"])
            staging_id = str(up_data["stagingId"])
            staging_ids.append(staging_id)
            assert batch_id == staging_id
            assert up_data["status"] == "uploaded"
            assert up_data["undoId"]
            _assert_audit_chain_and_entry(
                engine,
                request_id=up_resp.headers["X-Request-ID"],
                action="IngestBatch.create",
                entity_type="IngestBatch",
                ctx=ctx,
            )

            # 2. 预览（entity_id=None，仅更新暂存预览态且不投射正式业务表）
            h_prev = _activate_context(json_client, ctx)
            prev_resp = json_client.post(
                f"/api/v1/integrations/imports/{staging_id}/preview",
                headers=h_prev,
                json={"maxSampleRows": 5},
            )
            assert prev_resp.status_code == 200, f"{ctx.label}: {prev_resp.text}"
            prev_data = prev_resp.json()
            assert prev_data["status"] == "previewed"
            assert prev_data["counts"]["landed"] == 2
            assert len(prev_data["preview"]["sampleRows"]) == 2

            # 3. 确认
            h_conf = _activate_context(json_client, ctx)
            conf_resp = json_client.post(
                f"/api/v1/integrations/imports/{staging_id}/confirm",
                headers=h_conf,
                json={"reason": f"核对无误-{ctx.kind}"},
            )
            assert conf_resp.status_code == 200, f"{ctx.label}: {conf_resp.text}"
            conf_data = conf_resp.json()
            assert conf_data["status"] == "confirmed"
            assert conf_data["reverseAction"] == "IngestBatch.revert_confirm"
            confirm_undo_id = str(conf_data["undoId"])
            _assert_audit_chain_and_entry(
                engine,
                request_id=conf_resp.headers["X-Request-ID"],
                action="IngestBatch.confirm",
                entity_type="IngestBatch",
                ctx=ctx,
            )

            with Session(engine) as session:
                batch_row = session.get(ImportBatch, UUID(batch_id))
                staging_row = session.get(IntegrationImportStaging, UUID(staging_id))
                assert batch_row is not None and staging_row is not None
                assert batch_row.status == "cleansed"
                assert batch_row.counts_json["landed"] == 2
                assert batch_row.connector_id == "lingxing.orders"
                assert batch_row.source == "file"
                assert batch_row.kind == "orders"
                assert batch_row.on_behalf_of == ctx.expected_on_behalf_of
                assert staging_row.status == "confirmed"

                versions = list(
                    session.scalars(
                        select(EntityVersion)
                        .where(
                            EntityVersion.entity_type == "IngestBatch",
                            EntityVersion.entity_id == staging_id,
                        )
                        .order_by(EntityVersion.version.asc())
                    )
                )
                assert [v.version for v in versions] == [1, 2]
                assert versions[0].source_file == f"lingxing_orders_{ctx.kind}_{idx}.csv"
                assert versions[1].actor_type == ctx.expected_actor_type
                assert versions[1].on_behalf_of == ctx.expected_on_behalf_of
                assert versions[1].delegation_id == ctx.expected_delegation_id
                assert bool(versions[1].is_subagent) is ctx.expected_is_subagent
                assert versions[1].channel == ctx.expected_channel

                undo_row = session.get(AgentUndo, UUID(confirm_undo_id))
                assert undo_row is not None and undo_row.entity_type == "IngestBatch"

            # 4. 24h 撤销确认（Web/Token 直接撤销；Agent 切回真人撤销）
            if ctx.kind in {"agent", "subagent"}:
                csrf_undo = _login_web_human(json_client, admin_name)
                undo_resp = json_client.post(
                    f"/api/v1/agent/suggestions/{confirm_undo_id}/undo",
                    headers={"X-CSRF-Token": csrf_undo, "Idempotency-Key": _next_key("imp-undo")},
                )
            else:
                h_undo = _activate_context(json_client, ctx)
                undo_resp = json_client.post(
                    f"/api/v1/agent/suggestions/{confirm_undo_id}/undo",
                    headers=h_undo,
                )
            assert undo_resp.status_code == 200, undo_resp.text
            assert undo_resp.json()["undone"] is True
            with Session(engine) as session:
                st_after = session.get(IntegrationImportStaging, UUID(staging_id))
                b_after = session.get(ImportBatch, UUID(batch_id))
                assert st_after is not None and st_after.status == "undone"
                assert b_after is not None and b_after.status == "superseded"
                versions_after = list(
                    session.scalars(
                        select(EntityVersion.version)
                        .where(
                            EntityVersion.entity_type == "IngestBatch",
                            EntityVersion.entity_id == staging_id,
                        )
                        .order_by(EntityVersion.version.asc())
                    )
                )
                assert versions_after == [1, 2, 3]
                assert verify_chain(session).ok

        # 5. 越权拦截：缺权用户三路径 404 + 子智能体委托交集缺权 404 + Agent 调 critical 接口 403
        viewer_contexts = _build_three_path_contexts(
            json_client,
            user_id=viewer_id,
            username=viewer_name,
            roles=(Role.VIEWER.value,),
            parent_scopes=["document:read"],
            subagent_scopes=[],
            required_permission=None,
        )
        for v_ctx in viewer_contexts:
            h_v = _activate_context(json_client, v_ctx)
            denied_imp = json_client.post(
                "/api/v1/integrations/imports",
                headers=h_v,
                json={"platform": "lingxing", "kind": "orders"},
            )
            assert denied_imp.status_code == 404

        _, narrowed_no_import, _ = _issue_delegated_agent_principals(
            json_client,
            user_id=admin_id,
            roles=(Role.ADMIN.value,),
            parent_scopes=["integration:read", "integration:import"],
            subagent_scopes=["integration:read"],
            required_permission="integration:read",
        )
        json_client.cookies.clear()
        _app(json_client).dependency_overrides[get_principal] = lambda: narrowed_no_import
        assert (
            json_client.post(
                "/api/v1/integrations/imports",
                headers={"Idempotency-Key": _next_key("narrow-imp")},
                json={"platform": "lingxing", "kind": "orders"},
            ).status_code
            == 404
        )

        h_crit = _activate_context(json_client, contexts[1])
        crit_resp = json_client.put(
            "/api/v1/integrations/ledger-targets/kingdee",
            headers=h_crit,
            json={"mode": "xlsx_template", "enabled": True},
        )
        assert crit_resp.status_code == 403

        # 6. ai_mode="off" 阻断 Agent 对 uploads / preview / confirm 调用（409 AI_MODE_OFF）
        #    先由 Web 真人创建一个未撤销的新批次用于测试 preview/confirm 在 ai_mode="off" 下的阻断
        csrf_live = _login_web_human(json_client, admin_name)
        live_up = json_client.post(
            "/api/v1/integrations/imports",
            headers={"X-CSRF-Token": csrf_live, "Idempotency-Key": _next_key("live-up")},
            json={
                "platform": "sellfox",
                "kind": "orders",
                "fileName": "sellfox_live.csv",
                "headers": ["TODO_订单号", "TODO_MSKU"],
                "rows": [{"TODO_订单号": "SF-99", "TODO_MSKU": "SKU-99"}],
            },
        )
        assert live_up.status_code == 201
        live_staging_id = str(live_up.json()["stagingId"])

        with Session(engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=admin_id)
        try:
            for agent_ctx in (contexts[1], contexts[2]):
                h_off_up = _activate_context(json_client, agent_ctx)
                r_up = json_client.post(
                    "/api/v1/integrations/imports",
                    headers=h_off_up,
                    json={
                        "platform": "sellfox",
                        "kind": "orders",
                        "fileName": "blocked.csv",
                        "headers": ["TODO_订单号"],
                        "rows": [{"TODO_订单号": "BLK-1"}],
                    },
                )
                assert r_up.status_code == 409
                assert r_up.json()["code"] == "AI_MODE_OFF"

                h_off_prev = _activate_context(json_client, agent_ctx)
                r_prev = json_client.post(
                    f"/api/v1/integrations/imports/{live_staging_id}/preview",
                    headers=h_off_prev,
                    json={"maxSampleRows": 5},
                )
                assert r_prev.status_code == 409
                assert r_prev.json()["code"] == "AI_MODE_OFF"

                h_off_conf = _activate_context(json_client, agent_ctx)
                r_conf = json_client.post(
                    f"/api/v1/integrations/imports/{live_staging_id}/confirm",
                    headers=h_off_conf,
                    json={"reason": "should block"},
                )
                assert r_conf.status_code == 409
                assert r_conf.json()["code"] == "AI_MODE_OFF"
        finally:
            with Session(engine) as session, session.begin():
                set_ai_mode(session, "normal", updated_by=admin_id)

        with Session(engine) as session:
            assert verify_chain(session).ok
    finally:
        _app(json_client).dependency_overrides.clear()
        json_client.cookies.clear()
