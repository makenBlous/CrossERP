"""P3-01-claims-policies 9 接口全链路测试: 报销与标准生命周期, 审批, 打款生凭证与门禁."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from crosserp.auth.roles import Role
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Approval,
    AuditLog,
    Budget,
    EntityVersion,
    ExpenseClaim,
    ExpensePolicy,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    UserRole,
    Voucher,
    VoucherLine,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal

_PASSWORD = "P3-exp-test-password-123"


def _seed_user(
    engine,
    *,
    roles: tuple[str, ...],
    extra_permissions: tuple[str, ...] = (),
) -> UUID:
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"p3exp-{uuid4().hex[:10]}",
            password=_PASSWORD,
        )
        now = datetime.now(UTC)
        for role_slug in roles:
            session.add(UserRole(user_id=user.id, role=role_slug, granted_at=now))
        for perm in extra_permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="p3 exp test grant",
                    data_scopes=[],
                    created_at=now,
                )
            )
        return user.id


def _use_principal(
    client: TestClient,
    user_id: UUID,
    *,
    roles: frozenset[str],
    agent: bool = False,
    agent_id: str = "p3-exp-agent",
) -> Principal:
    principal = Principal(
        user_id=user_id,
        roles=roles,
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id=agent_id if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="p3-exp-run" if agent else None,
    )
    client.app.dependency_overrides[get_principal] = lambda: principal
    return principal


def _seed_expense_workflow(engine) -> None:
    with Session(engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="expenseclaim",
                version=1,
                enabled=True,
                steps_json=[{"kind": "role", "role": Role.FINANCE.value}],
                updated_at=datetime.now(UTC),
            )
        )


def _seed_budget(
    engine,
    *,
    department: str = "dept_default",
    period: str = "2026-11",
    currency: str = "CNY",
    amount: Decimal = Decimal("1000.0000"),
    used: Decimal = Decimal("0.0000"),
    status: str = "active",
) -> UUID:
    now = datetime.now(UTC)
    budget_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            Budget(
                id=budget_id,
                department=department,
                period=period,
                currency=currency,
                amount=amount,
                used=used,
                status=status,
                adjustments_json=[],
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
    return budget_id


def _headers(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def _cleanup_null_store_vouchers(engine) -> None:
    """清理 store_id=None 测试凭证以配合 api_engine teardown downgrade_base."""
    with Session(engine) as session, session.begin():
        null_ids = list(session.scalars(select(Voucher.id).where(Voucher.store_id.is_(None))))
        if null_ids:
            session.execute(
                update(ExpenseClaim)
                .where(ExpenseClaim.voucher_id.in_(null_ids))
                .values(voucher_id=None)
            )
            session.execute(delete(VoucherLine).where(VoucherLine.voucher_id.in_(null_ids)))
            session.execute(delete(Voucher).where(Voucher.id.in_(null_ids)))


def test_openapi_contract_metadata_and_status_codes(json_client: TestClient) -> None:
    """校验 9 个接口已挂载且 x-crosserp 元数据与 OpenAPI 草案一致."""
    spec = json_client.app.openapi()
    paths = spec["paths"]
    expected = {
        ("/api/v1/expense/claims", "get"): (
            "ExpenseClaim",
            "ExpenseClaim.list",
            "expense_claim:read",
            "none",
        ),
        ("/api/v1/expense/claims", "post"): (
            "ExpenseClaim",
            "ExpenseClaim.create",
            "expense_claim:create",
            "high",
        ),
        ("/api/v1/expense/claims/{id}", "get"): (
            "ExpenseClaim",
            "ExpenseClaim.get",
            "expense_claim:read",
            "none",
        ),
        ("/api/v1/expense/claims/{id}", "patch"): (
            "ExpenseClaim",
            "ExpenseClaim.update",
            "expense_claim:write",
            "high",
        ),
        ("/api/v1/expense/claims/{id}/submit", "post"): (
            "ExpenseClaim",
            "ExpenseClaim.submit",
            "expense_claim:submit",
            "high",
        ),
        ("/api/v1/expense/claims/{id}/pay", "post"): (
            "ExpenseClaim",
            "ExpenseClaim.pay",
            "payment_entry:submit",
            "critical",
        ),
        ("/api/v1/expense/policies", "get"): (
            "ExpensePolicy",
            "ExpensePolicy.list",
            "expense_claim_type:read",
            "none",
        ),
        ("/api/v1/expense/policies", "post"): (
            "ExpensePolicy",
            "ExpensePolicy.create",
            "expense_claim_type:write",
            "critical",
        ),
        ("/api/v1/expense/policies/{id}", "patch"): (
            "ExpensePolicy",
            "ExpensePolicy.update",
            "expense_claim_type:write",
            "critical",
        ),
    }
    for (path, method), (entity, action, perm, risk) in expected.items():
        assert path in paths, f"缺少路径 {path}"
        op = paths[path][method]
        meta = op["x-crosserp"]
        assert meta["entity"] == entity
        assert meta["action"] == action
        assert meta["permission"] == perm
        assert meta["riskTier"] == risk
    assert "201" in paths["/api/v1/expense/claims"]["post"]["responses"]
    assert "201" in paths["/api/v1/expense/policies"]["post"]["responses"]


def test_expense_policy_crud_ai_block_optimistic_lock_and_http_idempotency(
    json_client: TestClient, api_engine
) -> None:
    """验证费用标准查询/新建(201)/修改、AI 拦截 403、乐观锁 409、HTTP 幂等与权限隔离."""
    owner_id = _seed_user(api_engine, roles=("owner_manager",))
    owner2_id = _seed_user(api_engine, roles=("owner_manager",))
    emp_id = _seed_user(api_engine, roles=("employee",))

    # 1. 无 expense_claim_type 权限的员工不可访问费用标准 -> 404
    _use_principal(json_client, emp_id, roles=frozenset({"employee"}))
    assert json_client.get("/api/v1/expense/policies").status_code == 404

    # 2. AI 调用 critical 动作 ExpensePolicy.create / ExpensePolicy.update -> 403
    _use_principal(json_client, owner_id, roles=frozenset({"owner_manager"}), agent=True)
    ai_create = json_client.post(
        "/api/v1/expense/policies",
        json={
            "code": "HOTEL-STD",
            "name": "住宿标准",
            "category": "hotel",
            "currency": "CNY",
            "capAmount": {"amountMinor": 500_0000, "currency": "CNY"},
            "rules": {"maxNights": 7},
        },
        headers=_headers("pol-ai-create"),
    )
    assert ai_create.status_code == 403
    assert ai_create.json()["code"] == "AI_AUTONOMY_CAPPED"

    # 3. 真人 owner_manager 新建费用标准 -> 201 + 幂等回放
    _use_principal(json_client, owner_id, roles=frozenset({"owner_manager"}))
    create_payload = {
        "code": "MEAL-STD",
        "name": "日常餐补标准",
        "category": "meal",
        "currency": "CNY",
        "capAmount": {"amountMinor": 100_0000, "currency": "CNY"},
        "rules": {"perDayMinor": 100_0000},
        "active": True,
    }
    created = json_client.post(
        "/api/v1/expense/policies",
        json=create_payload,
        headers=_headers("pol-create-1"),
    )
    assert created.status_code == 201, created.text
    created_body = created.json()
    policy_id = created_body["id"]
    assert created_body["code"] == "MEAL-STD"
    assert created_body["version"] == 1
    assert created_body["capAmount"] == {"amountMinor": 100_0000, "currency": "CNY"}

    replay = json_client.post(
        "/api/v1/expense/policies",
        json=create_payload,
        headers=_headers("pol-create-1"),
    )
    assert replay.status_code == 201
    assert replay.json() == created_body

    # 重复 code -> 422
    dup_code = json_client.post(
        "/api/v1/expense/policies",
        json=create_payload,
        headers=_headers("pol-create-dup"),
    )
    assert dup_code.status_code == 422

    # 4. AI 调用 PATCH /expense/policies/{id} -> 403
    _use_principal(json_client, owner_id, roles=frozenset({"owner_manager"}), agent=True)
    ai_patch = json_client.patch(
        f"/api/v1/expense/policies/{policy_id}",
        json={"name": "AI改标准", "expectedVersion": 1},
        headers=_headers("pol-ai-patch"),
    )
    assert ai_patch.status_code == 403
    assert ai_patch.json()["code"] == "AI_AUTONOMY_CAPPED"

    # 5. 真人 PATCH: 乐观锁冲突 409 -> 正常修改 + HTTP 幂等重放 + 同键不同体冲突 + 跨人隔离
    _use_principal(json_client, owner_id, roles=frozenset({"owner_manager"}))
    ver_err = json_client.patch(
        f"/api/v1/expense/policies/{policy_id}",
        json={"name": "旧版本修改", "expectedVersion": 99},
        headers=_headers("pol-patch-err"),
    )
    assert ver_err.status_code == 409
    assert ver_err.json()["code"] == "CONFLICT_VERSION"

    patch_payload = {
        "name": "日常餐补标准V2",
        "capAmount": {"amountMinor": 150_0000, "currency": "CNY"},
        "expectedVersion": 1,
    }
    patched = json_client.patch(
        f"/api/v1/expense/policies/{policy_id}",
        json=patch_payload,
        headers=_headers("pol-patch-ok"),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["capAmount"]["amountMinor"] == 150_0000

    # HTTP 幂等重放 (同身份同键同体 -> 200 返回相同响应)
    patch_replay = json_client.patch(
        f"/api/v1/expense/policies/{policy_id}",
        json=patch_payload,
        headers=_headers("pol-patch-ok"),
    )
    assert patch_replay.status_code == 200
    assert patch_replay.json() == patched.json()

    # HTTP 幂等冲突 (同身份同键不同体 -> 409 IDEMPOTENCY_CONFLICT)
    patch_conflict = json_client.patch(
        f"/api/v1/expense/policies/{policy_id}",
        json={"name": "改名冲突", "expectedVersion": 2},
        headers=_headers("pol-patch-ok"),
    )
    assert patch_conflict.status_code == 409
    assert patch_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 另一位真人用同一 Idempotency-Key 独立执行, 不命中前人缓存 (版本冲突 -> 409)
    _use_principal(json_client, owner2_id, roles=frozenset({"owner_manager"}))
    other_replay = json_client.patch(
        f"/api/v1/expense/policies/{policy_id}",
        json=patch_payload,
        headers=_headers("pol-patch-ok"),
    )
    assert other_replay.status_code == 409
    assert other_replay.json()["code"] == "CONFLICT_VERSION"

    # 6. GET /expense/policies 列表 + q + sort + 非法 sort 422
    _use_principal(json_client, owner_id, roles=frozenset({"owner_manager"}))
    listed = json_client.get(
        "/api/v1/expense/policies",
        params={"q": "MEAL", "sort": "-version"},
    )
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["name"] == "日常餐补标准V2"

    bad_sort = json_client.get("/api/v1/expense/policies", params={"sort": "unknown"})
    assert bad_sort.status_code == 422

    # 7. 新 Session 持久化与审计可追溯
    with Session(api_engine) as fresh:
        row = fresh.get(ExpensePolicy, UUID(policy_id))
        assert row is not None
        assert row.version == 2
        assert row.cap_amount == Decimal("150.0000")
        audits = list(
            fresh.scalars(
                select(AuditLog)
                .where(AuditLog.entity_type == "ExpensePolicy")
                .order_by(AuditLog.seq.asc())
            )
        )
        assert [a.action for a in audits] == ["ExpensePolicy.create", "ExpensePolicy.update"]
        versions = list(
            fresh.scalars(
                select(EntityVersion)
                .where(
                    EntityVersion.entity_type == "ExpensePolicy",
                    EntityVersion.entity_id == policy_id,
                )
                .order_by(EntityVersion.version.asc())
            )
        )
        assert [v.version for v in versions] == [1, 2]


def test_claim_lifecycle_policy_cap_approval_budget_and_pay_voucher(
    json_client: TestClient, api_engine
) -> None:
    """验证报销单创建(201)、超标准拦截、驳回再改、单级审批(无金额门槛+职责分离)、预算累加与出纳打款生凭证."""
    _seed_expense_workflow(api_engine)
    owner_id = _seed_user(api_engine, roles=("owner_manager",))
    emp_id = _seed_user(
        api_engine,
        roles=("employee",),
        extra_permissions=("expense_claim:submit",),
    )
    # 同时具 finance 角色的提交人, 用于验证职责分离(不可自批)
    emp_fin_id = _seed_user(
        api_engine,
        roles=("employee", Role.FINANCE.value),
        extra_permissions=("expense_claim:submit", "approval:approve"),
    )
    approver_id = _seed_user(
        api_engine,
        roles=(Role.FINANCE.value,),
        extra_permissions=("approval:approve", "expense_claim:read"),
    )
    cashier_id = _seed_user(api_engine, roles=("cashier",))
    budget_id = _seed_budget(
        api_engine,
        department="dept_default",
        amount=Decimal("500.0000"),
        used=Decimal("100.0000"),
    )

    # 1. 创建激活费用标准: 差旅上限 200 元
    _use_principal(json_client, owner_id, roles=frozenset({"owner_manager"}))
    pol_resp = json_client.post(
        "/api/v1/expense/policies",
        json={
            "code": "TRIP-200",
            "name": "出差补贴上限",
            "category": "travel",
            "currency": "CNY",
            "capAmount": {"amountMinor": 200_0000, "currency": "CNY"},
            "active": True,
        },
        headers=_headers("life-pol-1"),
    )
    assert pol_resp.status_code == 201
    policy_id = pol_resp.json()["id"]

    # 2. 员工超标准新建(250 > 200)且无 overCapReason -> 422
    _use_principal(json_client, emp_id, roles=frozenset({"employee"}))
    over_cap = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_default",
            "currency": "CNY",
            "policyId": policy_id,
            "budgetId": str(budget_id),
            "lines": [
                {
                    "category": "travel",
                    "description": "高铁票",
                    "amount": {"amountMinor": 250_0000, "currency": "CNY"},
                }
            ],
        },
        headers=_headers("life-over-1"),
    )
    assert over_cap.status_code == 422
    assert over_cap.json()["details"]["rule"] == "EXPENSE_POLICY_CAP_EXCEEDED"

    # 3. 附带 overCapReason 创建成功 -> 201, 并检查列表必填字段
    claim_resp = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_default",
            "currency": "CNY",
            "policyId": policy_id,
            "budgetId": str(budget_id),
            "overCapReason": "旺季高铁无二等座",
            "attachments": [{"fileId": "file-invoice-001", "name": "invoice.pdf"}],
            "lines": [
                {
                    "category": "travel",
                    "description": "高铁票",
                    "amount": {"amountMinor": 250_0000, "currency": "CNY"},
                }
            ],
        },
        headers=_headers("life-create-ok"),
    )
    assert claim_resp.status_code == 201, claim_resp.text
    claim_body = claim_resp.json()
    claim_id = claim_body["id"]
    assert claim_body["status"] == "draft"
    assert claim_body["version"] == 1
    assert claim_body["total"] == {"amountMinor": 250_0000, "currency": "CNY"}

    listed = json_client.get("/api/v1/expense/claims")
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    item = listed.json()["items"][0]
    for required_key in (
        "id",
        "employeeId",
        "status",
        "total",
        "lines",
        "attachments",
        "origin",
        "department",
        "claimNo",
        "version",
        "createdAt",
        "updatedAt",
    ):
        assert required_key in item, f"列表项缺少字段 {required_key}"
    assert item["total"] == {"amountMinor": 250_0000, "currency": "CNY"}

    # 未审批禁止打款 -> 409 ILLEGAL_TRANSITION
    _use_principal(json_client, owner_id, roles=frozenset({"owner_manager"}))
    pay_early = json_client.post(
        f"/api/v1/expense/claims/{claim_id}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11"},
        headers=_headers("life-pay-early"),
    )
    assert pay_early.status_code == 409
    assert pay_early.json()["code"] == "ILLEGAL_TRANSITION"

    # 4. PATCH 乐观锁 + HTTP 幂等
    _use_principal(json_client, emp_id, roles=frozenset({"employee"}))
    patch_bad_ver = json_client.patch(
        f"/api/v1/expense/claims/{claim_id}",
        json={"expectedVersion": 9, "overCapReason": "错误版本"},
        headers=_headers("life-patch-badver"),
    )
    assert patch_bad_ver.status_code == 409
    assert patch_bad_ver.json()["code"] == "CONFLICT_VERSION"

    patch_ok_body = {
        "expectedVersion": 1,
        "lines": [
            {
                "category": "travel",
                "description": "改签后高铁票",
                "amount": {"amountMinor": 180_0000, "currency": "CNY"},
            }
        ],
        "overCapReason": None,
    }
    patch_ok = json_client.patch(
        f"/api/v1/expense/claims/{claim_id}",
        json=patch_ok_body,
        headers=_headers("life-patch-ok"),
    )
    assert patch_ok.status_code == 200, patch_ok.text
    assert patch_ok.json()["version"] == 2
    assert patch_ok.json()["total"]["amountMinor"] == 180_0000

    patch_replay = json_client.patch(
        f"/api/v1/expense/claims/{claim_id}",
        json=patch_ok_body,
        headers=_headers("life-patch-ok"),
    )
    assert patch_replay.status_code == 200
    assert patch_replay.json() == patch_ok.json()

    # 5. 提交审批 -> pending -> 审批中禁止修改 -> 驳回 -> rejected -> 修改回到 draft
    sub1 = json_client.post(
        f"/api/v1/expense/claims/{claim_id}/submit",
        json={"expectedVersion": 2, "comment": "请审批"},
        headers=_headers("life-sub-1"),
    )
    assert sub1.status_code == 200, sub1.text
    assert sub1.json()["applied"] is False
    assert sub1.json()["state"] == "pending"
    app1_id = sub1.json()["approvalId"]

    detail_pending = json_client.get(f"/api/v1/expense/claims/{claim_id}")
    assert detail_pending.status_code == 200
    assert detail_pending.json()["status"] == "pending"
    assert json_client.get("/api/v1/expense/claims", params={"q": "pending"}).json()["total"] == 1

    patch_while_pending = json_client.patch(
        f"/api/v1/expense/claims/{claim_id}",
        json={"expectedVersion": 2, "overCapReason": "待审偷改"},
        headers=_headers("life-patch-pending"),
    )
    assert patch_while_pending.status_code == 409
    assert patch_while_pending.json()["code"] == "ILLEGAL_TRANSITION"

    # 审批人驳回
    _use_principal(json_client, approver_id, roles=frozenset({Role.FINANCE.value}))
    rej = json_client.post(
        f"/api/v1/approvals/{app1_id}/decide",
        json={"decision": "reject", "comment": "金额补充说明"},
        headers=_headers("life-rej-1"),
    )
    assert rej.status_code == 200, rej.text
    assert rej.json()["status"] == "rejected"

    _use_principal(json_client, emp_id, roles=frozenset({"employee"}))
    assert json_client.get(f"/api/v1/expense/claims/{claim_id}").json()["status"] == "rejected"

    # rejected 后修改回到 draft
    revise = json_client.patch(
        f"/api/v1/expense/claims/{claim_id}",
        json={
            "expectedVersion": 2,
            "lines": [
                {
                    "category": "travel",
                    "description": "补充行程后高铁票",
                    "amount": {"amountMinor": 150_0000, "currency": "CNY"},
                }
            ],
        },
        headers=_headers("life-revise-1"),
    )
    assert revise.status_code == 200, revise.text
    assert revise.json()["status"] == "draft"
    assert revise.json()["version"] == 3

    # 6. 再次提交并单级审批通过 -> status=approved 且 Budget.used 从 100 -> 250
    sub2 = json_client.post(
        f"/api/v1/expense/claims/{claim_id}/submit",
        json={"expectedVersion": 3, "comment": "二审提交"},
        headers=_headers("life-sub-2"),
    )
    assert sub2.status_code == 200
    app2_id = sub2.json()["approvalId"]

    _use_principal(json_client, approver_id, roles=frozenset({Role.FINANCE.value}))
    app_ok = json_client.post(
        f"/api/v1/approvals/{app2_id}/decide",
        json={"decision": "approve", "comment": "同意报销"},
        headers=_headers("life-app-2"),
    )
    assert app_ok.status_code == 200, app_ok.text
    assert app_ok.json()["status"] == "approved"

    with Session(api_engine) as fresh:
        claim_row = fresh.get(ExpenseClaim, UUID(claim_id))
        assert claim_row is not None
        assert claim_row.status == "approved"
        assert claim_row.version == 4
        budget_row = fresh.get(Budget, budget_id)
        assert budget_row is not None
        assert budget_row.used == Decimal("250.0000")

    # 7. 验证职责分离(具有 finance 角色的提交人不可自批) + 单级不设金额门槛(超大额 3000 也可单级批)
    large_budget_id = _seed_budget(
        api_engine,
        department="dept_vip",
        amount=Decimal("5000.0000"),
        used=Decimal("0.0000"),
    )
    _use_principal(json_client, emp_fin_id, roles=frozenset({"employee", Role.FINANCE.value}))
    big_claim = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_vip",
            "currency": "CNY",
            "budgetId": str(large_budget_id),
            "lines": [
                {
                    "category": "equipment",
                    "description": "大额设备采购报销",
                    "amount": {"amountMinor": 3000_0000, "currency": "CNY"},
                }
            ],
        },
        headers=_headers("life-big-create"),
    )
    assert big_claim.status_code == 201
    big_id = big_claim.json()["id"]
    big_sub = json_client.post(
        f"/api/v1/expense/claims/{big_id}/submit",
        json={"expectedVersion": 1},
        headers=_headers("life-big-sub"),
    )
    assert big_sub.status_code == 200
    big_app_id = big_sub.json()["approvalId"]

    # 提交人自批 -> 404 FORBIDDEN (平台隐藏越权详情)
    self_decide = json_client.post(
        f"/api/v1/approvals/{big_app_id}/decide",
        json={"decision": "approve", "comment": "自批"},
        headers=_headers("life-big-self"),
    )
    assert self_decide.status_code == 404
    assert self_decide.json()["code"] == "FORBIDDEN"

    # 另一位 finance 审批人一次批准大额单(无金额门槛) -> approved
    _use_principal(json_client, approver_id, roles=frozenset({Role.FINANCE.value}))
    big_ok = json_client.post(
        f"/api/v1/approvals/{big_app_id}/decide",
        json={"decision": "approve", "comment": "大额单级批准"},
        headers=_headers("life-big-approve"),
    )
    assert big_ok.status_code == 200
    with Session(api_engine) as fresh:
        big_row = fresh.get(ExpenseClaim, UUID(big_id))
        assert big_row is not None
        assert big_row.status == "approved"

    # 8. 超预算提交拦截 422 (剩余可用 500 - 250 = 250, 提交 300 报 422)
    _use_principal(json_client, emp_id, roles=frozenset({"employee"}))
    over_budget_claim = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_default",
            "currency": "CNY",
            "budgetId": str(budget_id),
            "lines": [
                {
                    "category": "office",
                    "description": "超预算采购",
                    "amount": {"amountMinor": 300_0000, "currency": "CNY"},
                }
            ],
        },
        headers=_headers("life-over-budget-c"),
    )
    assert over_budget_claim.status_code == 201
    over_budget_sub = json_client.post(
        f"/api/v1/expense/claims/{over_budget_claim.json()['id']}/submit",
        json={"expectedVersion": 1},
        headers=_headers("life-over-budget-s"),
    )
    assert over_budget_sub.status_code == 422
    assert over_budget_sub.json()["details"]["rule"] == "BUDGET_EXCEEDED"

    # 9. 出纳打款 -> 生成借管理费用(6602)/贷银行存款(1002)平衡凭证草稿 + AI 403
    _use_principal(json_client, cashier_id, roles=frozenset({"cashier"}), agent=True)
    ai_pay = json_client.post(
        f"/api/v1/expense/claims/{claim_id}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11"},
        headers=_headers("life-pay-ai"),
    )
    assert ai_pay.status_code == 403
    assert ai_pay.json()["code"] == "AI_AUTONOMY_CAPPED"

    _use_principal(json_client, cashier_id, roles=frozenset({"cashier"}))
    paid = json_client.post(
        f"/api/v1/expense/claims/{claim_id}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11", "expectedVersion": 4},
        headers=_headers("life-pay-ok"),
    )
    assert paid.status_code == 200, paid.text
    paid_body = paid.json()
    assert paid_body["status"] == "paid"
    assert paid_body["paymentAccount"] == "CMB-001"
    voucher_id = paid_body["voucherId"]
    assert voucher_id is not None

    # 幂等重放不重复生成凭证
    paid_replay = json_client.post(
        f"/api/v1/expense/claims/{claim_id}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11", "expectedVersion": 4},
        headers=_headers("life-pay-ok"),
    )
    assert paid_replay.status_code == 200
    assert paid_replay.json() == paid_body

    # 已打款不可重复打款 -> 409 ILLEGAL_TRANSITION
    paid_again = json_client.post(
        f"/api/v1/expense/claims/{claim_id}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11", "expectedVersion": 5},
        headers=_headers("life-pay-again"),
    )
    assert paid_again.status_code == 409
    assert paid_again.json()["code"] == "ILLEGAL_TRANSITION"

    # 新 Session 校验凭证草稿借贷平衡及追溯关系 + 审计链
    with Session(api_engine) as fresh:
        claim_row = fresh.get(ExpenseClaim, UUID(claim_id))
        assert claim_row is not None
        assert claim_row.status == "paid"
        assert str(claim_row.paid_by) == str(cashier_id)
        voucher = fresh.get(Voucher, UUID(voucher_id))
        assert voucher is not None
        assert voucher.state == "draft"
        assert voucher.source_type == "expense_claim_pay"
        assert voucher.source_id == claim_id
        assert voucher.total_debit == Decimal("150.0000")
        assert voucher.total_credit == Decimal("150.0000")
        vlines = list(
            fresh.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == voucher.id)
                .order_by(VoucherLine.line_no.asc())
            )
        )
        assert len(vlines) == 2
        assert (vlines[0].account_key, vlines[0].account_code, vlines[0].debit) == (
            "admin_expense",
            "6602",
            Decimal("150.0000"),
        )
        assert (vlines[1].account_key, vlines[1].account_code, vlines[1].credit) == (
            "bank_deposit",
            "1002",
            Decimal("150.0000"),
        )
        pay_audit = fresh.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "ExpenseClaim",
                AuditLog.action == "ExpenseClaim.pay",
            )
        )
        assert pay_audit is not None
        assert to_amount_minor(claim_row.total) == 150_0000
    _cleanup_null_store_vouchers(api_engine)


def test_expense_claim_scope_isolation_and_ai_draft_guard(
    json_client: TestClient, api_engine
) -> None:
    """验证个人/部门/全部/打款账户数据范围隔离、未实现维度失败关闭及 AI 高风险待确认不直写库."""
    owner_id = _seed_user(api_engine, roles=("owner_manager",))
    dept_mgr_id = _seed_user(
        api_engine,
        roles=("department_manager",),
        extra_permissions=("expense_claim:write", "expense_claim:submit"),
    )
    emp_a_id = _seed_user(
        api_engine,
        roles=("employee",),
        extra_permissions=("expense_claim:submit", "approval:create"),
    )
    emp_b_id = _seed_user(api_engine, roles=("employee",))
    cashier_id = _seed_user(api_engine, roles=("cashier",))
    hr_id = _seed_user(
        api_engine,
        roles=("hr_admin",),
        extra_permissions=("expense_claim:read", "expense_claim:write"),
    )

    # 给 department_manager 限定 dept_alpha 部门范围, 给 cashier 限定 paymentAccount=["CMB-ALPHA"]
    with Session(api_engine) as session, session.begin():
        dept_role = session.scalar(select(IamRole).where(IamRole.slug == "department_manager"))
        cashier_role = session.scalar(select(IamRole).where(IamRole.slug == "cashier"))
        assert dept_role is not None
        assert cashier_role is not None
        now = datetime.now(UTC)
        session.add(
            IamDataScopeRule(
                name="dept-alpha-only",
                entity="ExpenseClaim",
                role_id=dept_role.id,
                scope_type="department",
                values=["dept_alpha"],
                updated_at=now,
            )
        )
        session.add(
            IamDataScopeRule(
                name="cashier-cmb-alpha",
                entity="ExpenseClaim",
                role_id=cashier_role.id,
                scope_type="paymentAccount",
                values=["CMB-ALPHA"],
                updated_at=now,
            )
        )

    # 员工 A 在 dept_alpha 建单; 员工 B 在 dept_beta 建单
    _use_principal(json_client, emp_a_id, roles=frozenset({"employee"}))
    claim_a_resp = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_alpha",
            "currency": "CNY",
            "lines": [
                {"category": "office", "amount": {"amountMinor": 50_0000, "currency": "CNY"}}
            ],
        },
        headers=_headers("scope-a-1"),
    )
    assert claim_a_resp.status_code == 201
    claim_a_id = claim_a_resp.json()["id"]

    # 员工 A 为员工 B 建单 -> 403 DATA_SCOPE_DENIED
    cross_create = json_client.post(
        "/api/v1/expense/claims",
        json={
            "employeeId": str(emp_b_id),
            "department": "dept_alpha",
            "currency": "CNY",
            "lines": [
                {"category": "office", "amount": {"amountMinor": 50_0000, "currency": "CNY"}}
            ],
        },
        headers=_headers("scope-a-cross"),
    )
    assert cross_create.status_code == 403
    assert cross_create.json()["code"] == "DATA_SCOPE_DENIED"

    _use_principal(json_client, emp_b_id, roles=frozenset({"employee"}))
    claim_b_resp = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_beta",
            "currency": "CNY",
            "lines": [
                {"category": "office", "amount": {"amountMinor": 80_0000, "currency": "CNY"}}
            ],
        },
        headers=_headers("scope-b-1"),
    )
    assert claim_b_resp.status_code == 201
    claim_b_id = claim_b_resp.json()["id"]

    # 1. self 范围隔离: 员工 A 看不到员工 B(404), 也不能改员工 B(403)
    _use_principal(json_client, emp_a_id, roles=frozenset({"employee"}))
    list_a = json_client.get("/api/v1/expense/claims").json()
    assert [row["id"] for row in list_a["items"]] == [claim_a_id]
    assert json_client.get(f"/api/v1/expense/claims/{claim_b_id}").status_code == 404
    patch_b_by_a = json_client.patch(
        f"/api/v1/expense/claims/{claim_b_id}",
        json={"expectedVersion": 1, "department": "dept_alpha"},
        headers=_headers("scope-a-patch-b"),
    )
    assert patch_b_by_a.status_code == 403
    assert patch_b_by_a.json()["code"] == "DATA_SCOPE_DENIED"

    # 2. department 范围隔离: dept_manager 只见 dept_alpha (claim_a), 不见 dept_beta (404/403)
    _use_principal(json_client, dept_mgr_id, roles=frozenset({"department_manager"}))
    list_dept = json_client.get("/api/v1/expense/claims").json()
    assert [row["id"] for row in list_dept["items"]] == [claim_a_id]
    assert json_client.get(f"/api/v1/expense/claims/{claim_a_id}").status_code == 200
    assert json_client.get(f"/api/v1/expense/claims/{claim_b_id}").status_code == 404
    patch_b_by_dept = json_client.patch(
        f"/api/v1/expense/claims/{claim_b_id}",
        json={"expectedVersion": 1, "department": "dept_alpha"},
        headers=_headers("scope-dept-patch-b"),
    )
    assert patch_b_by_dept.status_code == 403
    assert patch_b_by_dept.json()["code"] == "DATA_SCOPE_DENIED"

    # 3. hr_admin (employees 维度) 失败关闭: 列表空, 详情 404, 写 403
    _use_principal(json_client, hr_id, roles=frozenset({"hr_admin"}))
    assert json_client.get("/api/v1/expense/claims").json()["total"] == 0
    assert json_client.get(f"/api/v1/expense/claims/{claim_a_id}").status_code == 404
    assert (
        json_client.patch(
            f"/api/v1/expense/claims/{claim_a_id}",
            json={"expectedVersion": 1, "department": "dept_alpha"},
            headers=_headers("scope-hr-patch"),
        ).status_code
        == 403
    )

    # 4. all 范围 (owner_manager) 全部可见
    _use_principal(json_client, owner_id, roles=frozenset({"owner_manager"}))
    list_all = json_client.get("/api/v1/expense/claims").json()
    assert {row["id"] for row in list_all["items"]} == {claim_a_id, claim_b_id}

    # 5. AI 调用 high 风险 create / update / submit 均仅待确认(applied=False), 不直接写库生效
    _use_principal(json_client, emp_a_id, roles=frozenset({"employee"}), agent=True)
    ai_create = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_alpha",
            "currency": "CNY",
            "lines": [
                {"category": "office", "amount": {"amountMinor": 30_0000, "currency": "CNY"}}
            ],
        },
        headers=_headers("scope-ai-create"),
    )
    assert ai_create.status_code == 201
    assert ai_create.json()["applied"] is False

    ai_patch = json_client.patch(
        f"/api/v1/expense/claims/{claim_a_id}",
        json={"expectedVersion": 1, "department": "dept_gamma"},
        headers=_headers("scope-ai-patch"),
    )
    assert ai_patch.status_code == 200
    assert ai_patch.json()["applied"] is False

    ai_sub = json_client.post(
        f"/api/v1/expense/claims/{claim_a_id}/submit",
        json={"expectedVersion": 1},
        headers=_headers("scope-ai-sub"),
    )
    assert ai_sub.status_code == 200
    assert ai_sub.json()["applied"] is False
    assert ai_sub.json()["state"] == "awaiting_initiator"

    # 确认数据库中 claim_a 尚未直接变为 approved, 且 AI 未新建第 3 条报销单
    with Session(api_engine) as fresh:
        assert fresh.scalar(select(func.count(ExpenseClaim.id))) == 2
        row_a = fresh.get(ExpenseClaim, UUID(claim_a_id))
        assert row_a is not None
        assert row_a.status == "draft"
        assert row_a.department == "dept_alpha"

    # 6. 真人确认 AI 提交的 approval -> 生效成为 approved; cashier 仅能按 paymentAccount 白名单打款
    _use_principal(json_client, emp_a_id, roles=frozenset({"employee"}))
    confirm_resp = json_client.post(
        f"/api/v1/approvals/{ai_sub.json()['approvalId']}/initiator-confirm",
        json={"confirmed": True},
        headers=_headers("scope-ai-confirm"),
    )
    assert confirm_resp.status_code == 200, confirm_resp.text

    with Session(api_engine) as fresh:
        row_a = fresh.get(ExpenseClaim, UUID(claim_a_id))
        assert row_a is not None
        assert row_a.status == "approved"
        pending_check = fresh.get(Approval, UUID(ai_sub.json()["approvalId"]))
        assert pending_check is not None
        assert pending_check.state == "initiator_confirmed"

    # cashier 无 expense_claim:read 不可读报销单(404), 但允许按白名单打款
    _use_principal(json_client, cashier_id, roles=frozenset({"cashier"}))
    assert json_client.get("/api/v1/expense/claims").status_code == 404
    assert json_client.get(f"/api/v1/expense/claims/{claim_a_id}").status_code == 404
    bad_acct_pay = json_client.post(
        f"/api/v1/expense/claims/{claim_a_id}/pay",
        json={"paymentAccount": "CMB-OTHER", "period": "2026-11"},
        headers=_headers("scope-cashier-deny"),
    )
    assert bad_acct_pay.status_code == 403
    assert bad_acct_pay.json()["code"] == "DATA_SCOPE_DENIED"

    ok_acct_pay = json_client.post(
        f"/api/v1/expense/claims/{claim_a_id}/pay",
        json={"paymentAccount": "CMB-ALPHA", "period": "2026-11"},
        headers=_headers("scope-cashier-ok"),
    )
    assert ok_acct_pay.status_code == 200, ok_acct_pay.text
    assert ok_acct_pay.json()["status"] == "paid"
    assert ok_acct_pay.json()["paymentAccount"] == "CMB-ALPHA"
    _cleanup_null_store_vouchers(api_engine)
