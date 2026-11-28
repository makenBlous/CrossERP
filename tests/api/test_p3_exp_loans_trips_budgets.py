"""P3-01-loans-trips-budgets 15 接口全量测试: 员工借款、差旅申请与预算管理."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user, grant_role
from crosserp.db.schema import (
    AgentUndo,
    AuditLog,
    Budget,
    EmployeeAdvance,
    EntityEvent,
    EntityVersion,
    ExpenseClaim,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    TravelRequest,
    Voucher,
    VoucherLine,
    WorkflowRule,
)
from crosserp.iam.service import IAMService
from crosserp.platform.principal import ActorType, Principal, get_principal

_PASSWORD = "P3-exp-test-password-123"


def _setup_user(
    engine,
    *,
    role: str | None = Role.ADMIN.value,
    extra_permissions: tuple[str, ...] = (),
    data_scopes: list[str] | None = None,
) -> UUID:
    scopes = [] if data_scopes is None else data_scopes
    built_in_roles = {r.value for r in Role}
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"p3exp-{uuid4().hex[:10]}",
            password=_PASSWORD,
        )
        if role is not None and role in built_in_roles:
            grant_role(session, user.id, role)
        for perm in extra_permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="p3 exp test grant",
                    data_scopes=scopes,
                    created_at=datetime.now(UTC),
                )
            )
        user_id = user.id
    if role is not None and role not in built_in_roles:
        IAMService(engine).assign_role(user_id, role)
    return user_id


def _create_scoped_role(
    engine,
    *,
    permissions: set[str],
    data_scopes: set[str],
) -> tuple[str, UUID]:
    slug = f"p3exp_role_{uuid4().hex[:8]}"
    IAMService(engine).create_role(
        slug,
        name=slug,
        permissions=permissions,
        parent_ids=set(),
        data_scopes=data_scopes,
    )
    with Session(engine) as session:
        role_row = session.scalar(select(IamRole).where(IamRole.slug == slug))
        assert role_row is not None
        return slug, role_row.id


def _grant_department_rule(
    engine,
    *,
    role_id: UUID | None,
    entity: str,
    departments: list[str],
) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                name=f"{entity}-dept-rule-{uuid4().hex[:6]}",
                role_id=role_id,
                entity=entity,
                scope_type="department",
                values=departments,
                updated_by=None,
                updated_at=datetime.now(UTC),
            )
        )


def _use_principal(
    client: TestClient,
    user_id: UUID,
    *,
    roles: frozenset[str] = frozenset({Role.ADMIN.value}),
    agent: bool = False,
) -> Principal:
    principal = Principal(
        user_id=user_id,
        roles=roles,
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id="p3-exp-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="p3-exp-run" if agent else None,
    )
    client.app.dependency_overrides[get_principal] = lambda: principal
    return principal


def _seed_workflow_rule(engine, *, approval_type: str, approver_id: UUID) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type=approval_type,
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=datetime.now(UTC),
            )
        )


def _seed_claim(
    session: Session,
    *,
    employee_id: UUID,
    department: str,
    total: Decimal,
    currency: str = "CNY",
    status: str = "approved",
) -> ExpenseClaim:
    now = datetime.now(UTC)
    row = ExpenseClaim(
        id=uuid4(),
        claim_no=f"CLM-{uuid4().hex[:6].upper()}",
        employee_id=employee_id,
        department=department,
        status=status,
        currency=currency,
        total=total,
        lines_json=[{"title": "差旅住宿", "amount": str(total)}],
        attachments_json=[],
        budget_id=None,
        travel_request_id=None,
        policy_id=None,
        voucher_id=None,
        origin="human",
        paid_by=None,
        paid_at=None,
        payment_account=None,
        version=1,
        created_by=employee_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _seed_budget(
    session: Session,
    *,
    department: str,
    period: str,
    amount: Decimal,
    used: Decimal = Decimal("0.0000"),
    currency: str = "CNY",
    status: str = "draft",
) -> Budget:
    now = datetime.now(UTC)
    row = Budget(
        id=uuid4(),
        department=department,
        period=period,
        currency=currency,
        amount=amount,
        used=used,
        status=status,
        adjustments_json=[],
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def test_p3_exp_openapi_metadata_and_auth_guards(json_client: TestClient, api_engine) -> None:
    paths = json_client.app.openapi()["paths"]
    expected = {
        "/api/v1/expense/loans": [
            ("get", "EmployeeAdvance", "EmployeeAdvance.list", "employee_advance:read", "none"),
            (
                "post",
                "EmployeeAdvance",
                "EmployeeAdvance.create",
                "employee_advance:create",
                "high",
            ),
        ],
        "/api/v1/expense/loans/{id}": [
            ("get", "EmployeeAdvance", "EmployeeAdvance.get", "employee_advance:read", "none"),
        ],
        "/api/v1/expense/loans/{id}/repay": [
            (
                "post",
                "EmployeeAdvance",
                "EmployeeAdvance.repay",
                "employee_advance:write",
                "critical",
            ),
        ],
        "/api/v1/expense/loans/{id}/offset": [
            (
                "post",
                "EmployeeAdvance",
                "EmployeeAdvance.offset",
                "employee_advance:write",
                "high",
            ),
        ],
        "/api/v1/expense/loans/{id}/pay": [
            (
                "post",
                "EmployeeAdvance",
                "EmployeeAdvance.pay",
                "employee_advance:submit",
                "high",
            ),
        ],
        "/api/v1/expense/trips": [
            ("get", "TravelRequest", "TravelRequest.list", "travel_request:read", "none"),
            ("post", "TravelRequest", "TravelRequest.create", "travel_request:create", "medium"),
        ],
        "/api/v1/expense/trips/{id}/submit": [
            ("post", "TravelRequest", "TravelRequest.submit", "travel_request:submit", "high"),
        ],
        "/api/v1/expense/trips/{id}/match-suggestion": [
            (
                "post",
                "TravelRequest",
                "TravelRequest.match_suggestion",
                "travel_request:read",
                "low",
            ),
        ],
        "/api/v1/expense/trips/{id}/match": [
            ("post", "TravelRequest", "TravelRequest.match", "travel_request:write", "high"),
        ],
        "/api/v1/budget/budgets": [
            ("get", "Budget", "Budget.list", "budget:read", "none"),
        ],
        "/api/v1/budget/budgets/{id}": [
            ("get", "Budget", "Budget.get", "budget:read", "none"),
            ("patch", "Budget", "Budget.update", "budget:write", "critical"),
        ],
        "/api/v1/budget/budgets/{id}/adjustments": [
            ("post", "Budget", "Budget.adjustments", "budget:submit", "high"),
        ],
    }

    assert sum(len(items) for items in expected.values()) == 15
    for path, specs in expected.items():
        for method, entity, action, perm, risk in specs:
            assert paths[path][method]["x-crosserp"] == {
                "entity": entity,
                "action": action,
                "permission": perm,
                "riskTier": risk,
            }

    # 401 未登录
    for path, specs in expected.items():
        for method, *_rest in specs:
            url = path.replace("{id}", str(uuid4()))
            if method == "get":
                resp = json_client.get(url)
            elif method == "patch":
                resp = json_client.patch(url, json={}, headers={"Idempotency-Key": f"anon-{path}"})
            else:
                resp = json_client.post(url, json={}, headers={"Idempotency-Key": f"anon-{path}"})
            assert resp.status_code == 401, f"{method} {path}: {resp.text}"
            assert resp.json()["code"] == "AUTH_REQUIRED"

    # 404 无权访问
    nobody_id = _setup_user(api_engine, role=None)
    _use_principal(json_client, nobody_id, roles=frozenset())
    for path, specs in expected.items():
        for method, *_rest in specs:
            url = path.replace("{id}", str(uuid4()))
            if method == "get":
                resp = json_client.get(url)
            elif method == "patch":
                resp = json_client.patch(
                    url, json={}, headers={"Idempotency-Key": f"noperm-{path}"}
                )
            else:
                resp = json_client.post(url, json={}, headers={"Idempotency-Key": f"noperm-{path}"})
            assert resp.status_code == 404, f"{method} {path}: {resp.text}"
            assert resp.json()["code"] == "FORBIDDEN"


def test_loans_lifecycle_approvals_vouchers_repay_offset_and_scope(
    json_client: TestClient, api_engine
) -> None:
    emp_role, _ = _create_scoped_role(
        api_engine,
        permissions={
            "employee_advance:read",
            "employee_advance:create",
            "employee_advance:write",
            "employee_advance:submit",
            "approval:create",
        },
        data_scopes={"self"},
    )
    emp_a_id = _setup_user(api_engine, role=emp_role)
    emp_b_id = _setup_user(api_engine, role=emp_role)
    approver_id = _setup_user(
        api_engine,
        role=Role.ADMIN.value,
    )
    _seed_workflow_rule(api_engine, approval_type="employeeadvance", approver_id=approver_id)

    # 1. emp_a 通过审批链路新建借款 1000 CNY (审批前不落库)
    _use_principal(json_client, emp_a_id, roles=frozenset({emp_role}))
    create_resp = json_client.post(
        "/api/v1/expense/loans",
        headers={"Idempotency-Key": "loan-create-1", "X-Request-ID": "req-loan-c1"},
        json={
            "department": "dept_sales",
            "currency": "CNY",
            "amount": {"amountMinor": 10000000, "currency": "CNY"},
            "reason": "华南拜访差旅备用金",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    create_body = create_resp.json()
    assert create_body["state"] == "pending"
    assert create_body["applied"] is False
    create_app_id = create_body["approvalId"]

    # 幂等回放一致; 冲突返回 409
    replay_create = json_client.post(
        "/api/v1/expense/loans",
        headers={"Idempotency-Key": "loan-create-1"},
        json={
            "department": "dept_sales",
            "currency": "CNY",
            "amount": {"amountMinor": 10000000, "currency": "CNY"},
            "reason": "华南拜访差旅备用金",
        },
    )
    assert replay_create.status_code == 201
    assert replay_create.json() == create_body

    conflict_create = json_client.post(
        "/api/v1/expense/loans",
        headers={"Idempotency-Key": "loan-create-1"},
        json={
            "department": "dept_sales",
            "currency": "CNY",
            "amount": {"amountMinor": 20000000, "currency": "CNY"},
            "reason": "不同金额",
        },
    )
    assert conflict_create.status_code == 409
    assert conflict_create.json()["code"] == "IDEMPOTENCY_CONFLICT"

    with Session(api_engine) as sess:
        assert sess.scalar(select(func.count()).select_from(EmployeeAdvance)) == 0

    # 审批通过 -> EmployeeAdvance 落库且 status == approved, outstanding == 0
    _use_principal(json_client, approver_id)
    dec_create = json_client.post(
        f"/api/v1/approvals/{create_app_id}/decide",
        json={"decision": "approve", "comment": "同意借款申请"},
    )
    assert dec_create.status_code == 200, dec_create.text
    assert dec_create.json()["status"] == "approved"

    with Session(api_engine) as sess:
        loan_row = sess.scalar(select(EmployeeAdvance))
        assert loan_row is not None
        assert loan_row.status == "approved"
        assert loan_row.amount == Decimal("1000.0000")
        assert loan_row.outstanding == Decimal("0.0000")
        loan_id = str(loan_row.id)

    # 2. 数据范围隔离: emp_b (self) 列表看不到, 详情 404
    _use_principal(json_client, emp_b_id, roles=frozenset({emp_role}))
    list_b = json_client.get("/api/v1/expense/loans")
    assert list_b.status_code == 200
    assert list_b.json()["total"] == 0
    get_b = json_client.get(f"/api/v1/expense/loans/{loan_id}")
    assert get_b.status_code == 404

    # emp_a 本人可见
    _use_principal(json_client, emp_a_id, roles=frozenset({emp_role}))
    list_a = json_client.get("/api/v1/expense/loans")
    assert list_a.status_code == 200
    assert list_a.json()["total"] == 1
    assert list_a.json()["items"][0]["id"] == loan_id

    # 未付款前不可还款 (409)
    early_repay = json_client.post(
        f"/api/v1/expense/loans/{loan_id}/repay",
        headers={"Idempotency-Key": "loan-early-repay"},
        json={"amountMinor": 1000000},
    )
    assert early_repay.status_code == 409
    assert early_repay.json()["code"] == "ILLEGAL_TRANSITION"

    # 3. 借款付款 pay (high -> 审批后借 employee_advance 贷 bank_deposit 生草稿并置 paid)
    pay_resp = json_client.post(
        f"/api/v1/expense/loans/{loan_id}/pay",
        headers={"Idempotency-Key": "loan-pay-1"},
        json={"period": "2026-04", "expectedVersion": 1, "comment": "申请打款"},
    )
    assert pay_resp.status_code == 200, pay_resp.text
    assert pay_resp.json()["state"] == "pending"
    assert pay_resp.json()["applied"] is False
    pay_app_id = pay_resp.json()["approvalId"]

    _use_principal(json_client, approver_id)
    dec_pay = json_client.post(
        f"/api/v1/approvals/{pay_app_id}/decide",
        json={"decision": "approve", "comment": "出纳付款审批通过"},
    )
    assert dec_pay.status_code == 200, dec_pay.text

    get_after_pay = json_client.get(f"/api/v1/expense/loans/{loan_id}")
    assert get_after_pay.status_code == 200
    paid_data = get_after_pay.json()
    assert paid_data["status"] == "paid"
    assert paid_data["outstanding"] == {"amountMinor": 10000000, "currency": "CNY"}
    assert paid_data["voucherId"] is not None
    assert paid_data["version"] == 2

    with Session(api_engine) as sess:
        pay_voucher = sess.get(Voucher, UUID(paid_data["voucherId"]))
        assert pay_voucher is not None
        assert pay_voucher.state == "draft"
        assert pay_voucher.total_debit == Decimal("1000.0000")
        assert pay_voucher.total_credit == Decimal("1000.0000")
        pay_lines = list(
            sess.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == pay_voucher.id)
                .order_by(VoucherLine.line_no)
            )
        )
        assert [(line.account_key, line.debit, line.credit) for line in pay_lines] == [
            ("employee_advance", Decimal("1000.0000"), Decimal("0.0000")),
            ("bank_deposit", Decimal("0.0000"), Decimal("1000.0000")),
        ]

    # 4. 借款还款 repay (critical): AI 调用返回 403; 超额还款返回 422; 正常部分还款生效
    _use_principal(json_client, emp_a_id, roles=frozenset({emp_role}), agent=True)
    ai_repay = json_client.post(
        f"/api/v1/expense/loans/{loan_id}/repay",
        headers={"Idempotency-Key": "loan-repay-ai"},
        json={"amountMinor": 2000000, "period": "2026-04"},
    )
    assert ai_repay.status_code == 403
    assert ai_repay.json()["code"] == "AI_AUTONOMY_CAPPED"

    _use_principal(json_client, emp_a_id, roles=frozenset({emp_role}))
    over_repay = json_client.post(
        f"/api/v1/expense/loans/{loan_id}/repay",
        headers={"Idempotency-Key": "loan-repay-over"},
        json={"amountMinor": 15000000, "period": "2026-04"},
    )
    assert over_repay.status_code == 422

    ok_repay = json_client.post(
        f"/api/v1/expense/loans/{loan_id}/repay",
        headers={"Idempotency-Key": "loan-repay-ok1"},
        json={"amount": {"amountMinor": 4000000, "currency": "CNY"}, "period": "2026-04"},
    )
    assert ok_repay.status_code == 200, ok_repay.text
    repay_body = ok_repay.json()
    assert repay_body["status"] == "paid"
    assert repay_body["outstanding"] == {"amountMinor": 6000000, "currency": "CNY"}
    assert repay_body["version"] == 3
    assert len(repay_body["repayments"]) == 1

    with Session(api_engine) as sess:
        repay_voucher = sess.get(Voucher, UUID(repay_body["voucherId"]))
        assert repay_voucher is not None
        repay_lines = list(
            sess.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == repay_voucher.id)
                .order_by(VoucherLine.line_no)
            )
        )
        assert [(line.account_key, line.debit, line.credit) for line in repay_lines] == [
            ("bank_deposit", Decimal("400.0000"), Decimal("0.0000")),
            ("employee_advance", Decimal("0.0000"), Decimal("400.0000")),
        ]

    # 5. 借款冲抵 offset (high): 超额冲抵 422, 他人报销单 422, 审批生效扣减余额至 repaid
    with Session(api_engine) as sess, sess.begin():
        claim_a = _seed_claim(
            sess,
            employee_id=emp_a_id,
            department="dept_sales",
            total=Decimal("800.0000"),
            status="approved",
        )
        claim_b = _seed_claim(
            sess,
            employee_id=emp_b_id,
            department="dept_sales",
            total=Decimal("300.0000"),
            status="approved",
        )
        claim_a_id = str(claim_a.id)
        claim_b_id = str(claim_b.id)

    wrong_emp_offset = json_client.post(
        f"/api/v1/expense/loans/{loan_id}/offset",
        headers={"Idempotency-Key": "loan-offset-wrong-emp"},
        json={"claimId": claim_b_id, "period": "2026-04"},
    )
    assert wrong_emp_offset.status_code == 422

    # 剩余未还 600, 报销总额 800, 传入 700 > min(600, 800) -> 422
    over_offset = json_client.post(
        f"/api/v1/expense/loans/{loan_id}/offset",
        headers={"Idempotency-Key": "loan-offset-over"},
        json={"claimId": claim_a_id, "amountMinor": 7000000, "period": "2026-04"},
    )
    assert over_offset.status_code == 422

    # 正常冲抵 600 (不传金额自动取 min(600, 800) = 600)
    offset_resp = json_client.post(
        f"/api/v1/expense/loans/{loan_id}/offset",
        headers={"Idempotency-Key": "loan-offset-ok"},
        json={"claimId": claim_a_id, "period": "2026-04", "expectedVersion": 3},
    )
    assert offset_resp.status_code == 200, offset_resp.text
    assert offset_resp.json()["state"] == "pending"
    offset_app_id = offset_resp.json()["approvalId"]

    _use_principal(json_client, approver_id)
    dec_offset = json_client.post(
        f"/api/v1/approvals/{offset_app_id}/decide",
        json={"decision": "approve", "comment": "同意冲抵报销"},
    )
    assert dec_offset.status_code == 200, dec_offset.text

    final_loan = json_client.get(f"/api/v1/expense/loans/{loan_id}")
    assert final_loan.status_code == 200
    final_body = final_loan.json()
    assert final_body["status"] == "repaid"
    assert final_body["outstanding"] == {"amountMinor": 0, "currency": "CNY"}
    assert final_body["offsetClaimId"] == claim_a_id
    assert final_body["version"] == 4
    assert len(final_body["repayments"]) == 2

    with Session(api_engine) as sess:
        offset_voucher_id = UUID(final_body["repayments"][1]["voucherId"])
        offset_lines = list(
            sess.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == offset_voucher_id)
                .order_by(VoucherLine.line_no)
            )
        )
        assert [(line.account_key, line.debit, line.credit) for line in offset_lines] == [
            ("admin_expense", Decimal("600.0000"), Decimal("0.0000")),
            ("employee_advance", Decimal("0.0000"), Decimal("600.0000")),
        ]

    # 清理 store_id=None 测试凭证以配合 api_engine teardown downgrade_base
    with Session(api_engine) as sess, sess.begin():
        sess.execute(update(EmployeeAdvance).values(voucher_id=None))
        null_vouchers = list(sess.scalars(select(Voucher.id).where(Voucher.store_id.is_(None))))
        if null_vouchers:
            sess.execute(delete(VoucherLine).where(VoucherLine.voucher_id.in_(null_vouchers)))
            sess.execute(delete(Voucher).where(Voucher.id.in_(null_vouchers)))


def test_loans_ai_initiator_confirm_path(json_client: TestClient, api_engine) -> None:
    emp_role, _ = _create_scoped_role(
        api_engine,
        permissions={
            "employee_advance:read",
            "employee_advance:create",
            "employee_advance:submit",
            "approval:create",
        },
        data_scopes={"self"},
    )
    emp_id = _setup_user(api_engine, role=emp_role)
    # 无 WorkflowRule 时, AI 发起借款退回本人确认 (awaiting_initiator)
    _use_principal(json_client, emp_id, roles=frozenset({emp_role}), agent=True)
    resp = json_client.post(
        "/api/v1/expense/loans",
        headers={"Idempotency-Key": "ai-loan-c"},
        json={"amountMinor": 5000000, "currency": "CNY", "reason": "AI 起草借款"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["state"] == "awaiting_initiator"
    assert resp.json()["applied"] is False
    app_id = resp.json()["approvalId"]

    _use_principal(json_client, emp_id, roles=frozenset({emp_role}), agent=False)
    confirm_resp = json_client.post(
        f"/api/v1/approvals/{app_id}/initiator-confirm",
        json={"amountMinor": 5000000},
    )
    assert confirm_resp.status_code == 200, confirm_resp.text
    assert confirm_resp.json()["status"] == "initiator_confirmed"

    listed = json_client.get("/api/v1/expense/loans")
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["status"] == "approved"


def test_trips_create_24h_undo_submit_readonly_match_suggestion_and_match(
    json_client: TestClient, api_engine
) -> None:
    trip_role, _ = _create_scoped_role(
        api_engine,
        permissions={
            "travel_request:read",
            "travel_request:create",
            "travel_request:write",
            "travel_request:submit",
            "expense_claim:read",
            "agent_suggestion:create",
            "agent_suggestion:read",
            "approval:create",
        },
        data_scopes={"self"},
    )
    emp_id = _setup_user(api_engine, role=trip_role)
    other_emp_id = _setup_user(api_engine, role=trip_role)
    approver_id = _setup_user(api_engine, role=Role.ADMIN.value)
    _seed_workflow_rule(api_engine, approval_type="travelrequest", approver_id=approver_id)

    # 1. AI 创建差旅申请 (medium, 201) -> 注册 24h TravelRequest.cancel_draft 撤销
    _use_principal(json_client, emp_id, roles=frozenset({trip_role}), agent=True)
    create_1 = json_client.post(
        "/api/v1/expense/trips",
        headers={"Idempotency-Key": "trip-c1"},
        json={
            "department": "dept_ops",
            "destination": "深圳",
            "purpose": "拜访华南供应链",
            "startDate": "2026-05-10",
            "endDate": "2026-05-12",
            "budget": {"amountMinor": 30000000, "currency": "CNY"},
        },
    )
    assert create_1.status_code == 201, create_1.text
    trip1_body = create_1.json()
    assert trip1_body["status"] == "draft"
    assert trip1_body["undoAction"] == "TravelRequest.cancel_draft"
    trip1_id = trip1_body["id"]
    undo1_id = trip1_body["undoId"]
    assert undo1_id is not None

    with Session(api_engine) as sess:
        undo_row = sess.get(AgentUndo, UUID(undo1_id))
        assert undo_row is not None
        assert undo_row.undo_payload_json["reverseAction"] == "TravelRequest.cancel_draft"

    # 日期逆序返回 422
    bad_dates = json_client.post(
        "/api/v1/expense/trips",
        headers={"Idempotency-Key": "trip-bad-dates"},
        json={
            "destination": "上海",
            "startDate": "2026-05-15",
            "endDate": "2026-05-10",
            "budgetMinor": 10000000,
        },
    )
    assert bad_dates.status_code == 422

    # 24h 内真人撤销成功 -> 草稿删除
    _use_principal(json_client, emp_id, roles=frozenset({trip_role}))
    undo_ok = json_client.post(f"/api/v1/agent/suggestions/{undo1_id}/undo")
    assert undo_ok.status_code == 200, undo_ok.text
    assert undo_ok.json()["undone"] is True
    with Session(api_engine) as sess:
        assert sess.get(TravelRequest, UUID(trip1_id)) is None

    # 2. 创建第二条差旅申请测试过期撤销 (409) 及后续流程
    _use_principal(json_client, emp_id, roles=frozenset({trip_role}), agent=True)
    create_2 = json_client.post(
        "/api/v1/expense/trips",
        headers={"Idempotency-Key": "trip-c2"},
        json={
            "department": "dept_ops",
            "destination": "杭州",
            "purpose": "仓库盘点出差",
            "startOn": "2026-05-20",
            "endOn": "2026-05-22",
            "budgetMinor": 25000000,
            "currency": "CNY",
        },
    )
    assert create_2.status_code == 201, create_2.text
    trip2_id = create_2.json()["id"]
    undo2_id = create_2.json()["undoId"]

    # 模拟超过 24h 撤销期限 -> 409 UNDO_EXPIRED
    create_exp = json_client.post(
        "/api/v1/expense/trips",
        headers={"Idempotency-Key": "trip-c-exp"},
        json={"destination": "北京", "budgetMinor": 12000000},
    )
    assert create_exp.status_code == 201
    undo_exp_id = create_exp.json()["undoId"]
    with Session(api_engine) as sess, sess.begin():
        exp_row = sess.get(AgentUndo, UUID(undo_exp_id))
        assert exp_row is not None
        exp_row.deadline_at = datetime.now(UTC) - timedelta(minutes=1)
    _use_principal(json_client, emp_id, roles=frozenset({trip_role}))
    expired_resp = json_client.post(f"/api/v1/agent/suggestions/{undo_exp_id}/undo")
    assert expired_resp.status_code == 409
    assert expired_resp.json()["code"] == "UNDO_EXPIRED"

    # 3. 范围隔离: other_emp 看不到 emp 的差旅申请
    _use_principal(json_client, other_emp_id, roles=frozenset({trip_role}))
    other_trips = json_client.get("/api/v1/expense/trips")
    assert other_trips.status_code == 200
    assert other_trips.json()["total"] == 0

    # 4. 构造报销单候选, 调用 match_suggestion (low 风险, AI 可直调, 严格只读)
    with Session(api_engine) as sess, sess.begin():
        claim_match = _seed_claim(
            sess,
            employee_id=emp_id,
            department="dept_ops",
            total=Decimal("2200.0000"),
            currency="CNY",
            status="approved",
        )
        claim_other = _seed_claim(
            sess,
            employee_id=other_emp_id,
            department="dept_finance",
            total=Decimal("1000.0000"),
            currency="CNY",
            status="approved",
        )
        claim_match_id = str(claim_match.id)
        claim_other_id = str(claim_other.id)

    _use_principal(json_client, emp_id, roles=frozenset({trip_role}), agent=True)
    suggest_resp = json_client.post(
        f"/api/v1/expense/trips/{trip2_id}/match-suggestion",
        headers={"Idempotency-Key": "trip-suggest-1", "X-Request-ID": "req-trip-suggest"},
        json={"limit": 5},
    )
    assert suggest_resp.status_code == 200, suggest_resp.text
    suggest_body = suggest_resp.json()
    assert suggest_body["readOnly"] is True
    assert suggest_body["applied"] is True
    assert suggest_body["total"] == 1
    assert suggest_body["candidates"][0]["claimId"] == claim_match_id

    with Session(api_engine) as sess:
        trip_after_suggest = sess.get(TravelRequest, UUID(trip2_id))
        assert trip_after_suggest is not None
        assert trip_after_suggest.status == "draft"
        assert trip_after_suggest.matched_claim_id is None
        assert trip_after_suggest.suggestions_json == []
        assert trip_after_suggest.version == 1

    # draft 状态不可直接 match (409)
    early_match = json_client.post(
        f"/api/v1/expense/trips/{trip2_id}/match",
        headers={"Idempotency-Key": "trip-match-early"},
        json={"claimId": claim_match_id},
    )
    assert early_match.status_code == 409
    assert early_match.json()["code"] == "ILLEGAL_TRANSITION"

    # 5. submit 提交审批 (high -> pending -> 审批通过置 approved)
    sub_resp = json_client.post(
        f"/api/v1/expense/trips/{trip2_id}/submit",
        headers={"Idempotency-Key": "trip-sub-2"},
        json={"expectedVersion": 1, "comment": "提交出差审批"},
    )
    assert sub_resp.status_code == 200, sub_resp.text
    assert sub_resp.json()["state"] == "pending"
    sub_app_id = sub_resp.json()["approvalId"]

    # 待审期间不可撤销 (409)
    _use_principal(json_client, emp_id, roles=frozenset({trip_role}))
    undo_pending = json_client.post(f"/api/v1/agent/suggestions/{undo2_id}/undo")
    assert undo_pending.status_code == 409

    _use_principal(json_client, approver_id)
    dec_sub = json_client.post(
        f"/api/v1/approvals/{sub_app_id}/decide",
        json={"decision": "approve", "comment": "同意出差"},
    )
    assert dec_sub.status_code == 200, dec_sub.text

    with Session(api_engine) as sess:
        t2 = sess.get(TravelRequest, UUID(trip2_id))
        assert t2 is not None and t2.status == "approved" and t2.version == 2

    # 6. match 确认匹配 (high -> 他人报销单 422; 正常提交审批 -> 审批通过后写入 matched_claim_id)
    _use_principal(json_client, emp_id, roles=frozenset({trip_role}))
    bad_match = json_client.post(
        f"/api/v1/expense/trips/{trip2_id}/match",
        headers={"Idempotency-Key": "trip-match-bad"},
        json={"claimId": claim_other_id, "expectedVersion": 2},
    )
    assert bad_match.status_code == 422

    match_resp = json_client.post(
        f"/api/v1/expense/trips/{trip2_id}/match",
        headers={"Idempotency-Key": "trip-match-ok"},
        json={"claimId": claim_match_id, "expectedVersion": 2},
    )
    assert match_resp.status_code == 200, match_resp.text
    assert match_resp.json()["state"] == "pending"
    match_app_id = match_resp.json()["approvalId"]

    # 审批前 matched_claim_id 仍为空
    with Session(api_engine) as sess:
        t2 = sess.get(TravelRequest, UUID(trip2_id))
        assert t2 is not None and t2.matched_claim_id is None

    _use_principal(json_client, approver_id)
    dec_match = json_client.post(
        f"/api/v1/approvals/{match_app_id}/decide",
        json={"decision": "approve", "comment": "确认关联差旅报销"},
    )
    assert dec_match.status_code == 200, dec_match.text

    with Session(api_engine) as sess:
        t2 = sess.get(TravelRequest, UUID(trip2_id))
        assert t2 is not None
        assert str(t2.matched_claim_id) == claim_match_id
        assert t2.version == 3
        c_row = sess.get(ExpenseClaim, UUID(claim_match_id))
        assert c_row is not None and str(c_row.travel_request_id) == trip2_id


def test_budgets_scope_critical_update_http_idempotency_and_adjustments_approval(
    json_client: TestClient, api_engine
) -> None:
    fin_mgr_role, _ = _create_scoped_role(
        api_engine,
        permissions={"budget:read", "budget:write", "budget:submit", "approval:create"},
        data_scopes={"all"},
    )
    fin_mgr_id = _setup_user(api_engine, role=fin_mgr_role)

    self_role, _ = _create_scoped_role(
        api_engine,
        permissions={"budget:read"},
        data_scopes={"self"},
    )
    self_only_user_id = _setup_user(api_engine, role=self_role)

    dept_role, dept_role_id = _create_scoped_role(
        api_engine,
        permissions={"budget:read"},
        data_scopes={"department"},
    )
    dept_user_id = _setup_user(api_engine, role=dept_role)
    _grant_department_rule(
        api_engine, role_id=dept_role_id, entity="Budget", departments=["dept_mkt"]
    )
    approver_id = _setup_user(api_engine, role=Role.ADMIN.value)
    _seed_workflow_rule(api_engine, approval_type="budget", approver_id=approver_id)

    with Session(api_engine) as sess, sess.begin():
        b_mkt = _seed_budget(
            sess,
            department="dept_mkt",
            period="2026-04",
            amount=Decimal("5000.0000"),
            used=Decimal("1000.0000"),
            status="draft",
        )
        b_eng = _seed_budget(
            sess,
            department="dept_eng",
            period="2026-04",
            amount=Decimal("8000.0000"),
            used=Decimal("0.0000"),
            status="active",
        )
        b_mkt_id = str(b_mkt.id)
        b_eng_id = str(b_eng.id)

    # 1. self-only 用户对无 employee_id 的预算失败关闭 (列表 0, 详情 404)
    _use_principal(json_client, self_only_user_id, roles=frozenset({self_role}))
    assert json_client.get("/api/v1/budget/budgets").json()["total"] == 0
    assert json_client.get(f"/api/v1/budget/budgets/{b_mkt_id}").status_code == 404

    # 2. department 范围用户只看到 dept_mkt, 看不到 dept_eng (404)
    _use_principal(json_client, dept_user_id, roles=frozenset({dept_role}))
    dept_list = json_client.get("/api/v1/budget/budgets")
    assert dept_list.status_code == 200
    assert dept_list.json()["total"] == 1
    assert dept_list.json()["items"][0]["id"] == b_mkt_id
    assert json_client.get(f"/api/v1/budget/budgets/{b_eng_id}").status_code == 404

    # 3. Budget.update (critical, idempotency="http"): AI 403; 真人修改与 HTTP 幂等
    _use_principal(json_client, fin_mgr_id, roles=frozenset({fin_mgr_role}), agent=True)
    ai_patch = json_client.patch(
        f"/api/v1/budget/budgets/{b_mkt_id}",
        headers={"Idempotency-Key": "budget-patch-ai"},
        json={"amountMinor": 60000000, "status": "active", "expectedVersion": 1},
    )
    assert ai_patch.status_code == 403
    assert ai_patch.json()["code"] == "AI_AUTONOMY_CAPPED"

    _use_principal(json_client, fin_mgr_id, roles=frozenset({fin_mgr_role}))
    # 低于已占用金额 (used=1000 -> 500) 返回 422
    too_low = json_client.patch(
        f"/api/v1/budget/budgets/{b_mkt_id}",
        headers={"Idempotency-Key": "budget-patch-low"},
        json={"amountMinor": 5000000, "expectedVersion": 1},
    )
    assert too_low.status_code == 422

    patch_ok = json_client.patch(
        f"/api/v1/budget/budgets/{b_mkt_id}",
        headers={"Idempotency-Key": "budget-patch-ok1"},
        json={
            "amount": {"amountMinor": 60000000, "currency": "CNY"},
            "status": "active",
            "expectedVersion": 1,
        },
    )
    assert patch_ok.status_code == 200, patch_ok.text
    patch_body = patch_ok.json()
    assert patch_body["amount"] == {"amountMinor": 60000000, "currency": "CNY"}
    assert patch_body["remaining"] == {"amountMinor": 50000000, "currency": "CNY"}
    assert patch_body["status"] == "active"
    assert patch_body["version"] == 2

    # HTTP 幂等回放与冲突校验
    patch_replay = json_client.patch(
        f"/api/v1/budget/budgets/{b_mkt_id}",
        headers={"Idempotency-Key": "budget-patch-ok1"},
        json={
            "amount": {"amountMinor": 60000000, "currency": "CNY"},
            "status": "active",
            "expectedVersion": 1,
        },
    )
    assert patch_replay.status_code == 200
    assert patch_replay.json()["version"] == 2

    patch_conflict = json_client.patch(
        f"/api/v1/budget/budgets/{b_mkt_id}",
        headers={"Idempotency-Key": "budget-patch-ok1"},
        json={"amountMinor": 70000000, "expectedVersion": 2},
    )
    assert patch_conflict.status_code == 409
    assert patch_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 4. Budget.adjustments (high): 审批前严禁改 Budget.amount; 审批通过后生效并追加记录
    adj_resp = json_client.post(
        f"/api/v1/budget/budgets/{b_mkt_id}/adjustments",
        headers={"Idempotency-Key": "budget-adj-1", "X-Request-ID": "req-budget-adj1"},
        json={
            "deltaAmount": {"amountMinor": 15000000, "currency": "CNY"},
            "reason": "Q2 大促追加市场预算",
            "expectedVersion": 2,
        },
    )
    assert adj_resp.status_code == 200, adj_resp.text
    assert adj_resp.json()["state"] == "pending"
    assert adj_resp.json()["applied"] is False
    adj_app_id = adj_resp.json()["approvalId"]

    with Session(api_engine) as sess:
        b_pending = sess.get(Budget, UUID(b_mkt_id))
        assert b_pending is not None
        assert b_pending.amount == Decimal("6000.0000")
        assert b_pending.adjustments_json == []
        assert b_pending.version == 2

    _use_principal(json_client, approver_id)
    dec_adj = json_client.post(
        f"/api/v1/approvals/{adj_app_id}/decide",
        json={"decision": "approve", "comment": "同意追加 1500 预算"},
    )
    assert dec_adj.status_code == 200, dec_adj.text

    detail_after_adj = json_client.get(f"/api/v1/budget/budgets/{b_mkt_id}")
    assert detail_after_adj.status_code == 200
    detail_body = detail_after_adj.json()
    assert detail_body["amount"] == {"amountMinor": 75000000, "currency": "CNY"}
    assert detail_body["remaining"] == {"amountMinor": 65000000, "currency": "CNY"}
    assert detail_body["version"] == 3
    assert len(detail_body["adjustments"]) == 1
    assert detail_body["adjustments"][0]["delta"] == {"amountMinor": 15000000, "currency": "CNY"}
    assert detail_body["adjustments"][0]["reason"] == "Q2 大促追加市场预算"

    # 5. 全新 Session 核验 AuditLog, EntityVersion, EntityEvent 链路
    with Session(api_engine) as fresh:
        audits = list(fresh.scalars(select(AuditLog).where(AuditLog.target_type == "Budget")))
        assert len(audits) >= 2
        ev_versions = list(
            fresh.scalars(
                select(EntityVersion.version)
                .where(EntityVersion.entity_type == "Budget", EntityVersion.entity_id == b_mkt_id)
                .order_by(EntityVersion.version)
            )
        )
        assert ev_versions == [1, 2, 3]
        events = list(
            fresh.scalars(
                select(EntityEvent.event_type).where(
                    EntityEvent.entity_type == "Budget",
                    EntityEvent.entity_id == b_mkt_id,
                )
            )
        )
        assert "budget.updated" in events
        assert "budget.adjustments.done" in events
        assert "approval.decided" in events
