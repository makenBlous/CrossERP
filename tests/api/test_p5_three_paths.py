"""Stage 10 窗口 `S10-5B`：`P5-01`/`P5-02`/`P5-03` 三路径一致性端到端测试套件。

覆盖四类执行上下文（三条路径）：
1. Web 真人 Cookie 会话（带 `X-CSRF-Token` 校验）；
2. 主智能体（带数据库签发 `Delegation` 委托通行证）；
3. 子智能体（经 `narrow_subagent_principal` 权限交集收窄）；
4. Bearer API Token（无 Cookie/CSRF）。
"""

# 测试文案沿用项目中文口径。
# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import itertools
import json
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.agent.guard import (
    CrossErpGuardMiddleware,
    DelegationManager,
    set_ai_mode,
)
from crosserp.api.errors import APIError
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    AdAllocation,
    AdSpendDaily,
    AgentUndo,
    Approval,
    AppUser,
    AuditLog,
    CrmCustomer,
    CrmLead,
    CrmOpportunity,
    CrmTicket,
    Delegation,
    HrEmployee,
    HrLeaveRequest,
    HrPayrollRun,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    ImportBatch,
    OfficeAnnouncement,
    OfficeAsset,
    OfficeContract,
    OfficeSupply,
    OfficeSupplyRequest,
    SalesOrder,
    Sku,
    SkuCost,
    Store,
    UserRole,
    UserStoreGrant,
    WorkflowRule,
)
from crosserp.im.channel_protocol import compute_callback_signature
from crosserp.platform.approval_effect import build_effect
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import ActorType, Principal, get_principal

_TEST_PASSWORD = "P5ThreePath-test-password-123!"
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
    extra_permissions: tuple[str, ...] = (),
    store_ids: tuple[UUID, ...] = (),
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
        for perm in extra_permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="p5 three-path test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        for store_id in store_ids:
            session.add(
                UserStoreGrant(
                    user_id=user.id,
                    store_id=store_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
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
        json={"name": f"p5-3p-{uuid4().hex[:8]}"},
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


def _read_headers(headers: dict[str, str]) -> dict[str, str]:
    """从激活后的请求头提取 GET 请求需要的 Authorization 头。"""
    return {k: v for k, v in headers.items() if k == "Authorization"}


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
            principal=main_agent,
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


def _assert_audit_chain_and_entry(
    engine: Any,
    *,
    request_id: str,
    action: str,
    entity_type: str,
    ctx: _PathContext,
) -> AuditLog:
    """验证整条 AuditLog 哈希链完整性，并校验目标审计行的 6 项身份与委托字段。"""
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


def _undo_via_human_if_agent(
    client: TestClient,
    *,
    undo_id: str,
    ctx: _PathContext,
    human_username: str,
    engine: Any,
    entity_type: str,
) -> dict[str, Any]:
    """执行 24h 撤销：Agent/Subagent 调临界撤销拦截 403，真人 Web/Token 撤销成功并校验审计链。"""
    if ctx.kind in {"agent", "subagent"}:
        h_agent = _activate_context(client, ctx)
        denied = client.post(
            f"/api/v1/agent/suggestions/{undo_id}/undo",
            headers=h_agent,
        )
        assert denied.status_code == 403, denied.text
        assert denied.json()["code"] == "AI_AUTONOMY_CAPPED"
        csrf_human = _login_web_human(client, human_username)
        human_ctx = _PathContext(
            label="Web 真人代撤销",
            kind="web",
            user_id=ctx.user_id,
            username=human_username,
            expected_actor_type="human",
            expected_on_behalf_of=None,
            expected_delegation_id=None,
            expected_is_subagent=False,
            expected_channel="web",
            csrf=csrf_human,
            session_cookie=str(client.cookies["crosserp_session"]),
        )
        h_undo = _activate_context(client, human_ctx)
        resp = client.post(
            f"/api/v1/agent/suggestions/{undo_id}/undo",
            headers=h_undo,
        )
        assert resp.status_code == 200, resp.text
        _assert_audit_chain_and_entry(
            engine,
            request_id=resp.headers["X-Request-ID"],
            action="AgentSuggestion.undo",
            entity_type=entity_type,
            ctx=human_ctx,
        )
        return cast(dict[str, Any], resp.json())

    h_undo = _activate_context(client, ctx)
    resp = client.post(
        f"/api/v1/agent/suggestions/{undo_id}/undo",
        headers=h_undo,
    )
    assert resp.status_code == 200, resp.text
    _assert_audit_chain_and_entry(
        engine,
        request_id=resp.headers["X-Request-ID"],
        action="AgentSuggestion.undo",
        entity_type=entity_type,
        ctx=ctx,
    )
    return cast(dict[str, Any], resp.json())


# ==============================================================================
# P5-01: HR 三路径一致性
# ==============================================================================


def test_p5_01_hr_three_paths_consistency(json_client: TestClient) -> None:
    """P5-01：HR 请假 24h 撤销、critical 算薪拦截、部门/本人范围一致、ai_mode=off 阻断。"""
    engine = _engine(json_client)
    admin_id, admin_name = _create_user_with_roles(
        engine, prefix="p501-adm", roles=(Role.ADMIN.value,)
    )
    emp_a_uid, emp_a_uname = _create_user_with_roles(
        engine,
        prefix="p501-empa",
        roles=("employee",),
        extra_permissions=("agent_suggestion:create",),
    )
    emp_b_uid, _ = _create_user_with_roles(
        engine,
        prefix="p501-empb",
        roles=("employee",),
        extra_permissions=("agent_suggestion:create",),
    )
    dept_mgr_id, dept_mgr_name = _create_user_with_roles(
        engine,
        prefix="p501-dmgr",
        roles=("department_manager",),
    )

    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        dept_role = session.scalar(select(IamRole).where(IamRole.slug == "department_manager"))
        assert dept_role is not None
        for entity_key in (
            "Employee",
            "employee_record:read",
            "LeaveRequest",
            "leave_application:read",
        ):
            session.add(
                IamDataScopeRule(
                    id=uuid4(),
                    name=f"p501-dept-a-{entity_key}",
                    role_id=dept_role.id,
                    entity=entity_key,
                    scope_type="department",
                    values=["dept_a"],
                    updated_at=now,
                )
            )

    try:
        # 1. Web 真人初始化两个部门员工及已核实薪资规则
        csrf_adm = _login_web_human(json_client, admin_name)
        r_ea = json_client.post(
            "/api/v1/hr/employees",
            json={
                "employeeNo": f"EMP-P5A-{uuid4().hex[:5]}",
                "userId": str(emp_a_uid),
                "name": "员工甲",
                "departmentCode": "dept_a",
                "employmentStatus": "active",
                "leaveBalanceDays": 10,
                "baseSalary": {"amountMinor": to_amount_minor(Decimal("12000")), "currency": "CNY"},
            },
            headers={"X-CSRF-Token": csrf_adm, "Idempotency-Key": _next_key("emp-a")},
        )
        r_eb = json_client.post(
            "/api/v1/hr/employees",
            json={
                "employeeNo": f"EMP-P5B-{uuid4().hex[:5]}",
                "userId": str(emp_b_uid),
                "name": "员工乙",
                "departmentCode": "dept_b",
                "employmentStatus": "active",
                "leaveBalanceDays": 10,
                "baseSalary": {"amountMinor": to_amount_minor(Decimal("15000")), "currency": "CNY"},
            },
            headers={"X-CSRF-Token": csrf_adm, "Idempotency-Key": _next_key("emp-b")},
        )
        assert r_ea.status_code == 201 and r_eb.status_code == 201
        emp_a_id = str(r_ea.json()["id"])
        emp_b_id = str(r_eb.json()["id"])

        rule_resp = json_client.post(
            "/api/v1/hr/payroll-rules",
            json={
                "city": "SH",
                "effectiveFrom": "2026-01-01",
                "pensionRate": "0.08",
                "medicalRate": "0.02",
                "unemploymentRate": "0.005",
                "housingFundRate": "0.07",
                "baseMinAmount": "7000",
                "baseMaxAmount": "36000",
                "taxThresholdAmount": "5000",
            },
            headers={"X-CSRF-Token": csrf_adm, "Idempotency-Key": _next_key("p501-rule")},
        )
        assert rule_resp.status_code == 201, rule_resp.text
        rule_id = str(rule_resp.json()["id"])
        verify_resp = json_client.post(
            f"/api/v1/hr/payroll-rules/{rule_id}/verify",
            json={"comment": "P5-01 规则核实", "expectedVersion": 1},
            headers={"X-CSRF-Token": csrf_adm, "Idempotency-Key": _next_key("p501-verify")},
        )
        assert verify_resp.status_code == 200, verify_resp.text

        # 为员工乙创建一条待审请假单用于隔离对照
        _login_web_human(json_client, admin_name)
        csrf_adm2 = str(json_client.cookies["crosserp_csrf"])
        eb_leave = json_client.post(
            "/api/v1/hr/leave-requests",
            json={
                "employeeId": emp_b_id,
                "leaveType": "annual",
                "startDate": "2026-11-21",
                "endDate": "2026-11-21",
                "reason": "部门乙员工请假",
            },
            headers={"X-CSRF-Token": csrf_adm2, "Idempotency-Key": _next_key("eb-leave")},
        )
        assert eb_leave.status_code == 201, eb_leave.text
        eb_leave_id = str(eb_leave.json()["id"])

        # 2. Web CSRF 403 校验（缺 X-CSRF-Token）
        _login_web_human(json_client, emp_a_uname)
        no_csrf = json_client.post(
            "/api/v1/hr/leave-requests",
            json={
                "employeeId": emp_a_id,
                "leaveType": "annual",
                "startDate": "2026-11-05",
                "endDate": "2026-11-05",
                "reason": "缺CSRF校验",
            },
            headers={"Idempotency-Key": _next_key("hr-nocsrf")},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "CSRF_INVALID"

        # 3. 四上下文下单 POST /hr/leave-requests (medium):
        #    24h LeaveRequest.cancel_draft 撤销 + Approval 待审
        emp_contexts = _build_three_path_contexts(
            json_client,
            user_id=emp_a_uid,
            username=emp_a_uname,
            roles=("employee",),
            parent_scopes=[
                "leave_application:read",
                "leave_application:create",
                "agent_suggestion:create",
            ],
            subagent_scopes=[
                "leave_application:read",
                "leave_application:create",
                "agent_suggestion:create",
            ],
            required_permission="leave_application:create",
        )

        for idx, ctx in enumerate(emp_contexts, start=1):
            day = f"2026-12-0{idx}"
            h_leave = _activate_context(json_client, ctx)
            leave_resp = json_client.post(
                "/api/v1/hr/leave-requests",
                json={
                    "employeeId": emp_a_id,
                    "leaveType": "annual",
                    "startDate": day,
                    "endDate": day,
                    "reason": f"P501请假-{ctx.kind}",
                },
                headers=h_leave,
            )
            assert leave_resp.status_code == 201, f"{ctx.label}: {leave_resp.text}"
            leave_body = leave_resp.json()
            assert leave_body["status"] == "pending"
            assert leave_body["undoAction"] == "LeaveRequest.cancel_draft"
            leave_id = str(leave_body["id"])
            approval_id = str(leave_body["approvalId"])
            undo_id = str(leave_body["undoId"])

            _assert_audit_chain_and_entry(
                engine,
                request_id=leave_resp.headers["X-Request-ID"],
                action="LeaveRequest.create",
                entity_type="LeaveRequest",
                ctx=ctx,
            )
            with Session(engine) as session:
                lr = session.get(HrLeaveRequest, UUID(leave_id))
                ap = session.get(Approval, UUID(approval_id))
                assert lr is not None and lr.status == "pending"
                assert ap is not None and ap.state == "pending"

            # 24h LeaveRequest.cancel_draft 撤销
            undo_body = _undo_via_human_if_agent(
                json_client,
                undo_id=undo_id,
                ctx=ctx,
                human_username=emp_a_uname,
                engine=engine,
                entity_type="LeaveRequest",
            )
            assert undo_body["undone"] is True
            with Session(engine) as session:
                lr_after = session.get(HrLeaveRequest, UUID(leave_id))
                ap_after = session.get(Approval, UUID(approval_id))
                u_after = session.get(AgentUndo, UUID(undo_id))
                assert lr_after is not None and lr_after.status == "cancelled"
                assert ap_after is not None and ap_after.state == "withdrawn"
                assert u_after is not None and u_after.undone_at is not None

            # 本人范围一致：四上下文 GET /hr/leave-requests 均看不到 dept_b 员工乙的请假单
            h_list = _activate_context(json_client, ctx)
            mine_list = json_client.get("/api/v1/hr/leave-requests", headers=_read_headers(h_list))
            assert mine_list.status_code == 200
            mine_ids = {item["id"] for item in mine_list.json()["items"]}
            assert leave_id in mine_ids
            assert eb_leave_id not in mine_ids

        # 4. 部门范围三路径一致：dept_mgr 在四上下文仅见 dept_a，越权读 dept_b 员工返回 404
        dept_contexts = _build_three_path_contexts(
            json_client,
            user_id=dept_mgr_id,
            username=dept_mgr_name,
            roles=("department_manager",),
            parent_scopes=["employee_record:read", "leave_application:read"],
            subagent_scopes=["employee_record:read", "leave_application:read"],
            required_permission="employee_record:read",
        )
        for d_ctx in dept_contexts:
            h_dm = _activate_context(json_client, d_ctx)
            rh = _read_headers(h_dm)
            emps_res = json_client.get("/api/v1/hr/employees", headers=rh)
            assert emps_res.status_code == 200
            assert [it["id"] for it in emps_res.json()["items"]] == [emp_a_id]
            assert (
                json_client.get(f"/api/v1/hr/employees/{emp_b_id}", headers=rh).status_code == 404
            )
            leaves_res = json_client.get("/api/v1/hr/leave-requests", headers=rh)
            assert leaves_res.status_code == 200
            leave_ids_dm = {it["id"] for it in leaves_res.json()["items"]}
            assert eb_leave_id not in leave_ids_dm

        # 5. critical 算薪接口：Agent/Subagent 拦截 403，Web 真人 / Bearer Token 成功并落审计
        admin_contexts = _build_three_path_contexts(
            json_client,
            user_id=admin_id,
            username=admin_name,
            roles=(Role.ADMIN.value,),
            parent_scopes=[
                "salary_slip:create",
                "salary_slip:read",
                "leave_application:create",
                "employee_record:write",
            ],
            subagent_scopes=[
                "salary_slip:create",
                "salary_slip:read",
                "leave_application:create",
                "employee_record:write",
            ],
            required_permission="salary_slip:create",
        )
        calc_periods = ("2026-09", "2026-10", "2026-11", "2026-12")
        for a_ctx, calc_period in zip(admin_contexts, calc_periods, strict=True):
            h_calc = _activate_context(json_client, a_ctx)
            calc_resp = json_client.post(
                "/api/v1/hr/payroll-runs/calculate",
                json={
                    "period": calc_period,
                    "ruleId": rule_id,
                    "employeeIds": [emp_a_id],
                },
                headers=h_calc,
            )
            if a_ctx.kind in {"agent", "subagent"}:
                assert calc_resp.status_code == 403, f"{a_ctx.label}: {calc_resp.text}"
                assert calc_resp.json()["code"] == "AI_AUTONOMY_CAPPED"
            else:
                assert calc_resp.status_code == 200, f"{a_ctx.label}: {calc_resp.text}"
                run_id = UUID(str(calc_resp.json()["id"]))
                _assert_audit_chain_and_entry(
                    engine,
                    request_id=calc_resp.headers["X-Request-ID"],
                    action="PayrollRun.calculate",
                    entity_type="PayrollRun",
                    ctx=a_ctx,
                )
                with Session(engine) as session:
                    assert session.get(HrPayrollRun, run_id) is not None

        # 6. 子智能体权限交集收窄：去掉 leave_application:create 后被拒绝 404
        _, narrowed_no_leave, _ = _issue_delegated_agent_principals(
            json_client,
            user_id=emp_a_uid,
            roles=("employee",),
            parent_scopes=["leave_application:read", "leave_application:create"],
            subagent_scopes=["leave_application:read"],
            required_permission="leave_application:read",
        )
        json_client.cookies.clear()
        _app(json_client).dependency_overrides[get_principal] = lambda: narrowed_no_leave
        narrow_denied = json_client.post(
            "/api/v1/hr/leave-requests",
            json={
                "employeeId": emp_a_id,
                "leaveType": "annual",
                "startDate": "2026-12-15",
                "endDate": "2026-12-15",
                "reason": "收窄拦截",
            },
            headers={"Idempotency-Key": _next_key("hr-narrow")},
        )
        assert narrow_denied.status_code == 404

        # 7. ai_mode="off" 阻断 Agent 算薪/建档及 Guard 委托校验 409 AI_MODE_OFF，真人不受影响
        with Session(engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=admin_id)
        try:
            for agent_ctx in (admin_contexts[1], admin_contexts[2]):
                h_calc_off = _activate_context(json_client, agent_ctx)
                r_calc_off = json_client.post(
                    "/api/v1/hr/payroll-runs/calculate",
                    json={"period": "2026-12", "ruleId": rule_id, "employeeIds": [emp_a_id]},
                    headers=h_calc_off,
                )
                assert r_calc_off.status_code == 409, r_calc_off.text
                assert r_calc_off.json()["code"] == "AI_MODE_OFF"

                h_emp_off = _activate_context(json_client, agent_ctx)
                r_emp_off = json_client.post(
                    "/api/v1/hr/employees",
                    json={
                        "employeeNo": f"EMP-OFF-{uuid4().hex[:4]}",
                        "name": "关闭态禁建员工",
                        "departmentCode": "dept_a",
                    },
                    headers=h_emp_off,
                )
                assert r_emp_off.status_code == 409, r_emp_off.text
                assert r_emp_off.json()["code"] == "AI_MODE_OFF"

            # Guard 入口校验请假写动作同样因 ai_mode="off" 阻断 409 AI_MODE_OFF
            with Session(engine) as session:
                agent_principal = emp_contexts[1].principal
                assert agent_principal is not None
                with pytest.raises(APIError) as exc_info:
                    CrossErpGuardMiddleware.check_before_call(
                        session,
                        permission_service=_permission_service(json_client),
                        principal=agent_principal,
                        delegation_id=UUID(str(agent_principal.delegation_id)),
                        raw_session_token=None,
                        required_permission="leave_application:create",
                    )
                assert exc_info.value.status_code == 409
                assert exc_info.value.code.value == "AI_MODE_OFF"

            # 真人仍可提交请假
            h_human_ok = _activate_context(json_client, emp_contexts[0])
            r_human_ok = json_client.post(
                "/api/v1/hr/leave-requests",
                json={
                    "employeeId": emp_a_id,
                    "leaveType": "annual",
                    "startDate": "2026-12-20",
                    "endDate": "2026-12-20",
                    "reason": "AI关闭态真人正常提交",
                },
                headers=h_human_ok,
            )
            assert r_human_ok.status_code == 201, r_human_ok.text
        finally:
            with Session(engine) as session, session.begin():
                set_ai_mode(session, "normal", updated_by=admin_id)

        with Session(engine) as session:
            assert verify_chain(session).ok
    finally:
        _app(json_client).dependency_overrides.clear()
        json_client.cookies.clear()


# ==============================================================================
# P5-02a: CRM 三路径一致性
# ==============================================================================


def test_p5_02_crm_three_paths_consistency(json_client: TestClient) -> None:
    """P5-02(CRM)：四上下文客户/线索转化/商机赢单+撤销、工单回复L2待审、CSRF与AI开关。"""
    engine = _engine(json_client)
    admin_id, admin_name = _create_user_with_roles(
        engine, prefix="p502c-adm", roles=(Role.ADMIN.value,)
    )
    approver_id, approver_name = _create_user_with_roles(
        engine, prefix="p502c-apr", roles=(Role.ADMIN.value,)
    )
    _seed_workflow_rule(engine, "ticket", approver_id)

    now = datetime.now(UTC)
    store_id = uuid4()
    sku_code = f"SKU-P5C-{uuid4().hex[:6]}"
    with Session(engine) as session, session.begin():
        session.add(
            Store(
                id=store_id,
                name="CRM三路径测试店",
                platform="amazon",
                marketplace="amazon.com",
                currency="USD",
                version=1,
            )
        )
        session.flush()
        session.add(
            Sku(
                id=uuid4(),
                store_id=store_id,
                platform_sku=f"PLT-{sku_code}",
                internal_sku=sku_code,
                title="CRM测试商品",
                aliases_json=[],
                active=True,
                created_at=now,
                updated_at=now,
            )
        )

    try:
        # 1. Web CSRF 403 校验
        _login_web_human(json_client, admin_name)
        no_csrf = json_client.post(
            "/api/v1/crm/accounts",
            json={"name": "NoCsrf Customer"},
            headers={"Idempotency-Key": _next_key("crm-nocsrf")},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "CSRF_INVALID"

        # 2. 构建四上下文（Web / 主智能体 / 子智能体 / Bearer Token）
        contexts = _build_three_path_contexts(
            json_client,
            user_id=admin_id,
            username=admin_name,
            roles=(Role.ADMIN.value,),
            parent_scopes=[
                "customer:read",
                "customer:create",
                "customer:write",
                "lead:read",
                "lead:create",
                "lead:write",
                "ticket:read",
                "ticket:create",
                "ticket:write",
                "agent_suggestion:create",
            ],
            subagent_scopes=[
                "customer:read",
                "customer:create",
                "customer:write",
                "lead:read",
                "lead:create",
                "lead:write",
                "ticket:read",
                "ticket:create",
                "ticket:write",
                "agent_suggestion:create",
            ],
            required_permission="customer:create",
        )

        # 3. 预先建一张售后工单用于验证四上下文发起工单高风险回复 Ticket.replies 只建待审 Approval
        h_tkt = _activate_context(json_client, contexts[0])
        base_cust = json_client.post(
            "/api/v1/crm/accounts",
            json={"name": "Ticket Base Account"},
            headers=h_tkt,
        )
        assert base_cust.status_code == 201
        h_tkt2 = _activate_context(json_client, contexts[0])
        ticket_resp = json_client.post(
            "/api/v1/crm/tickets",
            json={
                "customerId": base_cust.json()["id"],
                "subject": "三路径工单回复审批测试",
                "category": "after_sales",
                "priority": "high",
            },
            headers=h_tkt2,
        )
        assert ticket_resp.status_code == 201
        ticket_id = str(ticket_resp.json()["id"])

        ticket_approval_ids: list[str] = []
        for idx, ctx in enumerate(contexts, start=1):
            # 3a. 创建客户 Customer.create
            h_cust = _activate_context(json_client, ctx)
            cust_resp = json_client.post(
                "/api/v1/crm/accounts",
                json={
                    "name": f"客户-{ctx.kind}-{idx}",
                    "kind": "enterprise",
                    "country": "US",
                    "currency": "USD",
                },
                headers=h_cust,
            )
            assert cust_resp.status_code == 201, f"{ctx.label}: {cust_resp.text}"
            cust_id = UUID(str(cust_resp.json()["id"]))
            _assert_audit_chain_and_entry(
                engine,
                request_id=cust_resp.headers["X-Request-ID"],
                action="Customer.create",
                entity_type="Customer",
                ctx=ctx,
            )
            with Session(engine) as session:
                assert session.get(CrmCustomer, cust_id) is not None

            # 3b. 创建线索 -> 置阶段 qualified -> 线索转化 Lead.convert
            h_lead = _activate_context(json_client, ctx)
            lead_resp = json_client.post(
                "/api/v1/crm/leads",
                json={
                    "name": f"线索-{ctx.kind}-{idx}",
                    "company": f"公司-{ctx.kind}",
                    "email": f"{ctx.kind}{idx}@example.test",
                    "source": "exhibition",
                },
                headers=h_lead,
            )
            assert lead_resp.status_code == 201, f"{ctx.label}: {lead_resp.text}"
            lead_id = str(lead_resp.json()["id"])
            _assert_audit_chain_and_entry(
                engine,
                request_id=lead_resp.headers["X-Request-ID"],
                action="Lead.create",
                entity_type="Lead",
                ctx=ctx,
            )

            h_stage = _activate_context(json_client, ctx)
            stage_resp = json_client.patch(
                f"/api/v1/crm/leads/{lead_id}/stage",
                json={"stage": "qualified", "expectedVersion": 1},
                headers=h_stage,
            )
            assert stage_resp.status_code == 200, f"{ctx.label}: {stage_resp.text}"
            _assert_audit_chain_and_entry(
                engine,
                request_id=stage_resp.headers["X-Request-ID"],
                action="Lead.set_stage",
                entity_type="Lead",
                ctx=ctx,
            )

            h_conv = _activate_context(json_client, ctx)
            conv_resp = json_client.post(
                f"/api/v1/crm/leads/{lead_id}/convert",
                json={
                    "storeId": str(store_id),
                    "expectedAmount": {"amountMinor": 1500000, "currency": "USD"},
                    "internalSku": sku_code,
                    "qty": 3,
                    "expectedVersion": 2,
                },
                headers=h_conv,
            )
            assert conv_resp.status_code == 200, f"{ctx.label}: {conv_resp.text}"
            conv_data = conv_resp.json()
            assert conv_data["stage"] == "converted"
            opp_id = str(conv_data["opportunityId"])
            _assert_audit_chain_and_entry(
                engine,
                request_id=conv_resp.headers["X-Request-ID"],
                action="Lead.convert",
                entity_type="Lead",
                ctx=ctx,
            )
            with Session(engine) as session:
                lead_row = session.get(CrmLead, UUID(lead_id))
                opp_row = session.get(CrmOpportunity, UUID(opp_id))
                assert lead_row is not None and lead_row.stage == "converted"
                assert opp_row is not None and opp_row.stage == "open"

            # 3c. 商机赢单 Opportunity.win 建草稿 SalesOrder -> 24h Opportunity.revert_win 撤销
            h_win = _activate_context(json_client, ctx)
            win_resp = json_client.post(
                f"/api/v1/crm/opportunities/{opp_id}/win",
                json={"expectedVersion": 1},
                headers=h_win,
            )
            assert win_resp.status_code == 200, f"{ctx.label}: {win_resp.text}"
            win_data = win_resp.json()
            assert win_data["stage"] == "won"
            assert win_data["salesOrder"]["status"] == "draft"
            assert win_data["undo"]["action"] == "Opportunity.revert_win"
            order_id = str(win_data["salesOrderId"])
            win_undo_id = str(win_data["undoId"])
            _assert_audit_chain_and_entry(
                engine,
                request_id=win_resp.headers["X-Request-ID"],
                action="Opportunity.win",
                entity_type="Opportunity",
                ctx=ctx,
            )
            with Session(engine) as session:
                so_row = session.get(SalesOrder, UUID(order_id))
                assert so_row is not None and so_row.status == "draft"

            undo_win_data = _undo_via_human_if_agent(
                json_client,
                undo_id=win_undo_id,
                ctx=ctx,
                human_username=admin_name,
                engine=engine,
                entity_type="Opportunity",
            )
            assert undo_win_data["undone"] is True
            with Session(engine) as session:
                reverted_opp = session.get(CrmOpportunity, UUID(opp_id))
                cancelled_so = session.get(SalesOrder, UUID(order_id))
                assert reverted_opp is not None and reverted_opp.stage == "open"
                assert reverted_opp.sales_order_id is None
                assert cancelled_so is not None and cancelled_so.status == "cancelled"

            # 3d. 工单高风险回复 Ticket.replies 只建待审 Approval，未审批前工单 replies 为空
            h_reply = _activate_context(json_client, ctx)
            reply_resp = json_client.post(
                f"/api/v1/crm/tickets/{ticket_id}/replies",
                json={"content": f"对外回复-{ctx.kind}", "expectedVersion": 1},
                headers=h_reply,
            )
            assert reply_resp.status_code == 201, f"{ctx.label}: {reply_resp.text}"
            reply_data = reply_resp.json()
            assert reply_data["applied"] is False
            assert reply_data["state"] == "pending"
            app_id = str(reply_data["approvalId"])
            ticket_approval_ids.append(app_id)
            _assert_audit_chain_and_entry(
                engine,
                request_id=reply_resp.headers["X-Request-ID"],
                action="Ticket.replies",
                entity_type="Ticket",
                ctx=ctx,
            )
            with Session(engine) as session:
                t_row = session.get(CrmTicket, UUID(ticket_id))
                a_row = session.get(Approval, UUID(app_id))
                assert t_row is not None and t_row.replies_json == []
                assert a_row is not None and a_row.state == "pending"

        # 4. 由另一审批人批准第一条工单回复确认生效
        csrf_apr = _login_web_human(json_client, approver_name)
        dec_resp = json_client.post(
            f"/api/v1/approvals/{ticket_approval_ids[0]}/decide",
            json={"decision": "approve", "comment": "同意发送对外回复"},
            headers={"X-CSRF-Token": csrf_apr, "Idempotency-Key": _next_key("tkt-dec")},
        )
        assert dec_resp.status_code == 200, dec_resp.text
        with Session(engine) as session:
            t_after = session.get(CrmTicket, UUID(ticket_id))
            assert t_after is not None and len(t_after.replies_json) == 1
            assert verify_chain(session).ok

        # 5. 子智能体交集收窄去掉 lead:create 时返回 404
        _, narrowed_no_lead, _ = _issue_delegated_agent_principals(
            json_client,
            user_id=admin_id,
            roles=(Role.ADMIN.value,),
            parent_scopes=["lead:read", "lead:create"],
            subagent_scopes=["lead:read"],
            required_permission="lead:read",
        )
        json_client.cookies.clear()
        _app(json_client).dependency_overrides[get_principal] = lambda: narrowed_no_lead
        assert (
            json_client.post(
                "/api/v1/crm/leads",
                json={"name": "Narrow Denied Lead"},
                headers={"Idempotency-Key": _next_key("crm-narrow")},
            ).status_code
            == 404
        )

        # 6. ai_mode="off" 阻断 Agent 写入 409 AI_MODE_OFF
        with Session(engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=admin_id)
        try:
            for agent_ctx in (contexts[1], contexts[2]):
                h_off = _activate_context(json_client, agent_ctx)
                r_off = json_client.post(
                    "/api/v1/crm/accounts",
                    json={"name": "Blocked Customer"},
                    headers=h_off,
                )
                assert r_off.status_code == 409
                assert r_off.json()["code"] == "AI_MODE_OFF"
        finally:
            with Session(engine) as session, session.begin():
                set_ai_mode(session, "normal", updated_by=admin_id)

        with Session(engine) as session:
            assert verify_chain(session).ok
    finally:
        _app(json_client).dependency_overrides.clear()
        json_client.cookies.clear()


# ==============================================================================
# P5-02b: Office & Ads 三路径一致性
# ==============================================================================


def test_p5_02_office_ads_three_paths_consistency(json_client: TestClient) -> None:
    """P5-02(Office/Ads)：合同/资产领用/办公用品24h撤销、广告导入与L2分摊及店铺范围三路径一致。"""
    engine = _engine(json_client)
    now = datetime.now(UTC)
    store_a = uuid4()
    store_b = uuid4()
    emp_id = uuid4()
    supply_id = uuid4()
    asset_id = uuid4()

    with Session(engine) as session, session.begin():
        session.add_all(
            [
                Store(
                    id=store_a,
                    name="Ads三路径店A",
                    platform="amazon",
                    marketplace="US",
                    currency="USD",
                    version=1,
                ),
                Store(
                    id=store_b,
                    name="Ads三路径店B",
                    platform="amazon",
                    marketplace="DE",
                    currency="EUR",
                    version=1,
                ),
                HrEmployee(
                    id=emp_id,
                    employee_no=f"EMP-OFF-{uuid4().hex[:5]}",
                    user_id=None,
                    name="领用人张三",
                    department_code="ops",
                    position="运营",
                    email="office@example.invalid",
                    employment_status="active",
                    hire_date=date(2025, 1, 1),
                    base_salary_amount=Decimal("10000.0000"),
                    currency="CNY",
                    version=1,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                ),
                OfficeSupply(
                    id=supply_id,
                    code=f"SUP-3P-{uuid4().hex[:5]}",
                    name="三路径A4纸",
                    unit="box",
                    on_hand_qty=20,
                    safety_qty=2,
                    version=1,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                ),
                OfficeAsset(
                    id=asset_id,
                    asset_code=f"FA-3P-{uuid4().hex[:6]}",
                    name="三路径测试笔记本",
                    category="it_equipment",
                    purchase_amount=Decimal("8000.0000"),
                    salvage_amount=Decimal("800.0000"),
                    useful_life_months=36,
                    accumulated_depreciation_amount=Decimal("0.0000"),
                    currency="CNY",
                    status="idle",
                    holder_employee_id=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                    provenance_json={},
                ),
                AccountingPeriod(
                    id=uuid4(),
                    period="2026-11",
                    status="open",
                    closed_by=None,
                    closed_at=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    office_ads_perms = (
        "contract:read",
        "contract:create",
        "contract:write",
        "asset:read",
        "asset:create",
        "asset:write",
        "notification:read",
        "notification:write",
        "office_supply:read",
        "office_supply:create",
        "advertisement:read",
        "advertisement:write",
        "advertisement:import",
        "agent_suggestion:read",
        "agent_suggestion:create",
    )
    ops_id, ops_name = _create_user_with_roles(
        engine,
        prefix="p502oa-ops",
        roles=("advertising",),
        extra_permissions=office_ads_perms,
        store_ids=(store_a,),
    )
    approver_id, approver_name = _create_user_with_roles(
        engine,
        prefix="p502oa-apr",
        roles=(Role.FINANCE.value,),
        extra_permissions=("approval:read", "approval:approve", "advertisement:read"),
        store_ids=(store_a, store_b),
    )
    _seed_workflow_rule(engine, "adcampaign", approver_id)

    try:
        # 1. Web CSRF 403 校验（Office + Ads）
        _login_web_human(json_client, ops_name)
        assert (
            json_client.post(
                "/api/v1/office/contracts",
                json={
                    "contractNo": "CT-NOCSRF",
                    "title": "无CSRF合同",
                    "counterparty": "供应商",
                    "expiresAt": "2027-06-30",
                },
                headers={"Idempotency-Key": _next_key("off-nocsrf")},
            ).status_code
            == 403
        )
        assert (
            json_client.post(
                "/api/v1/ads/imports",
                files={"file": ("nocsrf.csv", b"campaign_code\nX\n", "text/csv")},
                headers={"Idempotency-Key": _next_key("ads-nocsrf")},
            ).status_code
            == 403
        )

        # 2. 构建四上下文
        contexts = _build_three_path_contexts(
            json_client,
            user_id=ops_id,
            username=ops_name,
            roles=("advertising",),
            parent_scopes=list(office_ads_perms),
            subagent_scopes=list(office_ads_perms),
            required_permission="advertisement:import",
        )

        # 预先创建一条公告供验证 critical publish 拦截
        h_ann = _activate_context(json_client, contexts[0])
        ann_resp = json_client.post(
            "/api/v1/office/announcements",
            json={"title": "三路径公告", "content": "测试发布拦截"},
            headers=h_ann,
        )
        assert ann_resp.status_code == 201
        ann_id = str(ann_resp.json()["id"])

        alloc_approval_ids: list[str] = []

        for idx, ctx in enumerate(contexts, start=1):
            camp_code = f"CAMP-3P-{ctx.kind}-{idx}-{uuid4().hex[:4]}"
            # 3a. Office 合同创建 + 24h 撤销
            h_ct = _activate_context(json_client, ctx)
            ct_resp = json_client.post(
                "/api/v1/office/contracts",
                json={
                    "contractNo": f"CT-3P-{idx}-{uuid4().hex[:4]}",
                    "title": f"三路径合同-{ctx.kind}",
                    "counterparty": "协作方",
                    "expiresAt": "2027-06-30",
                },
                headers=h_ct,
            )
            assert ct_resp.status_code == 201, f"{ctx.label}: {ct_resp.text}"
            ct_id = str(ct_resp.json()["id"])
            ct_undo_id = str(ct_resp.json()["undoId"])
            _assert_audit_chain_and_entry(
                engine,
                request_id=ct_resp.headers["X-Request-ID"],
                action="OfficeContract.create",
                entity_type="OfficeContract",
                ctx=ctx,
            )
            _undo_via_human_if_agent(
                json_client,
                undo_id=ct_undo_id,
                ctx=ctx,
                human_username=ops_name,
                engine=engine,
                entity_type="OfficeContract",
            )
            with Session(engine) as session:
                assert session.get(OfficeContract, UUID(ct_id)) is None

            # 3b. Office 资产领用 + 24h 撤销
            h_co = _activate_context(json_client, ctx)
            co_resp = json_client.post(
                f"/api/v1/office/assets/{asset_id}/checkout",
                json={"holderEmployeeId": str(emp_id), "note": f"领用-{ctx.kind}"},
                headers=h_co,
            )
            assert co_resp.status_code == 200, f"{ctx.label}: {co_resp.text}"
            assert co_resp.json()["status"] == "assigned"
            co_undo_id = str(co_resp.json()["undoId"])
            _assert_audit_chain_and_entry(
                engine,
                request_id=co_resp.headers["X-Request-ID"],
                action="Asset.checkout",
                entity_type="Asset",
                ctx=ctx,
            )
            _undo_via_human_if_agent(
                json_client,
                undo_id=co_undo_id,
                ctx=ctx,
                human_username=ops_name,
                engine=engine,
                entity_type="Asset",
            )
            with Session(engine) as session:
                a_after = session.get(OfficeAsset, asset_id)
                assert a_after is not None and a_after.status == "idle"

            # 3c. Office 办公用品领用 + 24h 撤销（库存归还 20）
            h_sup = _activate_context(json_client, ctx)
            sup_resp = json_client.post(
                "/api/v1/office/supply-requests",
                json={"supplyId": str(supply_id), "requestedQty": 3, "reason": f"领用-{ctx.kind}"},
                headers=h_sup,
            )
            assert sup_resp.status_code == 201, f"{ctx.label}: {sup_resp.text}"
            assert sup_resp.json()["remainingOnHandQty"] == 17
            sup_req_id = str(sup_resp.json()["id"])
            sup_undo_id = str(sup_resp.json()["undoId"])
            _assert_audit_chain_and_entry(
                engine,
                request_id=sup_resp.headers["X-Request-ID"],
                action="SupplyRequest.create",
                entity_type="SupplyRequest",
                ctx=ctx,
            )
            _undo_via_human_if_agent(
                json_client,
                undo_id=sup_undo_id,
                ctx=ctx,
                human_username=ops_name,
                engine=engine,
                entity_type="SupplyRequest",
            )
            with Session(engine) as session:
                sup_after = session.get(OfficeSupply, supply_id)
                assert sup_after is not None and sup_after.on_hand_qty == 20
                assert session.get(OfficeSupplyRequest, UUID(sup_req_id)) is None

            # 3d. Ads 广告投放导入（每路径使用不同日期与金额确保唯一文件哈希）
            spend_str = f"2{idx}.00"
            sales_str = f"8{idx}.00"
            csv_bytes = (
                "store_id,campaign_code,campaign_name,platform,spend_date,currency,"
                "spend_amount,sales_revenue_amount,impressions,clicks\n"
                f"{store_a},{camp_code},北美三路径活动,amazon,2026-11-1{idx},USD,"
                f"{spend_str},{sales_str},1000,40\n"
            ).encode()
            h_imp = _activate_context(json_client, ctx)
            imp_resp = json_client.post(
                "/api/v1/ads/imports",
                files={"file": (f"ads_{ctx.kind}_{idx}.csv", csv_bytes, "text/csv")},
                data={"meta": json.dumps({"storeId": str(store_a), "platform": "amazon"})},
                headers=h_imp,
            )
            assert imp_resp.status_code == 201, f"{ctx.label}: {imp_resp.text}"
            imp_data = imp_resp.json()
            assert imp_data["deduplicated"] is False
            batch_id = UUID(str(imp_data["id"]))
            _assert_audit_chain_and_entry(
                engine,
                request_id=imp_resp.headers["X-Request-ID"],
                action="IngestBatch.create",
                entity_type="IngestBatch",
                ctx=ctx,
            )
            with Session(engine) as session:
                assert session.get(ImportBatch, batch_id) is not None
                assert (
                    session.scalar(
                        select(func.count(AdSpendDaily.id)).where(
                            AdSpendDaily.import_batch_id == batch_id
                        )
                    )
                    == 1
                )

            # 查活动 ID 并检验 store_b 越权隔离
            h_list = _activate_context(json_client, ctx)
            camps_res = json_client.get(
                "/api/v1/ads/campaigns",
                params={"q": camp_code},
                headers=_read_headers(h_list),
            )
            assert camps_res.status_code == 200
            assert camps_res.json()["total"] == 1
            camp_id = str(camps_res.json()["items"][0]["id"])
            assert (
                json_client.get(
                    "/api/v1/ads/campaigns",
                    params={"storeId": str(store_b)},
                    headers=_read_headers(h_list),
                ).status_code
                == 403
            )

            # 3e. AdCampaign.set_allocation（L2 待审：未批准前不写入 AdAllocation）
            h_alloc = _activate_context(json_client, ctx)
            alloc_resp = json_client.put(
                f"/api/v1/ads/campaigns/{camp_id}/allocation",
                json={
                    "period": "2026-11",
                    "items": [
                        {"internalSku": f"SKU-3P-{idx}-A", "ratio": "0.4"},
                        {"internalSku": f"SKU-3P-{idx}-B", "ratio": "0.6"},
                    ],
                },
                headers=h_alloc,
            )
            assert alloc_resp.status_code == 200, f"{ctx.label}: {alloc_resp.text}"
            alloc_data = alloc_resp.json()
            assert alloc_data["applied"] is False
            assert alloc_data["state"] == "pending"
            alloc_approval_ids.append(str(alloc_data["approvalId"]))
            _assert_audit_chain_and_entry(
                engine,
                request_id=alloc_resp.headers["X-Request-ID"],
                action="AdCampaign.set_allocation",
                entity_type="AdCampaign",
                ctx=ctx,
            )

        with Session(engine) as session:
            assert session.scalar(select(func.count(AdAllocation.id))) == 0

        # 4. 审批第一条分摊单 -> AdAllocation 落库且纯 Decimal 计算正确
        csrf_apr = _login_web_human(json_client, approver_name)
        dec_alloc = json_client.post(
            f"/api/v1/approvals/{alloc_approval_ids[0]}/decide",
            json={"decision": "approve", "comment": "核准广告分摊"},
            headers={"X-CSRF-Token": csrf_apr, "Idempotency-Key": _next_key("ads-dec")},
        )
        assert dec_alloc.status_code == 200, dec_alloc.text
        with Session(engine) as session:
            assert session.scalar(select(func.count(AdAllocation.id))) == 2
            assert verify_chain(session).ok

        # 5. Agent 调用 critical 公告发布拦截 403
        h_crit = _activate_context(json_client, contexts[1])
        crit_pub = json_client.post(
            f"/api/v1/office/announcements/{ann_id}/publish",
            json={},
            headers=h_crit,
        )
        assert crit_pub.status_code == 403
        assert crit_pub.json()["code"] == "AI_AUTONOMY_CAPPED"
        with Session(engine) as session:
            ann_row = session.get(OfficeAnnouncement, UUID(ann_id))
            assert ann_row is not None and ann_row.status == "draft"

        # 6. 子智能体交集收窄（缺 advertisement:import）返回 404
        _, narrowed_no_ad_imp, _ = _issue_delegated_agent_principals(
            json_client,
            user_id=ops_id,
            roles=("advertising",),
            parent_scopes=["advertisement:read", "advertisement:import"],
            subagent_scopes=["advertisement:read"],
            required_permission="advertisement:read",
        )
        json_client.cookies.clear()
        _app(json_client).dependency_overrides[get_principal] = lambda: narrowed_no_ad_imp
        assert (
            json_client.post(
                "/api/v1/ads/imports",
                files={"file": ("narrow.csv", b"campaign_code\nX\n", "text/csv")},
                headers={"Idempotency-Key": _next_key("ads-narrow")},
            ).status_code
            == 404
        )

        # 7. ai_mode="off" 阻断 Guard 委托校验 409 AI_MODE_OFF
        with Session(engine) as session, session.begin():
            set_ai_mode(session, "off", updated_by=ops_id)
        try:
            with Session(engine) as session:
                for agent_ctx in (contexts[1], contexts[2]):
                    ag_principal = agent_ctx.principal
                    assert ag_principal is not None
                    with pytest.raises(APIError) as exc_info:
                        CrossErpGuardMiddleware.check_before_call(
                            session,
                            permission_service=_permission_service(json_client),
                            principal=ag_principal,
                            delegation_id=UUID(str(ag_principal.delegation_id)),
                            raw_session_token=None,
                            required_permission="advertisement:import",
                        )
                    assert exc_info.value.status_code == 409
                    assert exc_info.value.code.value == "AI_MODE_OFF"
        finally:
            with Session(engine) as session, session.begin():
                set_ai_mode(session, "normal", updated_by=ops_id)

        with Session(engine) as session:
            assert verify_chain(session).ok
    finally:
        _app(json_client).dependency_overrides.clear()
        json_client.cookies.clear()


# ==============================================================================
# P5-03: IM 审批通道三路径一致性
# ==============================================================================


def _seed_pending_skucost_approval(
    engine: Any,
    *,
    submitter_id: UUID,
    amount_minor: int,
    currency: str = "CNY",
) -> tuple[str, str]:
    """在数据库生成一张 pending 状态的 SkuCost 审批单并返回 (approval_id, target_id)。"""
    now = datetime.now(UTC)
    store_id = uuid4()
    internal_sku = f"SKU-IM3P-{uuid4().hex[:6]}"
    target_id = str(uuid4())
    with Session(engine) as session, session.begin():
        existing_rule = session.scalar(
            select(WorkflowRule).where(WorkflowRule.approval_type == "skucost")
        )
        if existing_rule is None:
            session.add(
                WorkflowRule(
                    id=uuid4(),
                    approval_type="skucost",
                    version=1,
                    steps_json=[{"kind": "role", "role": Role.FINANCE.value}],
                    enabled=True,
                    updated_at=now,
                )
            )
            session.flush()
        session.add(
            Store(
                id=store_id,
                name="IM三路径店",
                platform="amazon",
                marketplace="US",
                currency=currency,
                version=1,
            )
        )
        session.flush()
        session.add(
            Sku(
                id=uuid4(),
                store_id=store_id,
                platform_sku=f"P-{internal_sku}",
                internal_sku=internal_sku,
                title="IM三路径商品",
                active=True,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            UserStoreGrant(
                user_id=submitter_id,
                store_id=store_id,
                granted_by=submitter_id,
                granted_at=now,
            )
        )
        session.flush()

        payload = {
            "storeId": str(store_id),
            "internalSku": internal_sku,
            "period": "2026-11",
            "unitCost": {"amountMinor": amount_minor, "currency": currency},
            "amount": {"amountMinor": amount_minor, "currency": currency},
            "source": "manual",
        }
        submitter_principal = Principal(
            user_id=submitter_id,
            roles=frozenset({Role.OPERATOR.value}),
        )
        effect = build_effect(
            action="SkuCost.create",
            entity="SkuCost",
            entity_id=target_id,
            permission="sku_cost:write",
            payload=payload,
            bound_version=0,
            risk_tier="high",
            principal=submitter_principal,
            request_id=f"seed-im3p-{uuid4().hex[:8]}",
        )
        submission = ApprovalGatewayImpl(session).submit(
            principal=submitter_principal,
            entity="SkuCost",
            action="SkuCost.create",
            payload=payload,
            risk_tier="high",
            approval_type="skucost",
            target_id=target_id,
            effect=effect,
            request_id=f"seed-im3p-{uuid4().hex[:8]}",
        )
        return str(submission.approval_id), target_id


def test_p5_03_im_approvals_three_paths_consistency(json_client: TestClient) -> None:
    """P5-03：IM 设置 critical 拦截、Web Cookie 与 Bearer Token 预览+HMAC 回调统一审批生效一致。"""
    engine = _engine(json_client)
    feishu_secret = "p5-3p-feishu-secret-key-9001"
    wecom_secret = "p5-3p-wecom-secret-key-9002"

    admin_id, admin_name = _create_user_with_roles(
        engine, prefix="p503-adm", roles=(Role.ADMIN.value,)
    )
    submitter_id, _ = _create_user_with_roles(
        engine,
        prefix="p503-sub",
        roles=(Role.OPERATOR.value,),
        extra_permissions=("sku_cost:write",),
    )
    approver_id, approver_name = _create_user_with_roles(
        engine,
        prefix="p503-apr",
        roles=(Role.FINANCE.value,),
        extra_permissions=("integration:read", "approval:read", "approval:approve"),
    )

    try:
        # 1. Web CSRF 403 校验（PUT /im/approval-settings 缺 X-CSRF-Token）
        _login_web_human(json_client, admin_name)
        no_csrf = json_client.put(
            "/api/v1/im/approval-settings",
            json={
                "enabled": True,
                "allowedTypes": ["skucost"],
                "channels": ["feishu", "wecom"],
                "cardTtlMinutes": 1440,
                "currency": "CNY",
                "webOnlyThresholdAmount": "50000",
                "expectedVersion": 0,
            },
            headers={"Idempotency-Key": _next_key("im-nocsrf")},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["code"] == "CSRF_INVALID"

        # 2. 构建管理员四上下文：Agent/Subagent 调 PUT /im/approval-settings critical 拦截 403，
        #    Web Cookie 与 Bearer Token 更新配置成功并校验审计链与 6 字段
        admin_contexts = _build_three_path_contexts(
            json_client,
            user_id=admin_id,
            username=admin_name,
            roles=(Role.ADMIN.value,),
            parent_scopes=["approval:write", "approval:read"],
            subagent_scopes=["approval:write", "approval:read"],
            required_permission="approval:write",
        )

        # 先测 Agent & Subagent 均被拦截 403 AI_AUTONOMY_CAPPED
        for agent_ctx in (admin_contexts[1], admin_contexts[2]):
            h_ag = _activate_context(json_client, agent_ctx)
            denied_put = json_client.put(
                "/api/v1/im/approval-settings",
                json={
                    "enabled": True,
                    "allowedTypes": ["skucost"],
                    "channels": ["feishu", "wecom"],
                    "cardTtlMinutes": 1440,
                    "currency": "CNY",
                    "webOnlyThresholdAmount": "50000",
                    "expectedVersion": 0,
                },
                headers=h_ag,
            )
            assert denied_put.status_code == 403, f"{agent_ctx.label}: {denied_put.text}"
            assert denied_put.json()["code"] == "AI_AUTONOMY_CAPPED"

        # Web 真人设置版本 0 -> 1（配置飞书与企微密钥）
        web_admin_ctx = admin_contexts[0]
        h_web_put = _activate_context(json_client, web_admin_ctx)
        web_put = json_client.put(
            "/api/v1/im/approval-settings",
            json={
                "enabled": True,
                "allowedTypes": ["skucost"],
                "channels": ["feishu", "wecom"],
                "cardTtlMinutes": 1440,
                "currency": "CNY",
                "webOnlyThresholdAmount": "50000",
                "callbackSecrets": {"feishu": feishu_secret, "wecom": wecom_secret},
                "expectedVersion": 0,
            },
            headers=h_web_put,
        )
        assert web_put.status_code == 200, web_put.text
        assert web_put.json()["version"] == 1
        _assert_audit_chain_and_entry(
            engine,
            request_id=web_put.headers["X-Request-ID"],
            action="ImApprovalSetting.update",
            entity_type="ImApprovalSetting",
            ctx=web_admin_ctx,
        )

        # Bearer Token 更新设置版本 1 -> 2（保持密钥）
        token_admin_ctx = admin_contexts[3]
        h_tok_put = _activate_context(json_client, token_admin_ctx)
        tok_put = json_client.put(
            "/api/v1/im/approval-settings",
            json={
                "enabled": True,
                "allowedTypes": ["skucost"],
                "channels": ["feishu", "wecom"],
                "cardTtlMinutes": 1440,
                "currency": "CNY",
                "webOnlyThresholdAmount": "50000",
                "expectedVersion": 1,
            },
            headers=h_tok_put,
        )
        assert tok_put.status_code == 200, tok_put.text
        assert tok_put.json()["version"] == 2
        _assert_audit_chain_and_entry(
            engine,
            request_id=tok_put.headers["X-Request-ID"],
            action="ImApprovalSetting.update",
            entity_type="ImApprovalSetting",
            ctx=token_admin_ctx,
        )

        # 3. 为审批人绑定飞书与企业微信外部账号（经 /start + /oauth-callback）
        for channel, ext_id in (
            ("feishu", "ext-p503-feishu"),
            ("wecom", "ext-p503-wecom"),
        ):
            csrf_b = _login_web_human(json_client, approver_name)
            st = json_client.post(
                f"/api/v1/im/bindings/{channel}/start",
                json={},
                headers={"X-CSRF-Token": csrf_b, "Idempotency-Key": _next_key(f"bind-{channel}")},
            )
            assert st.status_code == 200, st.text
            cb = json_client.get(
                f"/api/v1/im/bindings/{channel}/oauth-callback",
                params={"state": st.json()["state"], "externalUserId": ext_id},
                follow_redirects=False,
            )
            assert cb.status_code == 302, cb.text
            json_client.cookies.clear()

        # 4. 生成两张待审批 SkuCost 审批单：分别走 Web Cookie 预览与 API Bearer Token 预览
        app_web_id, target_web_id = _seed_pending_skucost_approval(
            engine, submitter_id=submitter_id, amount_minor=12000 * 10000
        )
        app_tok_id, target_tok_id = _seed_pending_skucost_approval(
            engine, submitter_id=submitter_id, amount_minor=18000 * 10000
        )

        approver_contexts = _build_three_path_contexts(
            json_client,
            user_id=approver_id,
            username=approver_name,
            roles=(Role.FINANCE.value,),
            parent_scopes=["approval:read", "approval:approve", "integration:read"],
            subagent_scopes=["approval:read", "approval:approve", "integration:read"],
            required_permission="approval:approve",
        )
        web_apr_ctx = approver_contexts[0]
        tok_apr_ctx = approver_contexts[3]

        now_ts = int(time.time())
        cases = (
            (
                "Web Cookie",
                web_apr_ctx,
                app_web_id,
                target_web_id,
                "feishu",
                feishu_secret,
                "ext-p503-feishu",
                Decimal("12000.0000"),
            ),
            (
                "API Bearer Token",
                tok_apr_ctx,
                app_tok_id,
                target_tok_id,
                "wecom",
                wecom_secret,
                "ext-p503-wecom",
                Decimal("18000.0000"),
            ),
        )

        for (
            path_label,
            apr_ctx,
            approval_id,
            target_id,
            channel,
            secret,
            ext_user,
            expected_cost,
        ) in cases:
            # 4a. 经 GET /im/approval-cards/{approvalId}/preview 读取 contentHash
            h_prev = _activate_context(json_client, apr_ctx)
            prev_resp = json_client.get(
                f"/api/v1/im/approval-cards/{approval_id}/preview",
                params={"channel": channel},
                headers=_read_headers(h_prev),
            )
            assert prev_resp.status_code == 200, f"{path_label}: {prev_resp.text}"
            prev_data = prev_resp.json()
            assert prev_data["webOnly"] is False
            assert prev_data["actionsEnabled"] is True
            content_hash = str(prev_data["contentHash"])
            assert len(content_hash) == 64

            # 4b. 触发 POST /im/callbacks/{channel}（HMAC 签名）调用统一审批 approvals.decide 生效
            json_client.cookies.clear()
            _app(json_client).dependency_overrides.clear()
            nonce = _next_key(f"cb-{channel}")
            sig = compute_callback_signature(
                secret,
                channel=channel,
                timestamp=now_ts,
                nonce=nonce,
                approval_id=approval_id,
                external_user_id=ext_user,
                decision="approve",
                content_hash=content_hash,
            )
            cb_resp = json_client.post(
                f"/api/v1/im/callbacks/{channel}",
                json={
                    "channel": channel,
                    "raw": {
                        "nonce": nonce,
                        "timestamp": now_ts,
                        "signature": sig,
                        "externalUserId": ext_user,
                        "approvalId": approval_id,
                        "decision": "approve",
                        "contentHash": content_hash,
                        "comment": f"{path_label}预览后IM签名通过",
                    },
                },
            )
            assert cb_resp.status_code == 200, f"{path_label}: {cb_resp.text}"
            cb_data = cb_resp.json()
            assert cb_data["replayed"] is False
            assert cb_data["status"] == "approved"
            assert cb_data["applied"] is True
            assert cb_data["channel"] == channel
            cb_req_id = cb_resp.headers["X-Request-ID"]

            # 4c. 校验审批终态、SkuCost 真实生效、以及 AuditLog 6 字段与哈希链
            with Session(engine) as session:
                app_row = session.get(Approval, UUID(approval_id))
                assert app_row is not None and app_row.state == "approved"
                sku_cost = session.get(SkuCost, UUID(target_id))
                assert sku_cost is not None and sku_cost.unit_cost == expected_cost

            im_ctx = _PathContext(
                label=f"IM回调({channel})",
                kind="web",
                user_id=approver_id,
                username=approver_name,
                expected_actor_type="human",
                expected_on_behalf_of=None,
                expected_delegation_id=None,
                expected_is_subagent=False,
                expected_channel=channel,
            )
            _assert_audit_chain_and_entry(
                engine,
                request_id=cb_req_id,
                action="approval.approve",
                entity_type="SkuCost",
                ctx=im_ctx,
            )
            _assert_audit_chain_and_entry(
                engine,
                request_id=cb_req_id,
                action="ImApprovalCard.invoke",
                entity_type="ImApprovalCard",
                ctx=im_ctx,
            )

        with Session(engine) as session:
            assert verify_chain(session).ok
    finally:
        _app(json_client).dependency_overrides.clear()
        json_client.cookies.clear()
