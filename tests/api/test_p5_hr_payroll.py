"""Stage 10 窗口 1 (`S10-1` / `P5-01a`) HR & Payroll 24 接口完整集成测试."""

# ruff: noqa: RUF003

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import yaml  # type: ignore[import-untyped]
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.hr_payroll import (
    get_hr_attendance_route,
    get_hr_departments_route,
    get_hr_employee_by_id_route,
    get_hr_employees_route,
    get_hr_leave_requests_route,
    get_hr_payroll_rules_route,
    get_hr_payroll_run_by_id_route,
    get_hr_payroll_runs_route,
    get_hr_payslips_mine_route,
    get_hr_tax_deductions_route,
    patch_hr_employee_by_id_route,
    post_hr_attendance_imports_route,
    post_hr_department_deactivate_route,
    post_hr_departments_route,
    post_hr_employee_status_route,
    post_hr_employees_route,
    post_hr_leave_requests_route,
    post_hr_payroll_rule_verify_route,
    post_hr_payroll_rules_route,
    post_hr_payroll_run_publish_route,
    post_hr_payroll_run_review_route,
    post_hr_payroll_run_submit_route,
    post_hr_payroll_runs_calculate_route,
    post_hr_tax_deductions_route,
)
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    Approval,
    AppUser,
    AuditLog,
    Delegation,
    HrAttendanceRecord,
    HrEmployee,
    HrLeaveRequest,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    ImBinding,
    ImportBatch,
    OfficeAsset,
    RawRow,
    UserRole,
    UserSession,
    Voucher,
    VoucherLine,
    WorkflowRule,
)
from crosserp.platform.principal import ActorType, Principal, get_principal

_TEST_PASSWORD = "Hr-payroll-test-password-123"


def _app(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _setup_user(
    engine: Any,
    *,
    roles: tuple[str, ...],
    extra_permissions: tuple[str, ...] = (),
) -> UUID:
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        user = create_user(
            session,
            username=f"p5hr-{uuid4().hex[:10]}",
            password=_TEST_PASSWORD,
        )
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for perm in extra_permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="p5 hr test grant",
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
    represented_permissions: frozenset[str] | None = None,
) -> Principal:
    principal = Principal(
        user_id=user_id,
        roles=roles,
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id="hr-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="hr-run" if agent else None,
        represented_permissions=represented_permissions,
    )
    _app(client).dependency_overrides[get_principal] = lambda: principal
    return principal


def _headers(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def test_hr_payroll_openapi_metadata_alignment(json_client: TestClient) -> None:
    """校验 24 个 HR & Payroll 路由已挂载且元数据与 OpenAPI 草案 100% 一致."""
    spec_path = (
        Path(__file__).resolve().parents[2] / "docs" / "design" / "08" / "openapi-draft.yaml"
    )
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    draft_paths = spec["paths"]
    generated_paths = _app(json_client).openapi()["paths"]

    expected: list[tuple[Callable[..., Any], str, str, str, str, str, str, str]] = [
        (
            get_hr_departments_route,
            "/api/v1/hr/departments",
            "get",
            "Department",
            "Department.list",
            "employee_record:read",
            "none",
            "none",
        ),
        (
            post_hr_departments_route,
            "/api/v1/hr/departments",
            "post",
            "Department",
            "Department.create",
            "employee_record:write",
            "critical",
            "dispatcher",
        ),
        (
            post_hr_department_deactivate_route,
            "/api/v1/hr/departments/{id}/deactivate",
            "post",
            "Department",
            "Department.deactivate",
            "employee_record:write",
            "critical",
            "dispatcher",
        ),
        (
            get_hr_employees_route,
            "/api/v1/hr/employees",
            "get",
            "Employee",
            "Employee.list",
            "employee_record:read",
            "none",
            "none",
        ),
        (
            post_hr_employees_route,
            "/api/v1/hr/employees",
            "post",
            "Employee",
            "Employee.create",
            "employee_record:write",
            "critical",
            "dispatcher",
        ),
        (
            get_hr_employee_by_id_route,
            "/api/v1/hr/employees/{id}",
            "get",
            "Employee",
            "Employee.get",
            "employee_record:read",
            "none",
            "none",
        ),
        (
            patch_hr_employee_by_id_route,
            "/api/v1/hr/employees/{id}",
            "patch",
            "Employee",
            "Employee.update",
            "employee_record:write",
            "critical",
            "dispatcher",
        ),
        (
            post_hr_employee_status_route,
            "/api/v1/hr/employees/{id}/status",
            "post",
            "Employee",
            "Employee.status",
            "employee_record:write",
            "critical",
            "dispatcher",
        ),
        (
            get_hr_attendance_route,
            "/api/v1/hr/attendance",
            "get",
            "AttendanceRecord",
            "AttendanceRecord.list",
            "attendance:read",
            "none",
            "none",
        ),
        (
            post_hr_attendance_imports_route,
            "/api/v1/hr/attendance/imports",
            "post",
            "IngestBatch",
            "IngestBatch.create",
            "attendance:write",
            "critical",
            "dispatcher",
        ),
        (
            get_hr_leave_requests_route,
            "/api/v1/hr/leave-requests",
            "get",
            "LeaveRequest",
            "LeaveRequest.list",
            "leave_application:read",
            "none",
            "none",
        ),
        (
            post_hr_leave_requests_route,
            "/api/v1/hr/leave-requests",
            "post",
            "LeaveRequest",
            "LeaveRequest.create",
            "leave_application:create",
            "medium",
            "dispatcher",
        ),
        (
            get_hr_payroll_runs_route,
            "/api/v1/hr/payroll-runs",
            "get",
            "PayrollRun",
            "PayrollRun.list",
            "salary_slip:read",
            "none",
            "none",
        ),
        (
            post_hr_payroll_runs_calculate_route,
            "/api/v1/hr/payroll-runs/calculate",
            "post",
            "PayrollRun",
            "PayrollRun.calculate",
            "salary_slip:create",
            "critical",
            "dispatcher",
        ),
        (
            get_hr_payroll_run_by_id_route,
            "/api/v1/hr/payroll-runs/{id}",
            "get",
            "PayrollRun",
            "PayrollRun.get",
            "salary_slip:read",
            "none",
            "none",
        ),
        (
            post_hr_payroll_run_review_route,
            "/api/v1/hr/payroll-runs/{id}/review",
            "post",
            "PayrollRun",
            "PayrollRun.review",
            "salary_slip:review",
            "critical",
            "dispatcher",
        ),
        (
            post_hr_payroll_run_submit_route,
            "/api/v1/hr/payroll-runs/{id}/submit",
            "post",
            "PayrollRun",
            "PayrollRun.submit",
            "salary_slip:submit",
            "critical",
            "dispatcher",
        ),
        (
            post_hr_payroll_run_publish_route,
            "/api/v1/hr/payroll-runs/{id}/publish-payslips",
            "post",
            "PayrollRun",
            "PayrollRun.publish_payslips",
            "salary_slip:approve",
            "critical",
            "dispatcher",
        ),
        (
            get_hr_payroll_rules_route,
            "/api/v1/hr/payroll-rules",
            "get",
            "PayrollRule",
            "PayrollRule.list",
            "salary_structure:read",
            "none",
            "none",
        ),
        (
            post_hr_payroll_rules_route,
            "/api/v1/hr/payroll-rules",
            "post",
            "PayrollRule",
            "PayrollRule.create",
            "salary_structure:write",
            "critical",
            "dispatcher",
        ),
        (
            post_hr_payroll_rule_verify_route,
            "/api/v1/hr/payroll-rules/{id}/verify",
            "post",
            "PayrollRule",
            "PayrollRule.verify",
            "salary_structure:approve",
            "critical",
            "dispatcher",
        ),
        (
            get_hr_tax_deductions_route,
            "/api/v1/hr/tax-deductions",
            "get",
            "TaxDeduction",
            "TaxDeduction.list",
            "employee_tax_exemption_declaration:read",
            "none",
            "none",
        ),
        (
            post_hr_tax_deductions_route,
            "/api/v1/hr/tax-deductions",
            "post",
            "TaxDeduction",
            "TaxDeduction.create",
            "employee_tax_exemption_declaration:write",
            "critical",
            "dispatcher",
        ),
        (
            get_hr_payslips_mine_route,
            "/api/v1/hr/payslips/mine",
            "get",
            "Payslip",
            "Payslip.read_mine",
            "salary_slip:read_own",
            "none",
            "none",
        ),
    ]

    assert len(expected) == 24
    for fn, path, method, entity, action, permission, risk_tier, idem in expected:
        meta = ENDPOINT_METADATA[fn]
        assert meta.entity == entity
        assert meta.action == action
        assert meta.permission == permission
        assert meta.risk_tier == risk_tier
        assert meta.idempotency == idem
        assert path in generated_paths
        assert method in generated_paths[path]
        assert path in draft_paths
        assert method in draft_paths[path]
        draft_x = draft_paths[path][method]["x-crosserp"]
        actual_x = generated_paths[path][method]["x-crosserp"]
        for key in ("entity", "action", "permission", "riskTier"):
            assert actual_x[key] == draft_x[key]


def test_department_employee_lifecycle_and_resign_cascade(json_client: TestClient) -> None:
    """测试部门创建/停用守卫、员工创建/修改/乐观锁、以及离职同事务清理关联账号会话委托IM资产."""
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    emp_user_id = _setup_user(engine, roles=(Role.OPERATOR.value,))

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))

    # 1. 创建部门
    dept_resp = json_client.post(
        "/api/v1/hr/departments",
        json={"code": "dept_ops", "name": "运营部", "headUserId": str(admin_id)},
        headers=_headers("dept-create-1"),
    )
    assert dept_resp.status_code == 201, dept_resp.text
    dept_id = dept_resp.json()["id"]
    assert dept_resp.json()["status"] == "active"

    # 幂等重放
    dept_replay = json_client.post(
        "/api/v1/hr/departments",
        json={"code": "dept_ops", "name": "运营部", "headUserId": str(admin_id)},
        headers=_headers("dept-create-1"),
    )
    assert dept_replay.status_code == 201
    assert dept_replay.json()["id"] == dept_id

    list_depts = json_client.get("/api/v1/hr/departments", params={"q": "运营部"})
    assert list_depts.status_code == 200
    assert list_depts.json()["total"] == 1

    # 2. 创建员工
    emp_resp = json_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-1001",
            "userId": str(emp_user_id),
            "name": "张三",
            "departmentId": dept_id,
            "position": "运营专员",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("12000")), "currency": "CNY"},
            "idNumber": "310101199501011234",
            "bankAccount": "6222021001122334455",
            "leaveBalanceDays": 10,
        },
        headers=_headers("emp-create-1"),
    )
    assert emp_resp.status_code == 201, emp_resp.text
    emp_id = emp_resp.json()["id"]
    assert emp_resp.json()["employmentStatus"] == "onboarding"
    assert emp_resp.json()["version"] == 1

    # 3. 有在职员工时停用部门必须被拒绝 409
    deact_fail = json_client.post(
        f"/api/v1/hr/departments/{dept_id}/deactivate",
        json={"reason": "撤并", "expectedVersion": 1},
        headers=_headers("dept-deact-fail"),
    )
    assert deact_fail.status_code == 409
    assert deact_fail.json()["code"] == "ILLEGAL_TRANSITION"

    # 4. 详情敏感读审计 + PATCH 乐观锁冲突
    emp_detail = json_client.get(f"/api/v1/hr/employees/{emp_id}")
    assert emp_detail.status_code == 200
    assert emp_detail.json()["idNumber"] == "310101199501011234"

    bad_patch = json_client.patch(
        f"/api/v1/hr/employees/{emp_id}",
        json={"position": "高级运营", "expectedVersion": 99},
    )
    assert bad_patch.status_code == 409
    assert bad_patch.json()["code"] == "CONFLICT_VERSION"

    ok_patch = json_client.patch(
        f"/api/v1/hr/employees/{emp_id}",
        json={"position": "高级运营", "expectedVersion": 1},
    )
    assert ok_patch.status_code == 200, ok_patch.text
    assert ok_patch.json()["position"] == "高级运营"
    assert ok_patch.json()["version"] == 2

    # 5. 准备关联会话、委托、IM 绑定与固定资产
    now = datetime.now(UTC)
    session_id = hashlib.sha256(b"emp-session-token").hexdigest()
    delegation_id = uuid4()
    im_id = uuid4()
    asset_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            UserSession(
                id=session_id,
                user_id=emp_user_id,
                created_at=now,
                expires_at=now + timedelta(days=1),
                last_seen_at=now,
                csrf_token_hash="csrfhash",
                revoked_at=None,
            )
        )
        session.add(
            Delegation(
                id=delegation_id,
                user_id=emp_user_id,
                session_id=session_id,
                scopes=["employee_record:read"],
                max_autonomy="L1",
                status="active",
                expires_at=now + timedelta(hours=8),
                created_at=now,
            )
        )
        session.add(
            ImBinding(
                id=im_id,
                user_id=emp_user_id,
                channel="feishu",
                external_user_id="ou_123456",
                status="bound",
                bound_at=now,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        session.add(
            OfficeAsset(
                id=asset_id,
                asset_code="AST-LAPTOP-01",
                name="MacBook Pro",
                category="laptop",
                currency="CNY",
                purchase_amount=Decimal("15000.0000"),
                status="assigned",
                holder_employee_id=UUID(emp_id),
                checked_out_at=now,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )

    # 6. 入职转正 onboarding -> active -> resigned
    to_active = json_client.post(
        f"/api/v1/hr/employees/{emp_id}/status",
        json={"status": "active", "expectedVersion": 2},
        headers=_headers("emp-to-active"),
    )
    assert to_active.status_code == 200, to_active.text
    assert to_active.json()["employmentStatus"] == "active"

    # AI 调用 critical 状态流转被拒 403
    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    ai_resign = json_client.post(
        f"/api/v1/hr/employees/{emp_id}/status",
        json={"status": "resigned", "expectedVersion": 3},
        headers=_headers("emp-ai-resign"),
    )
    assert ai_resign.status_code == 403
    assert ai_resign.json()["code"] == "AI_AUTONOMY_CAPPED"

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=False)
    to_resign = json_client.post(
        f"/api/v1/hr/employees/{emp_id}/status",
        json={"status": "resigned", "expectedVersion": 3},
        headers=_headers("emp-to-resign"),
    )
    assert to_resign.status_code == 200, to_resign.text
    assert to_resign.json()["employmentStatus"] == "resigned"
    cleanup = to_resign.json()["offboardCleanup"]
    assert cleanup["deactivatedUser"] is True
    assert cleanup["revokedSessionCount"] == 1
    assert cleanup["revokedDelegationCount"] == 1
    assert cleanup["unboundImCount"] == 1
    assert cleanup["reclaimedAssetCount"] == 1

    # 核查数据库级联结果
    with Session(engine) as session:
        user_row = session.get(AppUser, emp_user_id)
        sess_row = session.get(UserSession, session_id)
        del_row = session.get(Delegation, delegation_id)
        im_row = session.get(ImBinding, im_id)
        asset_row = session.get(OfficeAsset, asset_id)
        assert user_row is not None and user_row.is_active is False
        assert sess_row is not None and sess_row.revoked_at is not None
        assert del_row is not None and del_row.status == "revoked"
        assert im_row is not None and im_row.status == "unbound" and im_row.unbound_at is not None
        assert (
            asset_row is not None
            and asset_row.status == "idle"
            and asset_row.holder_employee_id is None
        )

    # 7. 员工已全部离职后停用部门成功
    deact_ok = json_client.post(
        f"/api/v1/hr/departments/{dept_id}/deactivate",
        json={"reason": "人员已清空", "expectedVersion": 1},
        headers=_headers("dept-deact-ok"),
    )
    assert deact_ok.status_code == 200, deact_ok.text
    assert deact_ok.json()["status"] == "inactive"


def test_hr_scope_isolation_and_field_redaction(json_client: TestClient) -> None:
    """测试部门/本人数据范围隔离与薪资/身份证字段脱敏及敏感读审计."""
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    dept_mgr_id = _setup_user(engine, roles=("department_manager",))
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        dept_role = session.scalar(select(IamRole).where(IamRole.slug == "department_manager"))
        assert dept_role is not None
        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="dept-a-employee",
                role_id=dept_role.id,
                entity="Employee",
                scope_type="department",
                values=["dept_a"],
                updated_at=now,
            )
        )
        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="dept-a-read",
                role_id=dept_role.id,
                entity="employee_record:read",
                scope_type="department",
                values=["dept_a"],
                updated_at=now,
            )
        )

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    e_a = json_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-A1",
            "name": "员工甲",
            "departmentCode": "dept_a",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("18000")), "currency": "CNY"},
            "idNumber": "110101199001010001",
            "bankAccount": "6222000011112222",
        },
        headers=_headers("scope-ea"),
    )
    e_b = json_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-B1",
            "name": "员工乙",
            "departmentCode": "dept_b",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("20000")), "currency": "CNY"},
            "idNumber": "110101199001010002",
        },
        headers=_headers("scope-eb"),
    )
    assert e_a.status_code == 201 and e_b.status_code == 201
    emp_a_id = e_a.json()["id"]
    emp_b_id = e_b.json()["id"]

    # 部门查看员无 employee.salary:read / employee.id_number:read 且仅看 dept_a
    _use_principal(json_client, dept_mgr_id, roles=frozenset({"department_manager"}))
    list_res = json_client.get("/api/v1/hr/employees")
    assert list_res.status_code == 200
    assert list_res.json()["total"] == 1
    item = list_res.json()["items"][0]
    assert item["id"] == emp_a_id
    assert "baseSalary" not in item
    assert "baseSalaryAmount" not in item
    assert "idNumber" not in item
    assert "bankAccount" not in item

    # 越权访问 dept_b 员工详情返回 404 不泄露存在性
    denied_get = json_client.get(f"/api/v1/hr/employees/{emp_b_id}")
    assert denied_get.status_code == 404

    # 访问 dept_a 员工详情返回脱敏字段并写入敏感读审计
    ok_get = json_client.get(f"/api/v1/hr/employees/{emp_a_id}")
    assert ok_get.status_code == 200
    assert "baseSalary" not in ok_get.json()
    assert "idNumber" not in ok_get.json()

    # 管理员以 AI 委托且收窄 represented_permissions（缺少 employee.salary:read / id_number:read）
    _use_principal(
        json_client,
        admin_id,
        roles=frozenset({Role.ADMIN.value}),
        agent=True,
        represented_permissions=frozenset({"employee_record:read"}),
    )
    ai_read = json_client.get(f"/api/v1/hr/employees/{emp_a_id}")
    assert ai_read.status_code == 200
    assert "baseSalary" not in ai_read.json()
    assert "idNumber" not in ai_read.json()

    with Session(engine) as session:
        audit_count = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.entity_type == "Employee", AuditLog.action == "Employee.get"
            )
        )
        assert audit_count is not None and int(audit_count) >= 2
        assert verify_chain(session).ok


def test_attendance_import_and_leave_request_undo_and_approval(json_client: TestClient) -> None:
    """测试考勤 multipart 导入与哈希去重、请假 Medium 自动执行、24h 撤销与审批通过."""
    engine = _app(json_client).state.database_engine
    admin_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    emp_user_id = _setup_user(
        engine,
        roles=("employee",),
        extra_permissions=("agent_suggestion:create",),
    )
    approver_id = _setup_user(
        engine,
        roles=(Role.FINANCE.value,),
        extra_permissions=("approval:approve", "approval:read"),
    )

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    emp_res = json_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-ATT-1",
            "userId": str(emp_user_id),
            "name": "考勤员工",
            "departmentCode": "dept_default",
            "employmentStatus": "active",
            "leaveBalanceDays": 8,
        },
        headers=_headers("emp-att-1"),
    )
    assert emp_res.status_code == 201
    emp_id = emp_res.json()["id"]

    # 1. 考勤导入 (AI 拒 403, 真人成功写入 ImportBatch + RawRow + HrAttendanceRecord, 同哈希去重)
    csv_bytes = (
        b"employeeNo,workDate,status,lateMinutes,overtimeMinutes\n"
        b"EMP-ATT-1,2026-11-02,present,0,30\n"
        b"EMP-ATT-1,2026-11-03,late,12,0\n"
    )
    meta_json = json.dumps({"period": "2026-11", "source": "dingtalk"})

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=True)
    ai_imp = json_client.post(
        "/api/v1/hr/attendance/imports",
        files={"file": ("att.csv", csv_bytes, "text/csv")},
        data={"meta": meta_json},
        headers=_headers("att-ai-1"),
    )
    assert ai_imp.status_code == 403

    _use_principal(json_client, admin_id, roles=frozenset({Role.ADMIN.value}), agent=False)
    imp_ok = json_client.post(
        "/api/v1/hr/attendance/imports",
        files={"file": ("att.csv", csv_bytes, "text/csv")},
        data={"meta": meta_json},
        headers=_headers("att-imp-1"),
    )
    assert imp_ok.status_code == 201, imp_ok.text
    assert imp_ok.json()["projectedCount"] == 2
    batch_id = UUID(imp_ok.json()["batchId"])

    # 不同幂等键但同文件哈希 -> 409 去重拦截
    imp_dup = json_client.post(
        "/api/v1/hr/attendance/imports",
        files={"file": ("att.csv", csv_bytes, "text/csv")},
        data={"meta": meta_json},
        headers=_headers("att-imp-2"),
    )
    assert imp_dup.status_code == 409

    att_list = json_client.get("/api/v1/hr/attendance")
    assert att_list.status_code == 200
    assert att_list.json()["total"] == 2

    with Session(engine) as session:
        assert session.get(ImportBatch, batch_id) is not None
        raw_count = session.scalar(select(func.count(RawRow.id)).where(RawRow.batch_id == batch_id))
        att_count = session.scalar(
            select(func.count(HrAttendanceRecord.id)).where(
                HrAttendanceRecord.import_batch_id == batch_id
            )
        )
        assert raw_count == 2
        assert att_count == 2

    # 2. 请假 Medium 风险: AI 可自动执行创建请假 + Approval + 24h Undo
    _use_principal(
        json_client,
        emp_user_id,
        roles=frozenset({"employee"}),
        agent=True,
        represented_permissions=frozenset(
            {"leave_application:create", "leave_application:read", "agent_suggestion:create"}
        ),
    )
    leave1 = json_client.post(
        "/api/v1/hr/leave-requests",
        json={
            "employeeId": emp_id,
            "leaveType": "annual",
            "startDate": "2026-11-10",
            "endDate": "2026-11-11",
            "reason": "家庭出游",
        },
        headers=_headers("leave-ai-1"),
    )
    assert leave1.status_code == 201, leave1.text
    leave1_id = leave1.json()["id"]
    undo1_id = leave1.json()["undoId"]
    app1_id = leave1.json()["approvalId"]
    assert leave1.json()["status"] == "pending"

    # 真人撤销该中风险请假单 (LeaveRequest.cancel_draft)
    _use_principal(json_client, emp_user_id, roles=frozenset({"employee"}), agent=False)
    undo_res = json_client.post(
        f"/api/v1/agent/suggestions/{undo1_id}/undo",
        headers=_headers("leave-undo-1"),
    )
    assert undo_res.status_code == 200, undo_res.text

    with Session(engine) as session:
        l_row = session.get(HrLeaveRequest, UUID(leave1_id))
        a_row = session.get(Approval, UUID(app1_id))
        u_row = session.get(AgentUndo, UUID(undo1_id))
        assert l_row is not None and l_row.status == "cancelled"
        assert a_row is not None and a_row.state == "withdrawn"
        assert u_row is not None and u_row.undone_at is not None

    # 3. 再次提交请假并由审批人通过 /approvals/{id}/decide 更新状态及扣减年假
    leave2 = json_client.post(
        "/api/v1/hr/leave-requests",
        json={
            "employeeId": emp_id,
            "leaveType": "annual",
            "startDate": "2026-11-18",
            "endDate": "2026-11-19",
            "reason": "年假休整",
        },
        headers=_headers("leave-human-2"),
    )
    assert leave2.status_code == 201, leave2.text
    leave2_id = leave2.json()["id"]
    app2_id = leave2.json()["approvalId"]

    _use_principal(json_client, approver_id, roles=frozenset({Role.FINANCE.value}))
    decide_ok = json_client.post(
        f"/api/v1/approvals/{app2_id}/decide",
        json={"decision": "approve", "comment": "同意休假"},
        headers=_headers("leave-decide-2"),
    )
    assert decide_ok.status_code == 200, decide_ok.text
    assert decide_ok.json()["status"] == "approved"

    with Session(engine) as session:
        l2_row = session.get(HrLeaveRequest, UUID(leave2_id))
        emp_row = session.get(HrEmployee, UUID(emp_id))
        assert l2_row is not None and l2_row.status == "approved"
        assert emp_row is not None and emp_row.leave_balance_days == 6


def test_payroll_rules_deterministic_calc_sod_publish_and_mine(json_client: TestClient) -> None:
    """测试规则核实校验、确定性算薪、复核重算、提交审批 SoD、发薪凭证与我的工资条."""
    engine = _app(json_client).state.database_engine
    hr_calc_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    hr_review_id = _setup_user(engine, roles=(Role.ADMIN.value,))
    finance_approver_id = _setup_user(
        engine,
        roles=(Role.FINANCE.value, "finance_manager"),
        extra_permissions=("approval:approve", "approval:read", "salary_slip:approve"),
    )
    emp1_user_id = _setup_user(engine, roles=(), extra_permissions=("salary_slip:read_own",))
    emp2_user_id = _setup_user(engine, roles=(), extra_permissions=("salary_slip:read_own",))

    with Session(engine) as session, session.begin():
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="payrollrun",
                version=1,
                enabled=True,
                steps_json=[{"kind": "role", "role": Role.FINANCE.value}],
                updated_at=datetime.now(UTC),
            )
        )

    _use_principal(json_client, hr_calc_id, roles=frozenset({Role.ADMIN.value}))

    # 创建两位员工
    e1 = json_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-PAY-1",
            "userId": str(emp1_user_id),
            "name": "算薪员工一",
            "departmentCode": "dept_default",
            "employmentStatus": "active",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("15000")), "currency": "CNY"},
        },
        headers=_headers("pay-emp-1"),
    )
    e2 = json_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-PAY-2",
            "userId": str(emp2_user_id),
            "name": "算薪员工二",
            "departmentCode": "dept_default",
            "employmentStatus": "active",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("8000")), "currency": "CNY"},
        },
        headers=_headers("pay-emp-2"),
    )
    assert e1.status_code == 201 and e2.status_code == 201
    emp1_id = e1.json()["id"]
    emp2_id = e2.json()["id"]

    # 1. 创建薪资规则（未核实）-> 算薪必须拒绝 422 UNVERIFIED_RULE_VERSION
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
        headers=_headers("rule-create-1"),
    )
    assert rule_resp.status_code == 201, rule_resp.text
    rule_id = rule_resp.json()["id"]
    assert rule_resp.json()["verified"] is False

    unverified_calc = json_client.post(
        "/api/v1/hr/payroll-runs/calculate",
        json={"period": "2026-11", "ruleId": rule_id},
        headers=_headers("calc-unverified"),
    )
    assert unverified_calc.status_code == 422
    assert unverified_calc.json()["code"] == "UNVERIFIED_RULE_VERSION"

    # 2. 核实规则 + 登记专项附加扣除 + 敏感读审计
    verify_resp = json_client.post(
        f"/api/v1/hr/payroll-rules/{rule_id}/verify",
        json={"comment": "2026 年标准核实通过", "expectedVersion": 1},
        headers=_headers("rule-verify-1"),
    )
    assert verify_resp.status_code == 200, verify_resp.text
    assert verify_resp.json()["verified"] is True
    assert verify_resp.json()["status"] == "active"

    rules_list = json_client.get("/api/v1/hr/payroll-rules")
    assert rules_list.status_code == 200
    assert rules_list.json()["total"] == 1

    ded_resp = json_client.post(
        "/api/v1/hr/tax-deductions",
        json={
            "employeeId": emp1_id,
            "category": "child_education",
            "monthlyAmount": {"amountMinor": to_amount_minor(Decimal("2000")), "currency": "CNY"},
            "effectiveFrom": "2026-01-01",
        },
        headers=_headers("ded-create-1"),
    )
    assert ded_resp.status_code == 201, ded_resp.text

    ded_list = json_client.get("/api/v1/hr/tax-deductions")
    assert ded_list.status_code == 200
    assert ded_list.json()["total"] == 1

    # 3. 确定性算薪
    calc_resp = json_client.post(
        "/api/v1/hr/payroll-runs/calculate",
        json={"period": "2026-11", "ruleId": rule_id, "employeeIds": [emp1_id, emp2_id]},
        headers=_headers("calc-ok-1"),
    )
    assert calc_resp.status_code == 200, calc_resp.text
    run_id = calc_resp.json()["id"]
    assert calc_resp.json()["ruleVersion"] == 1
    assert len(calc_resp.json()["inputHash"]) == 64
    assert calc_resp.json()["grossAmount"]["amountMinor"] == to_amount_minor(Decimal("23000"))

    # 列表与详情写敏感读审计
    assert json_client.get("/api/v1/hr/payroll-runs").status_code == 200
    run_detail = json_client.get(f"/api/v1/hr/payroll-runs/{run_id}")
    assert run_detail.status_code == 200
    assert len(run_detail.json()["payslips"]) == 2

    # 4. HR 复核: 带调整项缺原因报 422, 填原因后重算更新汇总与 inputHash
    _use_principal(json_client, hr_review_id, roles=frozenset({Role.ADMIN.value}))
    bad_review = json_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/review",
        json={
            "adjustments": [
                {
                    "employeeId": emp2_id,
                    "amount": {"amountMinor": to_amount_minor(Decimal("1000")), "currency": "CNY"},
                    "reason": "全勤奖金",
                }
            ],
            "expectedVersion": 1,
        },
        headers=_headers("review-no-reason"),
    )
    assert bad_review.status_code == 422

    ok_review = json_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/review",
        json={
            "reviewReason": "补发全勤奖金",
            "adjustments": [
                {
                    "employeeId": emp2_id,
                    "amount": {"amountMinor": to_amount_minor(Decimal("1000")), "currency": "CNY"},
                    "reason": "全勤奖金",
                }
            ],
            "expectedVersion": 1,
        },
        headers=_headers("review-ok"),
    )
    assert ok_review.status_code == 200, ok_review.text
    assert ok_review.json()["status"] == "reviewed"
    assert ok_review.json()["grossAmount"]["amountMinor"] == to_amount_minor(Decimal("24000"))
    assert ok_review.json()["inputHash"] != calc_resp.json()["inputHash"]

    # 未审批直接发布必须拒绝 409 APPROVAL_REQUIRED
    early_pub = json_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/publish-payslips",
        json={"expectedVersion": 2},
        headers=_headers("pub-early"),
    )
    assert early_pub.status_code == 409
    assert early_pub.json()["code"] == "APPROVAL_REQUIRED"

    # 5. 提交审批 -> 算薪人/复核人不得自审 (403) -> 独立财务审批通过
    sub_resp = json_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/submit",
        json={"comment": "请财务审批", "expectedVersion": 2},
        headers=_headers("submit-ok"),
    )
    assert sub_resp.status_code == 200, sub_resp.text
    assert sub_resp.json()["status"] == "pending"
    approval_id = sub_resp.json()["approvalId"]

    # 算薪人即使拥有 approval:approve 也不能自审本人算薪批次
    _use_principal(json_client, hr_calc_id, roles=frozenset({Role.ADMIN.value}))
    self_approve = json_client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "comment": "尝试自审"},
        headers=_headers("self-approve"),
    )
    assert self_approve.status_code in {403, 404}

    # 独立财务审批通过
    _use_principal(
        json_client, finance_approver_id, roles=frozenset({Role.FINANCE.value, "finance_manager"})
    )
    fin_approve = json_client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "comment": "核对无误"},
        headers=_headers("fin-approve"),
    )
    assert fin_approve.status_code == 200, fin_approve.text
    assert fin_approve.json()["status"] == "approved"

    # 发布前本人工资条不可见未发布记录
    _use_principal(json_client, emp1_user_id, roles=frozenset())
    mine_before = json_client.get("/api/v1/hr/payslips/mine")
    assert mine_before.status_code == 200
    assert mine_before.json()["total"] == 0

    # 6. 发布工资条并生成借贷平衡的工资凭证草稿
    _use_principal(
        json_client, finance_approver_id, roles=frozenset({Role.FINANCE.value, "finance_manager"})
    )
    pub_resp = json_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/publish-payslips",
        json={"expectedVersion": 4},
        headers=_headers("pub-ok"),
    )
    assert pub_resp.status_code == 200, pub_resp.text
    assert pub_resp.json()["status"] == "published"
    assert pub_resp.json()["publishedAt"] is not None
    voucher_id = UUID(pub_resp.json()["voucherId"])

    with Session(engine) as session:
        v_row = session.get(Voucher, voucher_id)
        assert v_row is not None
        assert v_row.state == "draft"
        assert v_row.source_type == "payroll_run"
        assert v_row.total_debit == v_row.total_credit == Decimal("24000.0000")
        lines = list(
            session.scalars(select(VoucherLine).where(VoucherLine.voucher_id == voucher_id))
        )
        assert sum((ln.debit for ln in lines), start=Decimal("0")) == Decimal("24000.0000")
        assert sum((ln.credit for ln in lines), start=Decimal("0")) == Decimal("24000.0000")

    # 7. 我的工资条严格仅返回本人已发布记录 + 敏感读审计 + 哈希链校验
    _use_principal(json_client, emp1_user_id, roles=frozenset())
    mine_emp1 = json_client.get("/api/v1/hr/payslips/mine")
    assert mine_emp1.status_code == 200
    assert mine_emp1.json()["total"] == 1
    assert mine_emp1.json()["items"][0]["employeeId"] == emp1_id
    assert mine_emp1.json()["items"][0]["status"] == "published"

    with Session(engine) as session:
        for action_name in (
            "TaxDeduction.list",
            "PayrollRun.list",
            "PayrollRun.get",
            "Payslip.read_mine",
        ):
            cnt = session.scalar(
                select(func.count(AuditLog.id)).where(AuditLog.action == action_name)
            )
            assert cnt is not None and int(cnt) >= 1
        assert verify_chain(session).ok
