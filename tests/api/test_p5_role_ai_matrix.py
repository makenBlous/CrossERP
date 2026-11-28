"""P5 全 77 接口 × 21 角色 × Human / Agent(normal) / Agent(off) 回归矩阵测试。"""

# 中文注释、文档字符串与提示文本沿用项目中文标点口径。
# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from crosserp.agent.guard import set_ai_mode
from crosserp.api.routers import _platform_common
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    AdCampaign,
    AgentUndo,
    Approval,
    AppUser,
    CrmContact,
    CrmCustomer,
    CrmCustomerReview,
    CrmLead,
    CrmOpportunity,
    CrmTicket,
    HrDepartment,
    HrEmployee,
    HrPayrollRule,
    HrPayrollRun,
    HrPayslip,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    ImBinding,
    OfficeAnnouncement,
    OfficeAsset,
    OfficeContract,
    OfficeSupply,
    SalesOrder,
    Sku,
    Store,
    UserRole,
    UserStoreGrant,
    Voucher,
    WorkflowRule,
)
from crosserp.iam.catalog import load_role_templates
from crosserp.iam.service import IAMService
from crosserp.im.channel_protocol import compute_callback_signature
from crosserp.platform.approval_effect import build_effect
from crosserp.platform.dispatcher import ActionDispatcher
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

P5_PREFIXES = (
    "/api/v1/hr/",
    "/api/v1/crm/",
    "/api/v1/office/",
    "/api/v1/ads/",
    "/api/v1/im/",
)

# 2 个非登录态/特殊协议端点不走 get_principal 登录与常规角色矩阵，
# 由同文件 test_p5_im_oauth_and_webhook_full_coverage 覆盖全门控与 21 角色矩阵：
# 1) GET /api/v1/im/bindings/{channel}/oauth-callback (permission="public", 302 redirect)
# 2) POST /api/v1/im/callbacks/{channel} (permission="signature", HMAC 签名 webhook)
NON_APPLICABLE_OPERATIONS: dict[tuple[str, str], str] = {
    ("GET", "/api/v1/im/bindings/{channel}/oauth-callback"): (
        "public OAuth 回调端点返回 302 重定向，"
        "由 test_p5_im_oauth_and_webhook_full_coverage 专项覆盖"
    ),
    ("POST", "/api/v1/im/callbacks/{channel}"): (
        "HMAC 签名 webhook 端点不走登录会话与 CSRF，"
        "由 test_p5_im_oauth_and_webhook_full_coverage 专项覆盖"
    ),
}

_OWNED_STORE_ROLES = frozenset(
    {"store_operator", "advertising", "customer_service", "external_viewer"}
)
_NO_STORE_GRANT_ROLES = frozenset({"operations_manager"})
_HR_UNIMPLEMENTED_SCOPE_ROLES = frozenset({"hr_admin"})

_ORIGINAL_GET_PRINCIPAL = _platform_common.get_principal
_ORIGINAL_DISPATCHER_INIT = ActionDispatcher.__init__
_TEST_PASSWORD = "Matrix-p5-password-123"


@dataclass(frozen=True)
class PreparedRequest:
    """单次 HTTP 请求参数包。"""

    path: str
    json: dict[str, Any] | None = field(default=None)
    headers: dict[str, str] | None = field(default=None)
    files: dict[str, Any] | None = field(default=None)
    data: dict[str, Any] | None = field(default=None)


@dataclass(frozen=True)
class OperationDriver:
    """单个 P5 OpenAPI 操作的泛化测试驱动配置。"""

    method: str
    path: str
    entity: str
    action: str
    permission: str
    risk_tier: str
    success_status: int
    prepare: Callable[[Session, SeedContext, bool], PreparedRequest]
    scope_mode: str = "perm_only"
    early_critical_agent_guard: bool = False
    early_critical_agent_guard_before_perm: bool = False


@dataclass
class SeedContext:
    """P5 矩阵测试种子数据与动态上下文。"""

    store_a_id: UUID
    store_b_id: UUID
    admin_user_id: UUID
    approver_user_id: UUID
    other_user_id: UUID
    current_user_id: UUID
    current_role_slug: str
    dept_default_id: UUID
    emp_active_id: UUID
    emp_active_no: str
    emp_onboarding_id: UUID
    payroll_rule_verified_id: UUID
    payroll_run_calculated_id: UUID
    payroll_run_reviewed_id: UUID
    payroll_run_approved_id: UUID
    crm_customer_id: UUID
    crm_contact_id: UUID
    crm_lead_id: UUID
    crm_opp_store_a_id: UUID
    crm_ticket_id: UUID
    office_contract_id: UUID
    office_asset_idle_id: UUID
    office_asset_assigned_id: UUID
    office_announcement_draft_id: UUID
    office_supply_id: UUID
    ad_campaign_store_a_id: UUID
    im_approval_id: UUID
    user_emp_map: dict[UUID, UUID] = field(default_factory=dict)
    counter: int = 0

    def next_seq(self) -> int:
        self.counter += 1
        return self.counter


def _set_principal(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, principal: Principal | None
) -> None:
    if principal is None:
        app.dependency_overrides.pop(get_principal, None)
        monkeypatch.setattr(_platform_common, "get_principal", _ORIGINAL_GET_PRINCIPAL)
        return
    app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(_platform_common, "get_principal", lambda _request: principal)


def _create_role_user(
    session: Session,
    *,
    username: str,
    role_slugs: tuple[str, ...],
    granted_stores: tuple[UUID, ...] = (),
    granted_by: UUID | None = None,
) -> AppUser:
    now = datetime.now(UTC)
    user = create_user(session, username=username, password=_TEST_PASSWORD, roles=())
    for role_slug in role_slugs:
        session.add(UserRole(user_id=user.id, role=role_slug, granted_at=now))
    grantor = user.id if granted_by is None else granted_by
    for store_id in granted_stores:
        session.add(
            UserStoreGrant(
                user_id=user.id,
                store_id=store_id,
                granted_by=grantor,
                granted_at=now,
            )
        )
    session.flush()
    return user


def _allow_permissions(session: Session, user_id: UUID, *permissions: str) -> None:
    now = datetime.now(UTC)
    for perm in permissions:
        session.add(
            IamPermissionOverride(
                user_id=user_id,
                permission=perm,
                effect="allow",
                reason="p5 matrix super user grant",
                data_scopes=[],
                created_at=now,
            )
        )
    session.flush()


def _make_principal(
    user: AppUser,
    role_slug: str,
    *,
    agent: bool = False,
    agent_id: str = "p5-matrix-agent",
    represented_permissions: frozenset[str] | None = None,
) -> Principal:
    return Principal(
        user_id=user.id,
        roles=frozenset({role_slug}),
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id=agent_id if agent else None,
        on_behalf_of=user.id if agent else None,
        channel="mcp" if agent else "web",
        run_id=f"p5-matrix-run-{user.id.hex[:8]}" if agent else None,
        represented_permissions=represented_permissions,
    )


def _idem_header(ctx: SeedContext, prefix: str) -> dict[str, str]:
    return {"Idempotency-Key": f"{prefix}-{ctx.next_seq()}"}


def _mint_department(session: Session, ctx: SeedContext, *, code: str, name: str) -> HrDepartment:
    now = datetime.now(UTC)
    row = HrDepartment(
        id=uuid4(),
        code=code,
        name=name,
        parent_id=None,
        head_user_id=ctx.admin_user_id,
        status="active",
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _mint_employee(
    session: Session,
    ctx: SeedContext,
    *,
    dept_id: UUID,
    dept_code: str = "dept_default",
    user_id: UUID | None = None,
    status: str = "active",
    leave_balance_days: int = 50,
) -> HrEmployee:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = HrEmployee(
        id=uuid4(),
        employee_no=f"EMP-M-{seq:05d}",
        user_id=user_id,
        name=f"矩阵员工{seq}",
        department_id=dept_id,
        department_code=dept_code,
        position="运营专员",
        email=f"emp-{seq}@matrix.invalid",
        manager_user_id=ctx.admin_user_id,
        employment_status=status,
        hire_date=date(2025, 1, 1),
        offboard_date=None,
        base_salary_amount=Decimal("12000.0000"),
        currency="CNY",
        id_number="310101199501011234",
        bank_account="6222021001122334455",
        leave_balance_days=leave_balance_days,
        contract_meta_json={},
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _ensure_current_user_employee(session: Session, ctx: SeedContext) -> UUID:
    if ctx.current_user_id in ctx.user_emp_map:
        return ctx.user_emp_map[ctx.current_user_id]
    emp = _mint_employee(
        session,
        ctx,
        dept_id=ctx.dept_default_id,
        dept_code="dept_default",
        user_id=ctx.current_user_id,
        status="active",
        leave_balance_days=100,
    )
    ctx.user_emp_map[ctx.current_user_id] = emp.id
    return emp.id


def _mint_payroll_rule(
    session: Session, ctx: SeedContext, *, city: str = "SH", verified: bool = False
) -> HrPayrollRule:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = HrPayrollRule(
        id=uuid4(),
        city=city,
        rule_version=100 + seq,
        effective_from=date(2026, 1, 1),
        pension_rate=Decimal("0.0800"),
        medical_rate=Decimal("0.0200"),
        unemployment_rate=Decimal("0.0050"),
        housing_fund_rate=Decimal("0.0700"),
        base_min_amount=Decimal("7000.0000"),
        base_max_amount=Decimal("36000.0000"),
        tax_threshold_amount=Decimal("5000.0000"),
        verified=verified,
        verified_by=ctx.admin_user_id if verified else None,
        verified_at=now if verified else None,
        status="active" if verified else "draft",
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _mint_payroll_run(
    session: Session,
    ctx: SeedContext,
    *,
    status: str,
    with_approved_approval: bool = False,
) -> HrPayrollRun:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    run_id = uuid4()
    approval_id: UUID | None
    approval_id = None
    if with_approved_approval:
        approval_id = uuid4()
        session.add(
            Approval(
                id=approval_id,
                target_type="PayrollRun",
                target_id=str(run_id),
                state="approved",
                risk_tier="critical",
                requested_by=str(ctx.other_user_id),
                approver=str(ctx.approver_user_id),
                approver_ids=[str(ctx.approver_user_id)],
                payload_hash=f"{seq:064x}",
                resolution={"mode": "workflow", "decision": "approve"},
                requested_at=now,
                decided_at=now,
            )
        )
        session.flush()

    row = HrPayrollRun(
        id=run_id,
        period="2026-11",
        rule_id=ctx.payroll_rule_verified_id,
        rule_version=1,
        input_hash=f"{seq:064x}",
        status=status,
        employee_count=1,
        currency="CNY",
        gross_amount=Decimal("12000.0000"),
        net_amount=Decimal("10000.0000"),
        tax_amount=Decimal("200.0000"),
        review_reason="种子复核" if status in {"reviewed", "approved"} else None,
        reviewed_by=ctx.other_user_id if status in {"reviewed", "approved"} else None,
        reviewed_at=now if status in {"reviewed", "approved"} else None,
        submitted_by=ctx.other_user_id if status == "approved" else None,
        submitted_at=now if status == "approved" else None,
        approval_id=approval_id,
        voucher_id=None,
        published_by=None,
        published_at=None,
        adjustments_json=[],
        version=1,
        created_by=ctx.other_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    slip = HrPayslip(
        id=uuid4(),
        payroll_run_id=row.id,
        employee_id=ctx.emp_active_id,
        employee_user_id=ctx.other_user_id,
        department_code="dept_default",
        period="2026-11",
        currency="CNY",
        gross_amount=Decimal("12000.0000"),
        social_personal_amount=Decimal("1260.0000"),
        housing_fund_personal_amount=Decimal("840.0000"),
        taxable_cumulative_amount=Decimal("4900.0000"),
        tax_amount=Decimal("147.0000"),
        net_amount=Decimal("9753.0000"),
        rule_version=1,
        status=status,
        adjustment_reason=None,
        published_at=None,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(slip)
    session.flush()
    return row


def _mint_customer(session: Session, ctx: SeedContext, *, name: str) -> CrmCustomer:
    now = datetime.now(UTC)
    row = CrmCustomer(
        id=uuid4(),
        name=name,
        kind="enterprise",
        country="US",
        currency="USD",
        owner_user_id=ctx.admin_user_id,
        website="https://crm.example.invalid",
        email="crm@example.invalid",
        phone="+1-555-0101",
        note="矩阵测试客户",
        tags_json=["VIP"],
        status="active",
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _mint_lead(session: Session, ctx: SeedContext, *, stage: str = "new") -> CrmLead:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = CrmLead(
        id=uuid4(),
        name=f"矩阵线索{seq}",
        company=f"Matrix Co {seq}",
        email=f"lead-{seq}@example.invalid",
        phone="+1-555-0199",
        source="website",
        owner_user_id=ctx.admin_user_id,
        stage=stage,
        customer_id=None,
        contact_id=None,
        opportunity_id=None,
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _mint_opportunity(
    session: Session, ctx: SeedContext, *, store_id: UUID, stage: str = "open"
) -> CrmOpportunity:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = CrmOpportunity(
        id=uuid4(),
        customer_id=ctx.crm_customer_id,
        lead_id=None,
        store_id=store_id,
        name=f"矩阵商机{seq}",
        expected_amount=Decimal("1000.0000"),
        currency="USD",
        internal_sku="P5M-SKU-A",
        qty=2,
        stage=stage,
        lose_reason=None,
        sales_order_id=None,
        owner_user_id=ctx.admin_user_id,
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _mint_ticket(session: Session, ctx: SeedContext, *, status: str = "open") -> CrmTicket:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = CrmTicket(
        id=uuid4(),
        customer_id=ctx.crm_customer_id,
        sales_order_id=None,
        subject=f"矩阵工单{seq}",
        category="after_sales",
        priority="medium",
        status=status,
        replies_json=[],
        assignee_user_id=ctx.admin_user_id,
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _mint_office_asset(session: Session, ctx: SeedContext, *, status: str = "idle") -> OfficeAsset:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = OfficeAsset(
        id=uuid4(),
        asset_code=f"FA-M-{seq:05d}",
        name=f"矩阵资产{seq}",
        category="it_equipment",
        currency="CNY",
        purchase_amount=Decimal("10000.0000"),
        salvage_amount=Decimal("1000.0000"),
        accumulated_depreciation_amount=Decimal("0.0000"),
        monthly_depreciation_amount=Decimal("250.0000"),
        useful_life_months=36,
        status=status,
        holder_employee_id=ctx.emp_active_id if status == "assigned" else None,
        checked_out_at=now if status == "assigned" else None,
        dispose_voucher_id=None,
        approval_id=None,
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _mint_office_announcement(
    session: Session, ctx: SeedContext, *, status: str = "draft"
) -> OfficeAnnouncement:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = OfficeAnnouncement(
        id=uuid4(),
        title=f"矩阵公告{seq}",
        content="矩阵公告内容",
        audience="all",
        status=status,
        published_by=None,
        published_at=None,
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(row)
    session.flush()
    return row


def _mint_pending_im_approval(
    session: Session,
    *,
    submitter_id: UUID,
    store_id: UUID,
    amount_minor: int,
    internal_sku: str,
) -> Approval:
    target_id = str(uuid4())
    payload = {
        "storeId": str(store_id),
        "internalSku": internal_sku,
        "period": "2026-11",
        "unitCost": {"amountMinor": amount_minor, "currency": "CNY"},
        "amount": {"amountMinor": amount_minor, "currency": "CNY"},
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
        request_id="p5m-seed-im",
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
        request_id="p5m-seed-im",
    )
    approval = session.get(Approval, submission.approval_id)
    assert approval is not None
    return approval


def _seed_context(session: Session) -> SeedContext:
    now = datetime.now(UTC)
    admin_user = _create_role_user(session, username="p5m-seed-admin", role_slugs=("admin",))
    approver_user = _create_role_user(
        session,
        username="p5m-seed-approver",
        role_slugs=("admin", "finance"),
    )
    other_user = _create_role_user(session, username="p5m-seed-other", role_slugs=("operator",))

    store_a = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="US",
        name="P5矩阵店铺A",
        currency="USD",
        legal_entity="主体A",
    )
    store_b = Store(
        id=uuid4(),
        platform="amazon",
        marketplace="DE",
        name="P5矩阵店铺B",
        currency="EUR",
        legal_entity="主体B",
    )
    session.add_all([store_a, store_b])
    session.flush()

    session.add(
        Sku(
            id=uuid4(),
            store_id=store_a.id,
            platform_sku="PLT-P5M-SKU-A",
            internal_sku="P5M-SKU-A",
            title="P5矩阵商品A",
            aliases_json=[],
            active=True,
            created_at=now,
            updated_at=now,
        )
    )
    session.add(
        AccountingPeriod(
            id=uuid4(),
            period="2026-11",
            status="open",
            closed_by=None,
            closed_at=None,
            version=1,
            created_at=now,
            updated_at=now,
        )
    )
    for approval_type in ("asset", "depreciationrun", "adcampaign", "ticket", "skucost"):
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type=approval_type,
                version=1,
                steps_json=[{"kind": "role", "role": Role.FINANCE.value}],
                enabled=True,
                updated_by=approver_user.id,
                updated_at=now,
            )
        )
    session.flush()

    dept_default = HrDepartment(
        id=uuid4(),
        code="dept_default",
        name="默认运营部门",
        parent_id=None,
        head_user_id=admin_user.id,
        status="active",
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(dept_default)
    session.flush()

    emp_active = HrEmployee(
        id=uuid4(),
        employee_no="EMP-BASE-001",
        user_id=other_user.id,
        name="基准活跃员工",
        department_id=dept_default.id,
        department_code="dept_default",
        position="运营专员",
        email="base-emp@matrix.invalid",
        manager_user_id=admin_user.id,
        employment_status="active",
        hire_date=date(2025, 1, 1),
        offboard_date=None,
        base_salary_amount=Decimal("12000.0000"),
        currency="CNY",
        id_number="310101199501011234",
        bank_account="6222021001122334455",
        leave_balance_days=100,
        contract_meta_json={},
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    emp_onboarding = HrEmployee(
        id=uuid4(),
        employee_no="EMP-ONB-001",
        user_id=None,
        name="基准待转正员工",
        department_id=dept_default.id,
        department_code="dept_default",
        position="实习生",
        email="onb-emp@matrix.invalid",
        manager_user_id=admin_user.id,
        employment_status="onboarding",
        hire_date=date(2026, 11, 1),
        offboard_date=None,
        base_salary_amount=Decimal("6000.0000"),
        currency="CNY",
        id_number="310101199801011234",
        bank_account="6222021001122339999",
        leave_balance_days=5,
        contract_meta_json={},
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add_all([emp_active, emp_onboarding])
    session.flush()

    verified_rule = HrPayrollRule(
        id=uuid4(),
        city="SH",
        rule_version=1,
        effective_from=date(2026, 1, 1),
        pension_rate=Decimal("0.0800"),
        medical_rate=Decimal("0.0200"),
        unemployment_rate=Decimal("0.0050"),
        housing_fund_rate=Decimal("0.0700"),
        base_min_amount=Decimal("7000.0000"),
        base_max_amount=Decimal("36000.0000"),
        tax_threshold_amount=Decimal("5000.0000"),
        verified=True,
        verified_by=admin_user.id,
        verified_at=now,
        status="active",
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(verified_rule)
    session.flush()

    crm_customer = CrmCustomer(
        id=uuid4(),
        name="P5基准客户",
        kind="enterprise",
        country="US",
        currency="USD",
        owner_user_id=admin_user.id,
        website="https://cust.example.invalid",
        email="cust@example.invalid",
        phone="+1-555-0100",
        note="基准客户",
        tags_json=["VIP"],
        status="active",
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add(crm_customer)
    session.flush()

    crm_contact = CrmContact(
        id=uuid4(),
        customer_id=crm_customer.id,
        name="基准联系人",
        title="采购经理",
        phone="+1-555-0108",
        email="contact@example.invalid",
        is_primary=True,
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    crm_lead = CrmLead(
        id=uuid4(),
        name="基准线索",
        company="Lead Co",
        email="lead@example.invalid",
        phone="+1-555-0111",
        source="website",
        owner_user_id=admin_user.id,
        stage="new",
        customer_id=None,
        contact_id=None,
        opportunity_id=None,
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    crm_opp = CrmOpportunity(
        id=uuid4(),
        customer_id=crm_customer.id,
        lead_id=None,
        store_id=store_a.id,
        name="基准商机",
        expected_amount=Decimal("2000.0000"),
        currency="USD",
        internal_sku="P5M-SKU-A",
        qty=2,
        stage="open",
        lose_reason=None,
        sales_order_id=None,
        owner_user_id=admin_user.id,
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    crm_ticket = CrmTicket(
        id=uuid4(),
        customer_id=crm_customer.id,
        sales_order_id=None,
        subject="基准售后工单",
        category="after_sales",
        priority="medium",
        status="open",
        replies_json=[],
        assignee_user_id=admin_user.id,
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add_all([crm_contact, crm_lead, crm_opp, crm_ticket])
    session.flush()

    session.add(
        CrmCustomerReview(
            id=uuid4(),
            store_id=store_a.id,
            internal_sku="P5M-SKU-A",
            source="amazon",
            author="Buyer Base",
            rating=5,
            title="Great",
            content="Good quality",
            status="published",
            reviewed_at=now,
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={"source": "p5_matrix_seed"},
        )
    )

    office_contract = OfficeContract(
        id=uuid4(),
        contract_no="CT-BASE-001",
        title="基准行政合同",
        counterparty="基准物业",
        effective_from=date(2026, 11, 1),
        expires_at=date(2027, 11, 1),
        currency="CNY",
        contract_amount=Decimal("10000.0000"),
        owner_employee_id=emp_active.id,
        status="draft",
        note="基准合同",
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    office_asset_idle = OfficeAsset(
        id=uuid4(),
        asset_code="FA-BASE-IDLE",
        name="基准空闲资产",
        category="it_equipment",
        currency="CNY",
        purchase_amount=Decimal("10000.0000"),
        salvage_amount=Decimal("1000.0000"),
        accumulated_depreciation_amount=Decimal("0.0000"),
        monthly_depreciation_amount=Decimal("250.0000"),
        useful_life_months=36,
        status="idle",
        holder_employee_id=None,
        checked_out_at=None,
        dispose_voucher_id=None,
        approval_id=None,
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    office_asset_assigned = OfficeAsset(
        id=uuid4(),
        asset_code="FA-BASE-ASSG",
        name="基准已领用资产",
        category="it_equipment",
        currency="CNY",
        purchase_amount=Decimal("8000.0000"),
        salvage_amount=Decimal("800.0000"),
        accumulated_depreciation_amount=Decimal("0.0000"),
        monthly_depreciation_amount=Decimal("200.0000"),
        useful_life_months=36,
        status="assigned",
        holder_employee_id=emp_active.id,
        checked_out_at=now,
        dispose_voucher_id=None,
        approval_id=None,
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    office_announcement = OfficeAnnouncement(
        id=uuid4(),
        title="基准草稿公告",
        content="基准公告内容",
        audience="all",
        status="draft",
        published_by=None,
        published_at=None,
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    office_supply = OfficeSupply(
        id=uuid4(),
        code="SUP-BASE-001",
        name="基准A4打印纸",
        unit="box",
        on_hand_qty=5000,
        safety_qty=10,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    ad_campaign = AdCampaign(
        id=uuid4(),
        store_id=store_a.id,
        campaign_code="CAMP-BASE-US-01",
        name="基准北美广告活动",
        platform="amazon",
        currency="USD",
        spend_amount=Decimal("100.0000"),
        sales_revenue_amount=Decimal("400.0000"),
        impressions=2000,
        clicks=100,
        status="active",
        version=1,
        created_by=admin_user.id,
        created_at=now,
        updated_at=now,
        provenance_json={"source": "p5_matrix_seed"},
    )
    session.add_all(
        [
            office_contract,
            office_asset_idle,
            office_asset_assigned,
            office_announcement,
            office_supply,
            ad_campaign,
        ]
    )
    session.flush()

    im_approval = _mint_pending_im_approval(
        session,
        submitter_id=other_user.id,
        store_id=store_a.id,
        amount_minor=12000 * 10000,
        internal_sku="P5M-SKU-A",
    )

    ctx = SeedContext(
        store_a_id=store_a.id,
        store_b_id=store_b.id,
        admin_user_id=admin_user.id,
        approver_user_id=approver_user.id,
        other_user_id=other_user.id,
        current_user_id=admin_user.id,
        current_role_slug=Role.ADMIN.value,
        dept_default_id=dept_default.id,
        emp_active_id=emp_active.id,
        emp_active_no=emp_active.employee_no,
        emp_onboarding_id=emp_onboarding.id,
        payroll_rule_verified_id=verified_rule.id,
        payroll_run_calculated_id=uuid4(),
        payroll_run_reviewed_id=uuid4(),
        payroll_run_approved_id=uuid4(),
        crm_customer_id=crm_customer.id,
        crm_contact_id=crm_contact.id,
        crm_lead_id=crm_lead.id,
        crm_opp_store_a_id=crm_opp.id,
        crm_ticket_id=crm_ticket.id,
        office_contract_id=office_contract.id,
        office_asset_idle_id=office_asset_idle.id,
        office_asset_assigned_id=office_asset_assigned.id,
        office_announcement_draft_id=office_announcement.id,
        office_supply_id=office_supply.id,
        ad_campaign_store_a_id=ad_campaign.id,
        im_approval_id=im_approval.id,
    )
    ctx.user_emp_map[other_user.id] = emp_active.id

    run_calc = _mint_payroll_run(session, ctx, status="calculated", with_approved_approval=False)
    run_rev = _mint_payroll_run(session, ctx, status="reviewed", with_approved_approval=False)
    run_app = _mint_payroll_run(session, ctx, status="approved", with_approved_approval=True)
    ctx.payroll_run_calculated_id = run_calc.id
    ctx.payroll_run_reviewed_id = run_rev.id
    ctx.payroll_run_approved_id = run_app.id
    return ctx


# ---------------------------------------------------------------------------
# Request Builders (75 驱动)
# ---------------------------------------------------------------------------


def _prep_hr_departments_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/hr/departments")


def _prep_hr_departments_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/hr/departments",
        json={"code": f"dept_m_{seq}", "name": f"矩阵部门{seq}"},
        headers=_idem_header(ctx, "hr-dept-create"),
    )


def _prep_hr_department_deactivate(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.dept_default_id
    if fresh:
        seq = ctx.next_seq()
        dept = _mint_department(s, ctx, code=f"dept_deact_{seq}", name=f"待停用部门{seq}")
        target_id = dept.id
    return PreparedRequest(
        f"/api/v1/hr/departments/{target_id}/deactivate",
        json={"reason": "矩阵停用测试", "expectedVersion": 1},
        headers=_idem_header(ctx, "hr-dept-deact"),
    )


def _prep_hr_employees_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/hr/employees")


def _prep_hr_employees_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/hr/employees",
        json={
            "employeeNo": f"EMP-C-{seq:05d}",
            "name": f"新建矩阵员工{seq}",
            "departmentId": str(ctx.dept_default_id),
            "position": "专员",
            "baseSalary": {"amountMinor": 100000000, "currency": "CNY"},
        },
        headers=_idem_header(ctx, "hr-emp-create"),
    )


def _prep_hr_employee_get(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/hr/employees/{ctx.emp_active_id}")


def _prep_hr_employee_patch(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/hr/employees/{ctx.emp_active_id}",
        json={"position": f"高级运营-{ctx.next_seq()}"},
    )


def _prep_hr_employee_status(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.emp_onboarding_id
    if fresh:
        emp = _mint_employee(s, ctx, dept_id=ctx.dept_default_id, status="onboarding")
        target_id = emp.id
    return PreparedRequest(
        f"/api/v1/hr/employees/{target_id}/status",
        json={"status": "active", "expectedVersion": 1},
        headers=_idem_header(ctx, "hr-emp-status"),
    )


def _prep_hr_attendance_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/hr/attendance")


def _prep_hr_attendance_import(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    work_day = (date(2020, 1, 1) + timedelta(days=seq)).isoformat()
    csv_bytes = (
        f"employeeNo,workDate,status,lateMinutes,overtimeMinutes\n"
        f"{ctx.emp_active_no},{work_day},present,0,15\n"
    ).encode()
    return PreparedRequest(
        "/api/v1/hr/attendance/imports",
        files={"file": (f"att_{seq}.csv", csv_bytes, "text/csv")},
        data={"meta": json.dumps({"period": work_day[:7], "source": "matrix"})},
        headers=_idem_header(ctx, "hr-att-imp"),
    )


def _prep_hr_leave_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/hr/leave-requests")


def _prep_hr_leave_create(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    emp_id = _ensure_current_user_employee(s, ctx) if fresh else ctx.emp_active_id
    return PreparedRequest(
        "/api/v1/hr/leave-requests",
        json={
            "employeeId": str(emp_id),
            "leaveType": "personal",
            "startDate": "2026-11-20",
            "endDate": "2026-11-20",
            "reason": "矩阵请假测试",
        },
        headers=_idem_header(ctx, "hr-leave-create"),
    )


def _prep_hr_payroll_runs_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/hr/payroll-runs")


def _prep_hr_payroll_runs_calc(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/hr/payroll-runs/calculate",
        json={
            "period": "2026-11",
            "ruleId": str(ctx.payroll_rule_verified_id),
            "employeeIds": [str(ctx.emp_active_id)],
        },
        headers=_idem_header(ctx, "hr-run-calc"),
    )


def _prep_hr_payroll_run_get(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/hr/payroll-runs/{ctx.payroll_run_calculated_id}")


def _prep_hr_payroll_run_review(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.payroll_run_calculated_id
    if fresh:
        run = _mint_payroll_run(s, ctx, status="calculated", with_approved_approval=False)
        target_id = run.id
    return PreparedRequest(
        f"/api/v1/hr/payroll-runs/{target_id}/review",
        json={"reviewReason": "矩阵复核通过", "expectedVersion": 1},
        headers=_idem_header(ctx, "hr-run-review"),
    )


def _prep_hr_payroll_run_submit(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.payroll_run_reviewed_id
    if fresh:
        run = _mint_payroll_run(s, ctx, status="reviewed", with_approved_approval=False)
        target_id = run.id
    return PreparedRequest(
        f"/api/v1/hr/payroll-runs/{target_id}/submit",
        json={"comment": "矩阵提交审批", "expectedVersion": 1},
        headers=_idem_header(ctx, "hr-run-submit"),
    )


def _prep_hr_payroll_run_publish(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.payroll_run_approved_id
    if fresh:
        run = _mint_payroll_run(s, ctx, status="approved", with_approved_approval=True)
        target_id = run.id
    return PreparedRequest(
        f"/api/v1/hr/payroll-runs/{target_id}/publish-payslips",
        json={"expectedVersion": 1},
        headers=_idem_header(ctx, "hr-run-publish"),
    )


def _prep_hr_payroll_rules_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/hr/payroll-rules")


def _prep_hr_payroll_rules_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/hr/payroll-rules",
        json={
            "city": f"C{seq}",
            "effectiveFrom": "2026-01-01",
            "pensionRate": "0.08",
            "medicalRate": "0.02",
            "unemploymentRate": "0.005",
            "housingFundRate": "0.07",
            "baseMinAmount": "7000",
            "baseMaxAmount": "36000",
            "taxThresholdAmount": "5000",
        },
        headers=_idem_header(ctx, "hr-rule-create"),
    )


def _prep_hr_payroll_rule_verify(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.payroll_rule_verified_id
    if fresh:
        rule = _mint_payroll_rule(s, ctx, city="BJ", verified=False)
        target_id = rule.id
    return PreparedRequest(
        f"/api/v1/hr/payroll-rules/{target_id}/verify",
        json={"comment": "矩阵规则核实", "expectedVersion": 1},
        headers=_idem_header(ctx, "hr-rule-verify"),
    )


def _prep_hr_tax_deductions_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/hr/tax-deductions")


def _prep_hr_tax_deductions_create(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/hr/tax-deductions",
        json={
            "employeeId": str(ctx.emp_active_id),
            "category": "child_education",
            "monthlyAmount": {"amountMinor": 20000000, "currency": "CNY"},
            "effectiveFrom": "2026-01-01",
        },
        headers=_idem_header(ctx, "hr-ded-create"),
    )


def _prep_hr_payslips_mine(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/hr/payslips/mine")


def _prep_crm_dashboard(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/crm/dashboard")


def _prep_crm_accounts_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/crm/accounts")


def _prep_crm_accounts_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/crm/accounts",
        json={"name": f"矩阵客户{seq}", "kind": "enterprise", "country": "US", "currency": "USD"},
        headers=_idem_header(ctx, "crm-acc-create"),
    )


def _prep_crm_account_get(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/crm/accounts/{ctx.crm_customer_id}")


def _prep_crm_account_deactivate(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.crm_customer_id
    if fresh:
        cust = _mint_customer(s, ctx, name=f"待停用客户{ctx.next_seq()}")
        target_id = cust.id
    return PreparedRequest(
        f"/api/v1/crm/accounts/{target_id}/deactivate",
        json={"reason": "矩阵停用客户", "expectedVersion": 1},
        headers=_idem_header(ctx, "crm-acc-deact"),
    )


def _prep_crm_leads_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/crm/leads")


def _prep_crm_leads_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/crm/leads",
        json={"name": f"矩阵线索{seq}", "company": f"Co {seq}", "source": "website"},
        headers=_idem_header(ctx, "crm-lead-create"),
    )


def _prep_crm_lead_get(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/crm/leads/{ctx.crm_lead_id}")


def _prep_crm_lead_stage(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/crm/leads/{ctx.crm_lead_id}/stage",
        json={"stage": "qualified"},
        headers=_idem_header(ctx, "crm-lead-stage"),
    )


def _prep_crm_lead_convert(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.crm_lead_id
    if fresh:
        lead = _mint_lead(s, ctx, stage="qualified")
        target_id = lead.id
    return PreparedRequest(
        f"/api/v1/crm/leads/{target_id}/convert",
        json={
            "storeId": str(ctx.store_a_id),
            "expectedAmount": {"amountMinor": 10000000, "currency": "USD"},
            "internalSku": "P5M-SKU-A",
            "qty": 2,
            "expectedVersion": 1,
        },
        headers=_idem_header(ctx, "crm-lead-conv"),
    )


def _prep_crm_opportunities_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/crm/opportunities")


def _prep_crm_opportunity_get(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/crm/opportunities/{ctx.crm_opp_store_a_id}")


def _prep_crm_opportunity_win(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.crm_opp_store_a_id
    if fresh:
        opp = _mint_opportunity(s, ctx, store_id=ctx.store_a_id, stage="open")
        target_id = opp.id
    return PreparedRequest(
        f"/api/v1/crm/opportunities/{target_id}/win",
        json={"expectedVersion": 1},
        headers=_idem_header(ctx, "crm-opp-win"),
    )


def _prep_crm_opportunity_lose(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.crm_opp_store_a_id
    if fresh:
        opp = _mint_opportunity(s, ctx, store_id=ctx.store_a_id, stage="open")
        target_id = opp.id
    return PreparedRequest(
        f"/api/v1/crm/opportunities/{target_id}/lose",
        json={"lossReason": "矩阵输单测试", "expectedVersion": 1},
        headers=_idem_header(ctx, "crm-opp-lose"),
    )


def _prep_crm_contacts_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/crm/contacts")


def _prep_crm_contact_get(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/crm/contacts/{ctx.crm_contact_id}")


def _prep_crm_activities_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/crm/activities")


def _prep_crm_activities_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/crm/activities",
        json={"customerId": str(ctx.crm_customer_id), "kind": "call", "subject": f"矩阵回访{seq}"},
        headers=_idem_header(ctx, "crm-act-create"),
    )


def _prep_crm_tickets_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/crm/tickets")


def _prep_crm_tickets_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/crm/tickets",
        json={
            "customerId": str(ctx.crm_customer_id),
            "subject": f"矩阵新工单{seq}",
            "category": "after_sales",
            "priority": "medium",
        },
        headers=_idem_header(ctx, "crm-tkt-create"),
    )


def _prep_crm_ticket_get(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/crm/tickets/{ctx.crm_ticket_id}")


def _prep_crm_ticket_status(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/crm/tickets/{ctx.crm_ticket_id}/status",
        json={"status": "in_progress"},
        headers=_idem_header(ctx, "crm-tkt-status"),
    )


def _prep_crm_ticket_replies(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.crm_ticket_id
    expected_ver = 1
    if fresh:
        ticket = _mint_ticket(s, ctx, status="open")
        target_id = ticket.id
    return PreparedRequest(
        f"/api/v1/crm/tickets/{target_id}/replies",
        json={"content": "矩阵客服对外回复测试", "expectedVersion": expected_ver},
        headers=_idem_header(ctx, "crm-tkt-reply"),
    )


def _prep_crm_reviews_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/crm/reviews")


def _prep_office_contracts_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/office/contracts")


def _prep_office_contracts_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/office/contracts",
        json={
            "contractNo": f"CT-M-{seq}",
            "title": f"矩阵合同{seq}",
            "counterparty": "园区物业",
            "expiresAt": "2027-12-31",
            "contractAmount": {"amountMinor": 10000000, "currency": "CNY"},
        },
        headers=_idem_header(ctx, "off-ct-create"),
    )


def _prep_office_contract_patch(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/office/contracts/{ctx.office_contract_id}",
        json={"note": f"矩阵更新-{ctx.next_seq()}"},
        headers=_idem_header(ctx, "off-ct-patch"),
    )


def _prep_office_assets_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/office/assets")


def _prep_office_assets_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/office/assets",
        json={
            "assetCode": f"FA-C-{seq:05d}",
            "name": f"新建矩阵资产{seq}",
            "category": "it_equipment",
            "purchaseAmount": {"amountMinor": 100000000, "currency": "CNY"},
            "salvageAmount": {"amountMinor": 10000000, "currency": "CNY"},
            "usefulLifeMonths": 36,
        },
        headers=_idem_header(ctx, "off-asset-create"),
    )


def _prep_office_depreciation_create(
    _s: Session, ctx: SeedContext, _fresh: bool
) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/office/assets/depreciation-runs",
        json={"period": "2026-11", "currency": "CNY"},
        headers=_idem_header(ctx, "off-dep-create"),
    )


def _prep_office_asset_get(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/office/assets/{ctx.office_asset_idle_id}")


def _prep_office_asset_checkout(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.office_asset_idle_id
    if fresh:
        asset = _mint_office_asset(s, ctx, status="idle")
        target_id = asset.id
    return PreparedRequest(
        f"/api/v1/office/assets/{target_id}/checkout",
        json={"holderEmployeeId": str(ctx.emp_active_id), "note": "矩阵领用"},
        headers=_idem_header(ctx, "off-asset-co"),
    )


def _prep_office_asset_return(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.office_asset_assigned_id
    if fresh:
        asset = _mint_office_asset(s, ctx, status="assigned")
        target_id = asset.id
    return PreparedRequest(
        f"/api/v1/office/assets/{target_id}/return",
        json={"note": "矩阵归还"},
        headers=_idem_header(ctx, "off-asset-ret"),
    )


def _prep_office_asset_dispose(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/office/assets/{ctx.office_asset_idle_id}/dispose",
        json={
            "period": "2026-11",
            "disposalAmount": {"amountMinor": 20000000, "currency": "CNY"},
            "reason": "矩阵处置申请",
        },
        headers=_idem_header(ctx, "off-asset-disp"),
    )


def _prep_office_announcements_list(
    _s: Session, _ctx: SeedContext, _fresh: bool
) -> PreparedRequest:
    return PreparedRequest("/api/v1/office/announcements")


def _prep_office_announcements_create(
    _s: Session, ctx: SeedContext, fresh: bool
) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    return PreparedRequest(
        "/api/v1/office/announcements",
        json={"title": f"矩阵新建公告{seq}", "content": "公告正文", "audience": "all"},
        headers=_idem_header(ctx, "off-ann-create"),
    )


def _prep_office_announcement_publish(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    target_id = ctx.office_announcement_draft_id
    if fresh:
        ann = _mint_office_announcement(s, ctx, status="draft")
        target_id = ann.id
    return PreparedRequest(
        f"/api/v1/office/announcements/{target_id}/publish",
        json={},
        headers=_idem_header(ctx, "off-ann-pub"),
    )


def _prep_office_supplies_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/office/supplies")


def _prep_office_supply_request_create(
    _s: Session, ctx: SeedContext, _fresh: bool
) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/office/supply-requests",
        json={"supplyId": str(ctx.office_supply_id), "requestedQty": 1, "reason": "矩阵领用"},
        headers=_idem_header(ctx, "off-sup-req"),
    )


def _prep_ads_campaigns_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/ads/campaigns")


def _prep_ads_imports_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/ads/imports")


def _prep_ads_imports_create(_s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq() if fresh else 0
    spend_day = (date(2020, 1, 1) + timedelta(days=seq)).isoformat()
    csv_bytes = (
        "store_id,campaign_code,campaign_name,platform,spend_date,currency,"
        "spend_amount,sales_revenue_amount,impressions,clicks\n"
        f"{ctx.store_a_id},CAMP-M-{seq},矩阵广告活动{seq},amazon,{spend_day},USD,12.34,49.36,500,25\n"
    ).encode()
    return PreparedRequest(
        "/api/v1/ads/imports",
        files={"file": (f"ads_{seq}.csv", csv_bytes, "text/csv")},
        data={"meta": json.dumps({"storeId": str(ctx.store_a_id), "platform": "amazon"})},
        headers=_idem_header(ctx, "ads-imp"),
    )


def _prep_ads_performance_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/ads/performance")


def _prep_ads_allocations_list(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/ads/allocations")


def _prep_ads_campaign_allocation_put(
    _s: Session, ctx: SeedContext, _fresh: bool
) -> PreparedRequest:
    return PreparedRequest(
        f"/api/v1/ads/campaigns/{ctx.ad_campaign_store_a_id}/allocation",
        json={
            "period": "2026-11",
            "items": [
                {"internalSku": "P5M-SKU-A", "ratio": "0.4"},
                {"internalSku": "P5M-SKU-B", "ratio": "0.6"},
            ],
        },
        headers=_idem_header(ctx, "ads-alloc-put"),
    )


def _prep_im_bindings_me(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/im/bindings/me")


def _prep_im_binding_start(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/im/bindings/feishu/start",
        json={},
        headers=_idem_header(ctx, "im-bind-start"),
    )


def _prep_im_binding_delete(s: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if fresh:
        now = datetime.now(UTC)
        row = s.scalar(
            select(ImBinding).where(
                ImBinding.user_id == ctx.current_user_id,
                ImBinding.channel == "feishu",
            )
        )
        if row is None:
            s.add(
                ImBinding(
                    id=uuid4(),
                    user_id=ctx.current_user_id,
                    channel="feishu",
                    external_user_id=f"ext-m-{ctx.current_user_id.hex[:8]}-{ctx.next_seq()}",
                    oauth_state=None,
                    status="bound",
                    bound_at=now,
                    unbound_at=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                    provenance_json={"source": "p5_matrix_seed"},
                )
            )
        else:
            row.status = "bound"
            row.external_user_id = f"ext-m-{ctx.current_user_id.hex[:8]}-{ctx.next_seq()}"
            row.unbound_at = None
            row.updated_at = now
        s.flush()
    return PreparedRequest(
        "/api/v1/im/bindings/feishu",
        headers=_idem_header(ctx, "im-bind-del"),
    )


def _prep_im_approval_settings_get(_s: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest("/api/v1/im/approval-settings")


def _prep_im_approval_settings_put(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/im/approval-settings",
        json={
            "enabled": True,
            "allowedTypes": ["skucost"],
            "channels": ["feishu"],
            "cardTtlMinutes": 1440,
            "currency": "CNY",
            "webOnlyThresholdAmount": "50000",
        },
        headers=_idem_header(ctx, "im-settings-put"),
    )


def _prep_im_card_preview(_s: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/im/approval-cards/{ctx.im_approval_id}/preview")


_DRIVER_DEFS: tuple[OperationDriver, ...] = (
    # --- HR & Payroll (24) ---
    OperationDriver(
        "GET",
        "/api/v1/hr/departments",
        "Department",
        "Department.list",
        "employee_record:read",
        "none",
        200,
        _prep_hr_departments_list,
        scope_mode="hr_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/departments",
        "Department",
        "Department.create",
        "employee_record:write",
        "critical",
        201,
        _prep_hr_departments_create,
        scope_mode="hr_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/departments/{id}/deactivate",
        "Department",
        "Department.deactivate",
        "employee_record:write",
        "critical",
        200,
        _prep_hr_department_deactivate,
        scope_mode="hr_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/employees",
        "Employee",
        "Employee.list",
        "employee_record:read",
        "none",
        200,
        _prep_hr_employees_list,
        scope_mode="hr_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/employees",
        "Employee",
        "Employee.create",
        "employee_record:write",
        "critical",
        201,
        _prep_hr_employees_create,
        scope_mode="hr_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/employees/{id}",
        "Employee",
        "Employee.get",
        "employee_record:read",
        "none",
        200,
        _prep_hr_employee_get,
        scope_mode="hr_detail",
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/hr/employees/{id}",
        "Employee",
        "Employee.update",
        "employee_record:write",
        "critical",
        200,
        _prep_hr_employee_patch,
        scope_mode="hr_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/employees/{id}/status",
        "Employee",
        "Employee.status",
        "employee_record:write",
        "critical",
        200,
        _prep_hr_employee_status,
        scope_mode="hr_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/attendance",
        "AttendanceRecord",
        "AttendanceRecord.list",
        "attendance:read",
        "none",
        200,
        _prep_hr_attendance_list,
        scope_mode="hr_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/attendance/imports",
        "IngestBatch",
        "IngestBatch.create",
        "attendance:write",
        "critical",
        201,
        _prep_hr_attendance_import,
        scope_mode="hr_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/leave-requests",
        "LeaveRequest",
        "LeaveRequest.list",
        "leave_application:read",
        "none",
        200,
        _prep_hr_leave_list,
        scope_mode="hr_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/leave-requests",
        "LeaveRequest",
        "LeaveRequest.create",
        "leave_application:create",
        "medium",
        201,
        _prep_hr_leave_create,
        scope_mode="hr_self_or_dept",
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/payroll-runs",
        "PayrollRun",
        "PayrollRun.list",
        "salary_slip:read",
        "none",
        200,
        _prep_hr_payroll_runs_list,
        scope_mode="hr_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/payroll-runs/calculate",
        "PayrollRun",
        "PayrollRun.calculate",
        "salary_slip:create",
        "critical",
        200,
        _prep_hr_payroll_runs_calc,
        scope_mode="hr_payroll_calc",
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/payroll-runs/{id}",
        "PayrollRun",
        "PayrollRun.get",
        "salary_slip:read",
        "none",
        200,
        _prep_hr_payroll_run_get,
        scope_mode="hr_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/payroll-runs/{id}/review",
        "PayrollRun",
        "PayrollRun.review",
        "salary_slip:review",
        "critical",
        200,
        _prep_hr_payroll_run_review,
        scope_mode="hr_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/payroll-runs/{id}/submit",
        "PayrollRun",
        "PayrollRun.submit",
        "salary_slip:submit",
        "critical",
        200,
        _prep_hr_payroll_run_submit,
        scope_mode="hr_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/payroll-runs/{id}/publish-payslips",
        "PayrollRun",
        "PayrollRun.publish_payslips",
        "salary_slip:approve",
        "critical",
        200,
        _prep_hr_payroll_run_publish,
        scope_mode="hr_detail",
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/payroll-rules",
        "PayrollRule",
        "PayrollRule.list",
        "salary_structure:read",
        "none",
        200,
        _prep_hr_payroll_rules_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/payroll-rules",
        "PayrollRule",
        "PayrollRule.create",
        "salary_structure:write",
        "critical",
        201,
        _prep_hr_payroll_rules_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/payroll-rules/{id}/verify",
        "PayrollRule",
        "PayrollRule.verify",
        "salary_structure:approve",
        "critical",
        200,
        _prep_hr_payroll_rule_verify,
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/tax-deductions",
        "TaxDeduction",
        "TaxDeduction.list",
        "employee_tax_exemption_declaration:read",
        "none",
        200,
        _prep_hr_tax_deductions_list,
        scope_mode="hr_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/hr/tax-deductions",
        "TaxDeduction",
        "TaxDeduction.create",
        "employee_tax_exemption_declaration:write",
        "critical",
        201,
        _prep_hr_tax_deductions_create,
        scope_mode="hr_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/hr/payslips/mine",
        "Payslip",
        "Payslip.read_mine",
        "salary_slip:read_own",
        "none",
        200,
        _prep_hr_payslips_mine,
    ),
    # --- CRM (24) ---
    OperationDriver(
        "GET",
        "/api/v1/crm/dashboard",
        "CrmDashboard",
        "CrmDashboard.list",
        "customer:read",
        "none",
        200,
        _prep_crm_dashboard,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/accounts",
        "Customer",
        "Customer.list",
        "customer:read",
        "none",
        200,
        _prep_crm_accounts_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/accounts",
        "Customer",
        "Customer.create",
        "customer:create",
        "medium",
        201,
        _prep_crm_accounts_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/accounts/{id}",
        "Customer",
        "Customer.get",
        "customer:read",
        "none",
        200,
        _prep_crm_account_get,
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/accounts/{id}/deactivate",
        "Customer",
        "Customer.deactivate",
        "customer:write",
        "medium",
        200,
        _prep_crm_account_deactivate,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/leads",
        "Lead",
        "Lead.list",
        "lead:read",
        "none",
        200,
        _prep_crm_leads_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/leads",
        "Lead",
        "Lead.create",
        "lead:create",
        "medium",
        201,
        _prep_crm_leads_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/leads/{id}",
        "Lead",
        "Lead.get",
        "lead:read",
        "none",
        200,
        _prep_crm_lead_get,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/crm/leads/{id}/stage",
        "Lead",
        "Lead.set_stage",
        "lead:write",
        "low",
        200,
        _prep_crm_lead_stage,
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/leads/{id}/convert",
        "Lead",
        "Lead.convert",
        "lead:create",
        "medium",
        200,
        _prep_crm_lead_convert,
        scope_mode="store_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/opportunities",
        "Opportunity",
        "Opportunity.list",
        "lead:read",
        "none",
        200,
        _prep_crm_opportunities_list,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/opportunities/{id}",
        "Opportunity",
        "Opportunity.get",
        "lead:read",
        "none",
        200,
        _prep_crm_opportunity_get,
        scope_mode="store_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/opportunities/{id}/win",
        "Opportunity",
        "Opportunity.win",
        "customer:write",
        "medium",
        200,
        _prep_crm_opportunity_win,
        scope_mode="store_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/opportunities/{id}/lose",
        "Opportunity",
        "Opportunity.lose",
        "customer:write",
        "medium",
        200,
        _prep_crm_opportunity_lose,
        scope_mode="store_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/contacts",
        "Contact",
        "Contact.list",
        "contact:read",
        "none",
        200,
        _prep_crm_contacts_list,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/contacts/{id}",
        "Contact",
        "Contact.get",
        "contact:read",
        "none",
        200,
        _prep_crm_contact_get,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/activities",
        "Activity",
        "Activity.list",
        "contact:read",
        "none",
        200,
        _prep_crm_activities_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/activities",
        "Activity",
        "Activity.create",
        "customer:write",
        "low",
        201,
        _prep_crm_activities_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/tickets",
        "Ticket",
        "Ticket.list",
        "ticket:read",
        "none",
        200,
        _prep_crm_tickets_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/tickets",
        "Ticket",
        "Ticket.create",
        "ticket:create",
        "low",
        201,
        _prep_crm_tickets_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/tickets/{id}",
        "Ticket",
        "Ticket.get",
        "ticket:read",
        "none",
        200,
        _prep_crm_ticket_get,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/crm/tickets/{id}/status",
        "Ticket",
        "Ticket.set_status",
        "ticket:write",
        "low",
        200,
        _prep_crm_ticket_status,
    ),
    OperationDriver(
        "POST",
        "/api/v1/crm/tickets/{id}/replies",
        "Ticket",
        "Ticket.replies",
        "ticket:write",
        "high",
        201,
        _prep_crm_ticket_replies,
    ),
    OperationDriver(
        "GET",
        "/api/v1/crm/reviews",
        "CustomerReview",
        "CustomerReview.list",
        "ticket:read",
        "none",
        200,
        _prep_crm_reviews_list,
    ),
    # --- Office (15) ---
    OperationDriver(
        "GET",
        "/api/v1/office/contracts",
        "OfficeContract",
        "OfficeContract.list",
        "contract:read",
        "none",
        200,
        _prep_office_contracts_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/contracts",
        "OfficeContract",
        "OfficeContract.create",
        "contract:create",
        "medium",
        201,
        _prep_office_contracts_create,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/office/contracts/{id}",
        "OfficeContract",
        "OfficeContract.update",
        "contract:write",
        "medium",
        200,
        _prep_office_contract_patch,
    ),
    OperationDriver(
        "GET",
        "/api/v1/office/assets",
        "Asset",
        "Asset.list",
        "asset:read",
        "none",
        200,
        _prep_office_assets_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/assets",
        "Asset",
        "Asset.create",
        "asset:create",
        "high",
        201,
        _prep_office_assets_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/assets/depreciation-runs",
        "DepreciationRun",
        "DepreciationRun.create",
        "journal_entry:create",
        "high",
        200,
        _prep_office_depreciation_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/office/assets/{id}",
        "Asset",
        "Asset.get",
        "asset:read",
        "none",
        200,
        _prep_office_asset_get,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/assets/{id}/checkout",
        "Asset",
        "Asset.checkout",
        "asset:write",
        "medium",
        200,
        _prep_office_asset_checkout,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/assets/{id}/return",
        "Asset",
        "Asset.return",
        "asset:write",
        "medium",
        200,
        _prep_office_asset_return,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/assets/{id}/dispose",
        "Asset",
        "Asset.dispose",
        "asset:submit",
        "high",
        200,
        _prep_office_asset_dispose,
    ),
    OperationDriver(
        "GET",
        "/api/v1/office/announcements",
        "Announcement",
        "Announcement.list",
        "notification:read",
        "none",
        200,
        _prep_office_announcements_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/announcements",
        "Announcement",
        "Announcement.create",
        "notification:write",
        "medium",
        201,
        _prep_office_announcements_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/announcements/{id}/publish",
        "Announcement",
        "Announcement.publish",
        "notification:write",
        "critical",
        200,
        _prep_office_announcement_publish,
        early_critical_agent_guard=True,
    ),
    OperationDriver(
        "GET",
        "/api/v1/office/supplies",
        "OfficeSupply",
        "OfficeSupply.list",
        "office_supply:read",
        "none",
        200,
        _prep_office_supplies_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/office/supply-requests",
        "SupplyRequest",
        "SupplyRequest.create",
        "office_supply:create",
        "medium",
        201,
        _prep_office_supply_request_create,
    ),
    # --- Ads (6) ---
    OperationDriver(
        "GET",
        "/api/v1/ads/campaigns",
        "AdCampaign",
        "AdCampaign.list",
        "advertisement:read",
        "none",
        200,
        _prep_ads_campaigns_list,
    ),
    OperationDriver(
        "GET",
        "/api/v1/ads/imports",
        "IngestBatch",
        "IngestBatch.list",
        "advertisement:read",
        "none",
        200,
        _prep_ads_imports_list,
    ),
    OperationDriver(
        "POST",
        "/api/v1/ads/imports",
        "IngestBatch",
        "IngestBatch.create",
        "advertisement:import",
        "medium",
        201,
        _prep_ads_imports_create,
        scope_mode="store_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/ads/performance",
        "AdPerformance",
        "AdPerformance.list",
        "advertisement:read",
        "none",
        200,
        _prep_ads_performance_list,
    ),
    OperationDriver(
        "GET",
        "/api/v1/ads/allocations",
        "AdAllocation",
        "AdAllocation.list",
        "advertisement:read",
        "none",
        200,
        _prep_ads_allocations_list,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/ads/campaigns/{id}/allocation",
        "AdCampaign",
        "AdCampaign.set_allocation",
        "advertisement:write",
        "high",
        200,
        _prep_ads_campaign_allocation_put,
        scope_mode="store_write",
    ),
    # --- IM Approvals (6 纳入 OPERATION_DRIVERS + 2 特殊端点由专项测试覆盖) ---
    OperationDriver(
        "GET",
        "/api/v1/im/bindings/me",
        "ImBinding",
        "ImBinding.read_me",
        "integration:read",
        "none",
        200,
        _prep_im_bindings_me,
    ),
    OperationDriver(
        "POST",
        "/api/v1/im/bindings/{channel}/start",
        "ImBinding",
        "ImBinding.start",
        "integration:read",
        "critical",
        200,
        _prep_im_binding_start,
        early_critical_agent_guard=True,
        early_critical_agent_guard_before_perm=True,
    ),
    OperationDriver(
        "DELETE",
        "/api/v1/im/bindings/{channel}",
        "ImBinding",
        "ImBinding.delete",
        "integration:read",
        "critical",
        200,
        _prep_im_binding_delete,
        early_critical_agent_guard=True,
        early_critical_agent_guard_before_perm=True,
    ),
    OperationDriver(
        "GET",
        "/api/v1/im/approval-settings",
        "ImApprovalSetting",
        "ImApprovalSetting.list",
        "approval:write",
        "none",
        200,
        _prep_im_approval_settings_get,
    ),
    OperationDriver(
        "PUT",
        "/api/v1/im/approval-settings",
        "ImApprovalSetting",
        "ImApprovalSetting.update",
        "approval:write",
        "critical",
        200,
        _prep_im_approval_settings_put,
        early_critical_agent_guard=True,
        early_critical_agent_guard_before_perm=True,
    ),
    OperationDriver(
        "GET",
        "/api/v1/im/approval-cards/{approvalId}/preview",
        "ImApprovalCard",
        "ImApprovalCard.read_preview",
        "approval:approve",
        "none",
        200,
        _prep_im_card_preview,
    ),
)

OPERATION_DRIVERS: dict[tuple[str, str], OperationDriver] = {
    (d.method, d.path): d for d in _DRIVER_DEFS
}


def _discover_openapi_v1_and_p5(
    api_database: str,
) -> tuple[int, dict[tuple[str, str], dict[str, Any]]]:
    app = create_app(api_database)
    try:
        spec = app.openapi()
        total_v1 = 0
        p5_routes: dict[tuple[str, str], dict[str, Any]] = {}
        for path, path_item in spec["paths"].items():
            if not path.startswith("/api/v1/"):
                continue
            for method in ("get", "post", "put", "patch", "delete"):
                if method not in path_item:
                    continue
                total_v1 += 1
                if path.startswith(P5_PREFIXES):
                    p5_routes[(method.upper(), path)] = path_item[method]["x-crosserp"]
        return total_v1, p5_routes
    finally:
        app.state.database_engine.dispose()


def _expected_outcome(
    driver: OperationDriver,
    role_slug: str,
    role_permissions: frozenset[str],
    *,
    is_agent: bool,
    ai_enabled: bool,
) -> tuple[int, str | None]:
    # 部分 IM 临界操作先执行 _require_human_user_id 再查权限
    if is_agent and driver.early_critical_agent_guard_before_perm:
        return 403, "AI_AUTONOMY_CAPPED"

    if driver.permission not in role_permissions:
        return 404, None

    if is_agent and not ai_enabled and driver.risk_tier != "none":
        if driver.early_critical_agent_guard:
            return 403, "AI_AUTONOMY_CAPPED"
        return 409, "AI_MODE_OFF"
    if is_agent and ai_enabled and driver.risk_tier == "critical":
        return 403, "AI_AUTONOMY_CAPPED"

    # 店铺维度范围：未授店角色（如 operations_manager）访问绑定店铺的详情/写操作返回 403
    if driver.scope_mode == "store_write" and role_slug in _NO_STORE_GRANT_ROLES:
        return 403, "DATA_SCOPE_DENIED"

    # HR 数据范围失败关闭：hr_admin 模板默认 data_scopes=["employees"] 尚未覆盖 all/department/self
    if role_slug in _HR_UNIMPLEMENTED_SCOPE_ROLES:
        if driver.scope_mode == "hr_detail":
            return 404, None
        if driver.scope_mode == "hr_write":
            return 403, "DATA_SCOPE_DENIED"
        if driver.scope_mode == "hr_payroll_calc":
            return 422, "VALIDATION_ERROR"

    return driver.success_status, None


def _send(client: TestClient, method: str, req: PreparedRequest) -> Any:
    kwargs: dict[str, Any] = {}
    if req.json is not None:
        kwargs["json"] = req.json
    if req.headers is not None:
        kwargs["headers"] = req.headers
    if req.files is not None:
        kwargs["files"] = req.files
    if req.data is not None:
        kwargs["data"] = req.data
    return client.request(method, req.path, **kwargs)


def test_p5_operations_inventory_complete(api_database: str) -> None:
    """精确断言 /api/v1/ 共 535 个接口且 P5 全 77 个接口被完整互斥覆盖且元数据精确匹配。"""
    total_v1, p5_routes = _discover_openapi_v1_and_p5(api_database)
    assert total_v1 == 535
    assert len(p5_routes) == 77
    assert sum(1 for _m, p in p5_routes if p.startswith("/api/v1/hr/")) == 24
    assert sum(1 for _m, p in p5_routes if p.startswith("/api/v1/crm/")) == 24
    assert sum(1 for _m, p in p5_routes if p.startswith("/api/v1/office/")) == 15
    assert sum(1 for _m, p in p5_routes if p.startswith("/api/v1/ads/")) == 6
    assert sum(1 for _m, p in p5_routes if p.startswith("/api/v1/im/")) == 8

    assert len(_DRIVER_DEFS) == 75
    assert len(NON_APPLICABLE_OPERATIONS) == 2
    assert set(OPERATION_DRIVERS).isdisjoint(NON_APPLICABLE_OPERATIONS)
    assert set(OPERATION_DRIVERS) | set(NON_APPLICABLE_OPERATIONS) == set(p5_routes)
    for key, meta in p5_routes.items():
        assert meta["entity"], key
        assert meta["action"], key
        assert meta["permission"], key
        assert meta["riskTier"], key
        if key in OPERATION_DRIVERS:
            driver = OPERATION_DRIVERS[key]
            assert meta["entity"] == driver.entity, key
            assert meta["action"] == driver.action, key
            assert meta["permission"] == driver.permission, key
            assert meta["riskTier"] == driver.risk_tier, key


@pytest.fixture
def _p5_voucher_teardown(api_engine: Any) -> Any:
    """配合 api_engine teardown downgrade_base，在降级前为 store_id=None 凭证补齐店铺外键。"""
    yield
    with Session(api_engine) as session, session.begin():
        first_store_id = session.scalar(select(Store.id).limit(1))
        if first_store_id is not None:
            session.execute(
                update(Voucher).where(Voucher.store_id.is_(None)).values(store_id=first_store_id)
            )


def test_p5_21_roles_and_ai_http_matrix(
    json_client: TestClient,
    api_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
    _p5_voucher_teardown: None,
) -> None:
    """P5 75 登录态接口 × 21 角色 × Human / Agent(normal) / Agent(off) 与委托权限收窄回归矩阵。"""
    app = cast(FastAPI, json_client.app)
    iam = IAMService(api_engine)
    expected_roles = {role.value for role in Role} | set(load_role_templates())
    assert len(expected_roles) == 21
    assert set(iam.roles) == expected_roles

    ai_state = {"enabled": True}

    def _patched_dispatcher_init(self: ActionDispatcher, *args: Any, **kwargs: Any) -> None:
        if not ai_state["enabled"]:
            kwargs["ai_enabled"] = False
            kwargs["ai_mode"] = "off"
        _ORIGINAL_DISPATCHER_INIT(self, *args, **kwargs)

    monkeypatch.setattr(ActionDispatcher, "__init__", _patched_dispatcher_init)

    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        ctx = _seed_context(session)
        seeded_users: dict[str, AppUser] = {}
        for slug in sorted(expected_roles):
            granted_stores = (ctx.store_a_id,) if slug in _OWNED_STORE_ROLES else ()
            user = _create_role_user(
                session,
                username=f"p5m-{slug}",
                role_slugs=(slug,),
                granted_stores=granted_stores,
                granted_by=ctx.admin_user_id,
            )
            seeded_users[slug] = user
            session.expunge(user)

    role_users: dict[str, tuple[AppUser, frozenset[str]]] = {
        slug: (user, iam.current_permissions(_make_principal(user, slug)))
        for slug, user in seeded_users.items()
    }

    _orig_refresh_roles = IAMService._refresh_roles
    _orig_current_perms = IAMService.current_permissions
    _refreshed_iam_ids: set[int] = set()
    _cached_user_perms: dict[UUID, frozenset[str]] = {
        user.id: perms for user, perms in role_users.values()
    }

    def _fast_refresh_roles(self: IAMService) -> None:
        iam_key = id(self)
        if iam_key in _refreshed_iam_ids and self.roles:
            return
        _orig_refresh_roles(self)
        _refreshed_iam_ids.add(iam_key)

    def _fast_current_perms(self: IAMService, principal: Principal) -> frozenset[str]:
        eff = principal.effective_user_id
        if eff is not None and eff in _cached_user_perms and not principal.permissions:
            return _cached_user_perms[eff]
        return _orig_current_perms(self, principal)

    monkeypatch.setattr(IAMService, "_refresh_roles", _fast_refresh_roles)
    monkeypatch.setattr(IAMService, "current_permissions", _fast_current_perms)

    # 1) 未登录全部 75 接口返回 401 AUTH_REQUIRED
    _set_principal(app, monkeypatch, None)
    fallback_reqs: dict[tuple[str, str], PreparedRequest] = {}
    with Session(api_engine) as session:
        for key, driver in OPERATION_DRIVERS.items():
            req = driver.prepare(session, ctx, False)
            fallback_reqs[key] = req
            resp = _send(json_client, driver.method, req)
            assert resp.status_code == 401, (driver.method, driver.path, resp.text)
            assert resp.json()["code"] == "AUTH_REQUIRED"

    # 2) 21 角色 × Human 与 Agent(ai_mode=normal) 遍历全 75 接口
    for slug in sorted(expected_roles):
        user, perms = role_users[slug]
        ctx.current_user_id = user.id
        ctx.current_role_slug = slug
        for is_agent in (False, True):
            principal = _make_principal(user, slug, agent=is_agent)
            _set_principal(app, monkeypatch, principal)
            for key, driver in OPERATION_DRIVERS.items():
                expected_status, expected_code = _expected_outcome(
                    driver, slug, perms, is_agent=is_agent, ai_enabled=True
                )
                needs_fresh = expected_status in {200, 201, 202}
                undo_before = 0
                if needs_fresh:
                    with Session(api_engine) as session, session.begin():
                        req = driver.prepare(session, ctx, True)
                        if is_agent and driver.risk_tier == "medium":
                            undo_before = int(
                                session.scalar(select(func.count()).select_from(AgentUndo)) or 0
                            )
                else:
                    req = fallback_reqs[key]

                resp = _send(json_client, driver.method, req)
                assert resp.status_code == expected_status, (
                    slug,
                    is_agent,
                    driver.method,
                    driver.path,
                    resp.status_code,
                    resp.text,
                )
                if expected_code == "AI_AUTONOMY_CAPPED":
                    assert resp.json()["code"] == "AI_AUTONOMY_CAPPED", resp.json()
                elif expected_code == "DATA_SCOPE_DENIED":
                    assert resp.json()["code"] == "DATA_SCOPE_DENIED", resp.json()
                elif expected_status in {200, 201, 202}:
                    if is_agent and driver.risk_tier == "medium":
                        with Session(api_engine) as check:
                            undo_after = int(
                                check.scalar(select(func.count()).select_from(AgentUndo)) or 0
                            )
                        assert undo_after >= undo_before + 1, (slug, driver.method, driver.path)
                    elif is_agent and driver.risk_tier == "high":
                        payload = resp.json()
                        assert payload["applied"] is False, (driver.path, payload)
                        assert payload.get("approvalId"), (driver.path, payload)
                        state_val = payload.get("state")
                        if state_val is None:
                            state_val = payload.get("status")
                        assert state_val in {
                            "awaiting_initiator",
                            "pending",
                        }, (driver.path, payload)

    # 3) AI 关闭态（ai_mode="off"）：
    #    补齐 super_user 确保全 75 接口均实测到开关拦截；
    #    只读接口不被阻断，前置 critical 守卫返 403，其余写接口返 409 AI_MODE_OFF。
    admin_user, admin_perms = role_users[Role.ADMIN.value]
    missing_for_admin = sorted(
        {d.permission for d in _DRIVER_DEFS if d.permission not in admin_perms}
    )
    if missing_for_admin:
        with Session(api_engine, expire_on_commit=False) as session, session.begin():
            super_user = _create_role_user(
                session,
                username=f"p5m-super-{uuid4().hex[:6]}",
                role_slugs=(Role.ADMIN.value,),
            )
            _allow_permissions(session, super_user.id, *missing_for_admin)
            session.expunge(super_user)
        _cached_user_perms[super_user.id] = iam.current_permissions(
            _make_principal(super_user, Role.ADMIN.value)
        )
    else:
        super_user = admin_user

    ctx.current_user_id = super_user.id
    ctx.current_role_slug = Role.ADMIN.value
    super_agent = _make_principal(super_user, Role.ADMIN.value, agent=True)
    super_human = _make_principal(super_user, Role.ADMIN.value, agent=False)

    with Session(api_engine) as session, session.begin():
        set_ai_mode(session, "off", updated_by=admin_user.id)
    ai_state["enabled"] = False

    _set_principal(app, monkeypatch, super_agent)
    for key, driver in OPERATION_DRIVERS.items():
        with Session(api_engine) as session, session.begin():
            req = driver.prepare(session, ctx, True)
        resp = _send(json_client, driver.method, req)
        if driver.early_critical_agent_guard:
            assert resp.status_code == 403, (key, resp.status_code, resp.text)
            assert resp.json()["code"] == "AI_AUTONOMY_CAPPED", resp.json()
        elif driver.risk_tier != "none":
            assert resp.status_code == 409, (key, resp.status_code, resp.text)
            assert resp.json()["code"] == "AI_MODE_OFF", resp.json()
        else:
            assert resp.status_code == driver.success_status, (key, resp.status_code, resp.text)

    # AI 关闭下 Human 流程仍然完整可用
    _set_principal(app, monkeypatch, super_human)
    for key in (
        ("POST", "/api/v1/hr/leave-requests"),
        ("POST", "/api/v1/crm/leads"),
        ("POST", "/api/v1/office/contracts"),
        ("POST", "/api/v1/ads/imports"),
    ):
        driver = OPERATION_DRIVERS[key]
        with Session(api_engine) as session, session.begin():
            req = driver.prepare(session, ctx, True)
        human_resp = _send(json_client, driver.method, req)
        assert human_resp.status_code == driver.success_status, (key, human_resp.text)

    # 恢复 ai_mode="normal"
    with Session(api_engine) as session, session.begin():
        set_ai_mode(session, "normal", updated_by=admin_user.id)
    ai_state["enabled"] = True

    # 4) 委托权限收窄（represented_permissions）：仅放行显式委托集合
    narrowed_agent = _make_principal(
        super_user,
        Role.ADMIN.value,
        agent=True,
        represented_permissions=frozenset({"customer:read", "advertisement:read"}),
    )
    _set_principal(app, monkeypatch, narrowed_agent)
    assert json_client.get("/api/v1/crm/accounts").status_code == 200
    assert json_client.get("/api/v1/ads/campaigns").status_code == 200
    assert json_client.get("/api/v1/hr/departments").status_code == 404
    assert json_client.get("/api/v1/office/contracts").status_code == 404
    assert (
        json_client.post(
            "/api/v1/crm/accounts",
            json={"name": "越权新建客户"},
            headers=_idem_header(ctx, "narrow-crm-acc"),
        ).status_code
        == 404
    )


def _login_cookie_csrf(client: TestClient, username: str) -> str:
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": _TEST_PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return str(client.cookies["crosserp_csrf"])


def test_p5_im_oauth_and_webhook_full_coverage(
    json_client: TestClient,
    api_engine: Any,
) -> None:
    """专项覆盖 public OAuth 回调(302) 与 HMAC 签名 webhook 的 21 角色与五重门控矩阵。"""
    app = cast(FastAPI, json_client.app)
    app.dependency_overrides.pop(get_principal, None)
    json_client.cookies.clear()

    expected_roles = sorted({role.value for role in Role} | set(load_role_templates()))
    assert len(expected_roles) == 21
    feishu_secret = "p5m-feishu-webhook-secret-9988"

    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        ctx = _seed_context(session)
        session.execute(
            update(WorkflowRule)
            .where(WorkflowRule.approval_type == "skucost")
            .values(steps_json=[{"kind": "role"}])
        )
        submitter = _create_role_user(
            session, username="p5im-submitter", role_slugs=(Role.OPERATOR.value,)
        )
        _allow_permissions(session, submitter.id, "integration:read", "sku_cost:write")
        inactive_user = _create_role_user(
            session, username="p5im-inactive", role_slugs=(Role.FINANCE.value,)
        )
        inactive_user.is_active = False

        role_users: dict[str, AppUser] = {}
        for slug in expected_roles:
            user = _create_role_user(session, username=f"p5im-r-{slug}", role_slugs=(slug,))
            _allow_permissions(session, user.id, "integration:read")
            role_users[slug] = user
            session.expunge(user)
        session.expunge(submitter)
        session.expunge(inactive_user)

    # 管理员配置 IM 审批设置
    admin_csrf = _login_cookie_csrf(json_client, f"p5im-r-{Role.ADMIN.value}")
    cfg_resp = json_client.put(
        "/api/v1/im/approval-settings",
        json={
            "enabled": True,
            "allowedTypes": ["skucost"],
            "channels": ["feishu", "wecom"],
            "cardTtlMinutes": 1440,
            "currency": "CNY",
            "webOnlyThresholdAmount": "50000",
            "callbackSecrets": {"feishu": feishu_secret, "wecom": "p5m-wecom-secret-7766"},
        },
        headers={"X-CSRF-Token": admin_csrf, "Idempotency-Key": "p5im-cfg-1"},
    )
    assert cfg_resp.status_code == 200, cfg_resp.text
    json_client.cookies.clear()

    # 1) OAuth 回调 (GET /api/v1/im/bindings/{channel}/oauth-callback) 全场景
    bad_state_resp = json_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": "forged-state-123", "externalUserId": "ext-forged"},
        follow_redirects=False,
    )
    assert bad_state_resp.status_code == 403

    # 停用用户 state 拒绝
    with Session(api_engine) as session, session.begin():
        now = datetime.now(UTC)
        session.add(
            ImBinding(
                id=uuid4(),
                user_id=inactive_user.id,
                channel="wecom",
                external_user_id=None,
                oauth_state="p5im-inactive-state",
                status="pending",
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
    inactive_cb = json_client.get(
        "/api/v1/im/bindings/wecom/oauth-callback",
        params={"state": "p5im-inactive-state", "externalUserId": "ext-inactive"},
        follow_redirects=False,
    )
    assert inactive_cb.status_code == 403

    # 为 21 个角色依次执行 start -> 未登录调用 oauth-callback 返回 302 完成绑定
    for slug in expected_roles:
        csrf = _login_cookie_csrf(json_client, f"p5im-r-{slug}")
        start_resp = json_client.post(
            "/api/v1/im/bindings/feishu/start",
            json={},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"p5im-start-{slug}"},
        )
        assert start_resp.status_code == 200, (slug, start_resp.text)
        state = start_resp.json()["state"]
        json_client.cookies.clear()

        cb_ok = json_client.get(
            "/api/v1/im/bindings/feishu/oauth-callback",
            params={"state": state, "externalUserId": f"ext-role-{slug}"},
            follow_redirects=False,
        )
        assert cb_ok.status_code == 302, (slug, cb_ok.text)
        assert "/settings/im-bindings" in cb_ok.headers["location"]

        # state 重放必须拒绝 403
        cb_replay = json_client.get(
            "/api/v1/im/bindings/feishu/oauth-callback",
            params={"state": state, "externalUserId": f"ext-role-{slug}"},
            follow_redirects=False,
        )
        assert cb_replay.status_code == 403

    # 外部账号一对一冲突返回 409
    sub_csrf = _login_cookie_csrf(json_client, "p5im-submitter")
    with Session(api_engine) as session, session.begin():
        _allow_permissions(session, submitter.id, "integration:read")
    sub_start = json_client.post(
        "/api/v1/im/bindings/feishu/start",
        json={},
        headers={"X-CSRF-Token": sub_csrf, "Idempotency-Key": "p5im-start-sub"},
    )
    assert sub_start.status_code == 200
    json_client.cookies.clear()
    cb_conflict = json_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": sub_start.json()["state"], "externalUserId": "ext-role-admin"},
        follow_redirects=False,
    )
    assert cb_conflict.status_code == 409

    # 绑定 submitter 到独立外部 ID 用于测 SoD 自审拦截
    sub_csrf = _login_cookie_csrf(json_client, "p5im-submitter")
    sub_start2 = json_client.post(
        "/api/v1/im/bindings/feishu/start",
        json={},
        headers={"X-CSRF-Token": sub_csrf, "Idempotency-Key": "p5im-start-sub-2"},
    )
    json_client.cookies.clear()
    assert (
        json_client.get(
            "/api/v1/im/bindings/feishu/oauth-callback",
            params={"state": sub_start2.json()["state"], "externalUserId": "ext-submitter-1"},
            follow_redirects=False,
        ).status_code
        == 302
    )

    # 2) 签名回调 webhook (POST /api/v1/im/callbacks/{channel}) 21 角色与五重门控
    iam = IAMService(api_engine)
    now_ts = int(time.time())

    def _build_signed(
        *,
        channel: str,
        secret: str,
        approval_id: str,
        external_user_id: str,
        decision: str,
        content_hash: str,
        nonce: str,
        ts: int,
    ) -> dict[str, Any]:
        sig = compute_callback_signature(
            secret,
            channel=channel,
            timestamp=ts,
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
                "timestamp": ts,
                "signature": sig,
                "externalUserId": external_user_id,
                "approvalId": approval_id,
                "decision": decision,
                "contentHash": content_hash,
                "comment": "矩阵回调验证",
            },
        }

    # Gate 1: 签名错误、过期时间戳、未启用渠道均返 403
    with Session(api_engine) as session, session.begin():
        gate_app = _mint_pending_im_approval(
            session,
            submitter_id=submitter.id,
            store_id=ctx.store_a_id,
            amount_minor=12000 * 10000,
            internal_sku="P5M-SKU-A",
        )
        large_app = _mint_pending_im_approval(
            session,
            submitter_id=submitter.id,
            store_id=ctx.store_a_id,
            amount_minor=90000 * 10000,
            internal_sku="P5M-SKU-A",
        )
        gate_id, gate_hash = str(gate_app.id), str(gate_app.payload_hash)
        large_id, large_hash = str(large_app.id), str(large_app.payload_hash)

    assert (
        json_client.post(
            "/api/v1/im/callbacks/feishu",
            json=_build_signed(
                channel="feishu",
                secret="wrong-secret",
                approval_id=gate_id,
                external_user_id="ext-role-finance",
                decision="approve",
                content_hash=gate_hash,
                nonce="m-bad-sig",
                ts=now_ts,
            ),
        ).status_code
        == 403
    )
    assert (
        json_client.post(
            "/api/v1/im/callbacks/feishu",
            json=_build_signed(
                channel="feishu",
                secret=feishu_secret,
                approval_id=gate_id,
                external_user_id="ext-role-finance",
                decision="approve",
                content_hash=gate_hash,
                nonce="m-expired",
                ts=now_ts - 400,
            ),
        ).status_code
        == 403
    )
    assert (
        json_client.post(
            "/api/v1/im/callbacks/dingtalk",
            json=_build_signed(
                channel="dingtalk",
                secret="any",
                approval_id=gate_id,
                external_user_id="ext-role-finance",
                decision="approve",
                content_hash=gate_hash,
                nonce="m-disabled-ch",
                ts=now_ts,
            ),
        ).status_code
        == 403
    )

    # Gate 4/5/SoD: 超额拦截 403、hash 篡改 409、自审拦截 404
    r_large = json_client.post(
        "/api/v1/im/callbacks/feishu",
        json=_build_signed(
            channel="feishu",
            secret=feishu_secret,
            approval_id=large_id,
            external_user_id="ext-role-finance",
            decision="approve",
            content_hash=large_hash,
            nonce="m-large",
            ts=now_ts,
        ),
    )
    assert r_large.status_code == 403 and r_large.json()["code"] == "AMOUNT_LIMIT_EXCEEDED"

    r_tamper = json_client.post(
        "/api/v1/im/callbacks/feishu",
        json=_build_signed(
            channel="feishu",
            secret=feishu_secret,
            approval_id=gate_id,
            external_user_id="ext-role-finance",
            decision="approve",
            content_hash="0" * 64,
            nonce="m-tamper",
            ts=now_ts,
        ),
    )
    assert r_tamper.status_code == 409 and r_tamper.json()["code"] == "PAYLOAD_HASH_MISMATCH"

    with Session(api_engine) as session, session.begin():
        _allow_permissions(session, submitter.id, "approval:approve")
    r_sod = json_client.post(
        "/api/v1/im/callbacks/feishu",
        json=_build_signed(
            channel="feishu",
            secret=feishu_secret,
            approval_id=gate_id,
            external_user_id="ext-submitter-1",
            decision="approve",
            content_hash=gate_hash,
            nonce="m-sod",
            ts=now_ts,
        ),
    )
    assert r_sod.status_code == 404

    # 21 角色全量验证审批回调权限与步骤审批人隔离
    replayed_payload: dict[str, Any] | None
    replayed_payload = None
    replayed_id = ""
    replayed_hash = ""
    replayed_nonce = ""
    succeeded_roles: set[str] = set()
    for slug in expected_roles:
        user = role_users[slug]
        perms = iam.current_permissions(_make_principal(user, slug))
        sku_code = f"P5M-SKU-{slug}"
        with Session(api_engine) as session, session.begin():
            now_dt = datetime.now(UTC)
            session.add(
                Sku(
                    id=uuid4(),
                    store_id=ctx.store_a_id,
                    platform_sku=f"PLT-{sku_code}",
                    internal_sku=sku_code,
                    title=f"IM回调商品-{slug}",
                    aliases_json=[],
                    active=True,
                    created_at=now_dt,
                    updated_at=now_dt,
                )
            )
            session.flush()
            app_row = _mint_pending_im_approval(
                session,
                submitter_id=submitter.id,
                store_id=ctx.store_a_id,
                amount_minor=10000 * 10000,
                internal_sku=sku_code,
            )
            aid = str(app_row.id)
            ahash = str(app_row.payload_hash)
            raw_approvers = app_row.approver_ids
            approver_ids = {str(x) for x in raw_approvers} if raw_approvers is not None else set()
        nonce = f"m-role-{slug}"
        cb_body = _build_signed(
            channel="feishu",
            secret=feishu_secret,
            approval_id=aid,
            external_user_id=f"ext-role-{slug}",
            decision="approve",
            content_hash=ahash,
            nonce=nonce,
            ts=now_ts,
        )
        cb_resp = json_client.post("/api/v1/im/callbacks/feishu", json=cb_body)
        if "approval:approve" in perms and str(user.id) in approver_ids:
            assert cb_resp.status_code == 200, (slug, cb_resp.text)
            assert cb_resp.json()["applied"] is True
            assert cb_resp.json()["status"] == "approved"
            succeeded_roles.add(slug)
            replayed_payload = cb_body
            replayed_id = aid
            replayed_hash = ahash
            replayed_nonce = nonce
        else:
            assert cb_resp.status_code == 404, (slug, cb_resp.text)

    assert succeeded_roles == {Role.ADMIN.value, Role.FINANCE.value}

    # Gate 2: 重放同 nonce 返回 replayed=True，篡改 decision 返回 409
    assert replayed_payload is not None
    replay_ok = json_client.post("/api/v1/im/callbacks/feishu", json=replayed_payload)
    assert replay_ok.status_code == 200 and replay_ok.json()["replayed"] is True

    replay_tamper = json_client.post(
        "/api/v1/im/callbacks/feishu",
        json=_build_signed(
            channel="feishu",
            secret=feishu_secret,
            approval_id=replayed_id,
            external_user_id="ext-role-admin",
            decision="reject",
            content_hash=replayed_hash,
            nonce=replayed_nonce,
            ts=now_ts,
        ),
    )
    assert replay_tamper.status_code == 409
    assert replay_tamper.json()["code"] == "IDEMPOTENCY_REPLAY_MISMATCH"


def test_p5_cross_module_scope_redaction_and_sod_isolation(
    json_client: TestClient,
    api_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """专项验证 HR 部门隔离与字段脱敏、CRM/Ads 跨店越权 403、以及薪资规则核实与 SoD 隔离。"""
    app = cast(FastAPI, json_client.app)

    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        ctx = _seed_context(session)
        admin = _create_role_user(session, username="p5iso-admin", role_slugs=("admin",))
        dept_mgr = _create_role_user(
            session, username="p5iso-dept-mgr", role_slugs=("department_manager",)
        )
        cs_user = _create_role_user(
            session,
            username="p5iso-cs",
            role_slugs=("customer_service",),
            granted_stores=(ctx.store_a_id,),
            granted_by=admin.id,
        )
        op_user = _create_role_user(
            session,
            username="p5iso-op",
            role_slugs=("store_operator",),
            granted_stores=(ctx.store_a_id,),
            granted_by=admin.id,
        )
        ad_user = _create_role_user(
            session,
            username="p5iso-ad",
            role_slugs=("advertising",),
            granted_stores=(ctx.store_a_id,),
            granted_by=admin.id,
        )
        dept_role = session.scalar(select(IamRole).where(IamRole.slug == "department_manager"))
        assert dept_role is not None
        now = datetime.now(UTC)
        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="p5iso-dept-a-rule",
                role_id=dept_role.id,
                entity="Employee",
                scope_type="department",
                values=["dept_iso_a"],
                updated_at=now,
            )
        )
        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="p5iso-dept-a-perm-rule",
                role_id=dept_role.id,
                entity="employee_record:read",
                scope_type="department",
                values=["dept_iso_a"],
                updated_at=now,
            )
        )
        dept_a = _mint_department(session, ctx, code="dept_iso_a", name="隔离部A")
        dept_b = _mint_department(session, ctx, code="dept_iso_b", name="隔离部B")
        emp_a = _mint_employee(session, ctx, dept_id=dept_a.id, dept_code="dept_iso_a")
        emp_b = _mint_employee(session, ctx, dept_id=dept_b.id, dept_code="dept_iso_b")
        opp_b = _mint_opportunity(session, ctx, store_id=ctx.store_b_id, stage="open")
        order_b = SalesOrder(
            id=uuid4(),
            store_id=ctx.store_b_id,
            order_no="ORD-ISO-B-01",
            ordered_at=now,
            status="pending",
            fulfillment="Merchant",
            refund_amount_minor=Decimal("0.0000"),
            currency="EUR",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        camp_b = AdCampaign(
            id=uuid4(),
            store_id=ctx.store_b_id,
            campaign_code="CAMP-ISO-B",
            name="隔离B店广告",
            platform="amazon",
            currency="EUR",
            spend_amount=Decimal("50.0000"),
            sales_revenue_amount=Decimal("100.0000"),
            impressions=100,
            clicks=5,
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        unverified_rule = _mint_payroll_rule(session, ctx, city="GZ", verified=False)
        session.add_all([order_b, camp_b])
        for u in (admin, dept_mgr, cs_user, op_user, ad_user):
            session.expunge(u)
        emp_a_id, emp_b_id = emp_a.id, emp_b.id
        opp_b_id, order_b_id, camp_b_id = opp_b.id, order_b.id, camp_b.id
        unverified_rule_id = unverified_rule.id

    # 1) HR 部门隔离 + 敏感字段脱敏
    _set_principal(app, monkeypatch, _make_principal(dept_mgr, "department_manager"))
    assert json_client.get(f"/api/v1/hr/employees/{emp_b_id}").status_code == 404
    emp_a_resp = json_client.get(f"/api/v1/hr/employees/{emp_a_id}")
    assert emp_a_resp.status_code == 200
    assert "baseSalary" not in emp_a_resp.json()
    assert "idNumber" not in emp_a_resp.json()
    assert "bankAccount" not in emp_a_resp.json()

    # 2) CRM 联系人脱敏 + 跨店越权 403
    _set_principal(app, monkeypatch, _make_principal(op_user, "store_operator"))
    assert json_client.get(f"/api/v1/crm/opportunities/{opp_b_id}").status_code == 403

    _set_principal(app, monkeypatch, _make_principal(cs_user, "customer_service"))
    contact_resp = json_client.get(f"/api/v1/crm/contacts/{ctx.crm_contact_id}")
    assert contact_resp.status_code == 200
    assert "phone" not in contact_resp.json()
    assert "email" not in contact_resp.json()
    assert (
        json_client.get("/api/v1/crm/reviews", params={"storeId": str(ctx.store_b_id)}).status_code
        == 403
    )
    assert (
        json_client.post(
            "/api/v1/crm/tickets",
            json={"salesOrderId": str(order_b_id), "subject": "跨店订单越权工单"},
            headers=_idem_header(ctx, "iso-tkt-b"),
        ).status_code
        == 403
    )

    # 3) Ads 跨店查询与分摊越权 403
    _set_principal(app, monkeypatch, _make_principal(ad_user, "advertising"))
    assert (
        json_client.get(
            "/api/v1/ads/campaigns", params={"storeId": str(ctx.store_b_id)}
        ).status_code
        == 403
    )
    assert (
        json_client.put(
            f"/api/v1/ads/campaigns/{camp_b_id}/allocation",
            json={"period": "2026-11", "items": [{"internalSku": "SKU-B", "ratio": "1"}]},
            headers=_idem_header(ctx, "iso-ads-b"),
        ).status_code
        == 403
    )

    # 4) HR 未核实薪资规则禁止算薪 (422)
    _set_principal(app, monkeypatch, _make_principal(admin, Role.ADMIN.value))
    calc_unverified = json_client.post(
        "/api/v1/hr/payroll-runs/calculate",
        json={
            "period": "2026-11",
            "ruleId": str(unverified_rule_id),
            "employeeIds": [str(ctx.emp_active_id)],
        },
        headers=_idem_header(ctx, "iso-unverified-calc"),
    )
    assert calc_unverified.status_code == 422
    assert calc_unverified.json()["code"] == "UNVERIFIED_RULE_VERSION"
