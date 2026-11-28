"""Stage 10 P5 薪资脱敏、算薪发薪红线、离职联动与 IM 安全门控守卫测试。"""

# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.agent.crypto import SecretKeyRing
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.audit.log import verify_chain
from crosserp.audit.security import SecurityEventName, verify_security_chain
from crosserp.auth.roles import Role
from crosserp.core.money import to_amount_minor
from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    ActionExecution,
    Approval,
    AppUser,
    AuditLog,
    Delegation,
    HrPayrollRun,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    IdempotencyKey,
    ImApprovalSetting,
    ImBinding,
    ImCallbackReplay,
    OfficeAsset,
    SecurityEvent,
    Sku,
    SkuCost,
    Store,
    UserRole,
    UserSession,
    UserStoreGrant,
    WorkflowRule,
)
from crosserp.db.session import sqlite_file_url
from crosserp.im.channel_protocol import compute_callback_signature
from crosserp.im.service import IM_APPROVAL_SETTING_AAD
from crosserp.platform.approval_effect import build_effect
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

pytestmark = pytest.mark.guard

ROOT = Path(__file__).resolve().parents[2]
_TEST_PASSWORD = "Guard-p5-password-123!"


@pytest.fixture
def guard_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """构建独立隔离 SQLite 数据库与 FastAPI TestClient。"""
    monkeypatch.setenv("CROSSERP_FILES_DIR", str(tmp_path))
    url = sqlite_file_url(tmp_path / "p5_guard_security.db")
    monkeypatch.setenv("CROSSERP_AGENT_DATABASE_URL", url)
    upgrade_head(url)
    with TestClient(create_app(url)) as client:
        yield client


def _app(client: TestClient) -> FastAPI:
    return cast(FastAPI, client.app)


def _engine(client: TestClient) -> Engine:
    return cast(Engine, _app(client).state.database_engine)


def _headers(csrf: str | None = None, key: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _seed_user(
    session: Session,
    username: str,
    *roles: Role | str,
    active: bool = True,
    extra_permissions: tuple[str, ...] = (),
) -> AppUser:
    user = create_user(session, username=username, password=_TEST_PASSWORD, roles=())
    now = datetime.now(UTC)
    for role in roles:
        role_slug = role.value if isinstance(role, Role) else role
        session.add(UserRole(user_id=user.id, role=role_slug, granted_at=now))
    for perm in extra_permissions:
        session.add(
            IamPermissionOverride(
                user_id=user.id,
                permission=perm,
                effect="allow",
                reason="p5 guard test grant",
                data_scopes=[],
                created_at=now,
            )
        )
    if not active:
        user.is_active = False
    session.flush()
    return user


def _login(client: TestClient, username: str) -> str:
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": _TEST_PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    csrf = client.cookies.get("crosserp_csrf")
    assert csrf is not None
    return csrf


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
        agent_id="p5-guard-agent" if agent else None,
        on_behalf_of=user_id if agent else None,
        channel="mcp" if agent else "web",
        run_id="p5-guard-run" if agent else None,
        represented_permissions=represented_permissions,
    )
    _app(client).dependency_overrides[get_principal] = lambda: principal
    return principal


def _strip_sql_comments(sql_text: str) -> str:
    lines: list[str] = []
    for line in sql_text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("--") or stripped.startswith("#"):
            continue
        lines.append(line)
    return "\n".join(lines)


def _extract_pg_tables(clause: str) -> list[str]:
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


def _signed_callback_body(
    *,
    channel: str,
    secret: str,
    approval_id: str,
    external_user_id: str,
    decision: str,
    content_hash: str,
    nonce: str,
    timestamp: int,
    comment: str = "IM 审批确认",
) -> dict[str, Any]:
    sig = compute_callback_signature(
        secret,
        channel=channel,
        timestamp=timestamp,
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
            "timestamp": timestamp,
            "signature": sig,
            "externalUserId": external_user_id,
            "approvalId": approval_id,
            "decision": decision,
            "contentHash": content_hash,
            "comment": comment,
        },
    }


def _create_pending_skucost_approval(
    session: Session,
    *,
    submitter_id: UUID,
    amount_minor: int,
    currency: str = "CNY",
) -> Approval:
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
                updated_at=datetime.now(UTC),
            )
        )
        session.flush()

    store_id = uuid4()
    session.add(
        Store(
            id=store_id,
            name="P5安全测试店",
            platform="amazon",
            marketplace="US",
            currency=currency,
            legal_entity="GuardEntity",
            version=1,
        )
    )
    session.flush()
    internal_sku = f"GUARD-{uuid4().hex[:6]}"
    session.add(
        Sku(
            id=uuid4(),
            store_id=store_id,
            platform_sku=f"P-{internal_sku}",
            internal_sku=internal_sku,
            title="P5安全测试商品",
            active=True,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
    )
    session.add(
        UserStoreGrant(
            user_id=submitter_id,
            store_id=store_id,
            granted_by=submitter_id,
            granted_at=datetime.now(UTC),
        )
    )
    session.flush()

    target_id = str(uuid4())
    payload = {
        "storeId": str(store_id),
        "internalSku": internal_sku,
        "period": "2026-11",
        "unitCost": {"amountMinor": amount_minor, "currency": currency},
        "amount": {"amountMinor": amount_minor, "currency": currency},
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
        request_id="guard-seed-req",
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
        request_id="guard-seed-req",
    )
    approval = session.get(Approval, submission.approval_id)
    assert approval is not None
    return approval


def test_sql_grants_isolate_im_approval_setting_from_agent() -> None:
    """1a. 静态验证 MySQL 不向 crosserp_agent 授 im_approval_setting，PG 显式 REVOKE SELECT。"""
    mysql_sql = _strip_sql_comments(
        (ROOT / "scripts" / "sql" / "grant_mysql.sql").read_text("utf-8")
    )
    pg_sql = _strip_sql_comments((ROOT / "scripts" / "sql" / "grant_pg.sql").read_text("utf-8"))

    mysql_agent_tables: set[str] = set()
    mysql_app_tables: set[str] = set()
    mysql_grant_re = re.compile(
        r"^GRANT\s+(.+?)\s+ON\s+([^\s]+)\s+TO\s+'(crosserp_app|crosserp_agent)'@",
        re.IGNORECASE | re.DOTALL,
    )
    mysql_revoke_all_re = re.compile(
        r"^REVOKE\s+ALL\s+PRIVILEGES\s+ON\s+crosserp\.\*\s+FROM\s+'(crosserp_app|crosserp_agent)'@",
        re.IGNORECASE,
    )
    for raw_stmt in mysql_sql.split(";"):
        stmt = " ".join(raw_stmt.strip().split())
        if not stmt:
            continue
        rm = mysql_revoke_all_re.match(stmt)
        if rm:
            role_name = rm.group(1).casefold()
            if role_name == "crosserp_agent":
                mysql_agent_tables.clear()
            else:
                mysql_app_tables.clear()
            continue
        gm = mysql_grant_re.match(stmt)
        if not gm:
            continue
        privs, target, role_name = (
            gm.group(1).upper(),
            gm.group(2).casefold(),
            gm.group(3).casefold(),
        )
        if "SELECT" not in privs:
            continue
        dest = mysql_agent_tables if role_name == "crosserp_agent" else mysql_app_tables
        if target == "crosserp.*":
            dest.add("*")
        elif target.startswith("crosserp."):
            dest.add(target.split(".", 1)[1].strip("`"))

    assert "*" not in mysql_agent_tables
    assert "im_approval_setting" in mysql_app_tables
    assert "im_approval_setting" not in mysql_agent_tables
    assert "im_binding" in mysql_agent_tables
    assert "im_callback_replay" in mysql_agent_tables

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
                    for table in _extract_pg_tables(target_clause):
                        pg_agent_tables.add(table)
                        pg_revoked_from_agent.discard(table)
            continue
        mr = pg_revoke_re.match(stmt)
        if mr:
            privs, target_clause = mr.group(1).upper(), mr.group(2)
            if "SELECT" in privs or "ALL" in privs:
                for table in _extract_pg_tables(target_clause):
                    pg_agent_tables.discard(table)
                    pg_revoked_from_agent.add(table)

    assert pg_agent_all_tables is True
    assert "im_approval_setting" in pg_revoked_from_agent
    assert "im_approval_setting" not in pg_agent_tables


def test_im_approval_settings_aes256_gcm_mask_rejection_and_zero_leak(
    guard_client: TestClient,
) -> None:
    """1b. 验证 IM 审批配置 AES-256-GCM 密文落库、拒收 *** 掩码、GET 与 AuditLog 零回显。"""
    engine = _engine(guard_client)
    with Session(engine) as session, session.begin():
        _seed_user(session, "guard-im-admin", Role.ADMIN)

    csrf = _login(guard_client, "guard-im-admin")

    # 拒收 *** / **** / ••• 掩码输入
    for idx, masked_secret in enumerate(("sec***1234", "****", "feishu-•••-999")):
        bad_put = guard_client.put(
            "/api/v1/im/approval-settings",
            json={
                "enabled": True,
                "allowedTypes": ["skucost"],
                "channels": ["feishu"],
                "cardTtlMinutes": 1440,
                "currency": "CNY",
                "webOnlyThresholdAmount": "50000",
                "callbackSecrets": {"feishu": masked_secret},
                "expectedVersion": 0,
            },
            headers=_headers(csrf, f"guard-mask-reject-{idx}"),
        )
        assert bad_put.status_code == 422
        assert bad_put.json()["code"] == "VALIDATION_FAILED"

    feishu_secret = "feishu-guard-plain-secret-alpha-9911"
    wecom_secret = "wecom-guard-plain-secret-beta-8822"
    put_resp = guard_client.put(
        "/api/v1/im/approval-settings",
        json={
            "enabled": True,
            "allowedTypes": ["skucost"],
            "channels": ["feishu", "wecom"],
            "cardTtlMinutes": 720,
            "currency": "CNY",
            "webOnlyThresholdAmount": "50000",
            "callbackSecrets": {"feishu": feishu_secret, "wecom": wecom_secret},
            "expectedVersion": 0,
        },
        headers=_headers(csrf, "guard-im-put-ok"),
    )
    assert put_resp.status_code == 200, put_resp.text
    put_data = put_resp.json()
    assert put_data["signatureConfigured"] is True
    assert "***" in put_data["maskedCallbackSecrets"]["feishu"]
    assert "***" in put_data["maskedCallbackSecrets"]["wecom"]

    get_resp = guard_client.get("/api/v1/im/approval-settings")
    assert get_resp.status_code == 200, get_resp.text

    with Session(engine) as session:
        setting_row = session.scalar(
            select(ImApprovalSetting).where(ImApprovalSetting.setting_key == "default")
        )
        assert setting_row is not None
        assert setting_row.callback_secrets_ciphertext is not None
        assert setting_row.key_version is not None
        assert setting_row.callback_secrets_ciphertext.startswith(f"{setting_row.key_version}:")

        # AES-256-GCM 密文可被对应 AAD 解密还原，且不含明文
        decrypted_raw = SecretKeyRing.from_env().decrypt(
            setting_row.callback_secrets_ciphertext,
            aad=IM_APPROVAL_SETTING_AAD,
        )
        decrypted = json.loads(decrypted_raw)
        assert decrypted == {"feishu": feishu_secret, "wecom": wecom_secret}

        forbidden_literals = (
            feishu_secret,
            wecom_secret,
            setting_row.callback_secrets_ciphertext,
        )
        for body_text in (put_resp.text, get_resp.text):
            assert "callbackSecretsCiphertext" not in body_text
            assert "callback_secrets_ciphertext" not in body_text
            for secret_val in forbidden_literals:
                assert secret_val not in body_text

        audit_rows = list(session.scalars(select(AuditLog)))
        assert any(row.entity_type == "ImApprovalSetting" for row in audit_rows)
        for audit_row in audit_rows:
            dumped = json.dumps(
                {
                    "action": audit_row.action,
                    "before": audit_row.before_json,
                    "after": audit_row.after_json,
                    "diff": audit_row.diff_json,
                    "reason": audit_row.reason,
                },
                ensure_ascii=False,
            )
            for secret_val in forbidden_literals:
                assert secret_val not in dumped

        exec_rows = list(session.scalars(select(ActionExecution)))
        for exec_row in exec_rows:
            dumped_exec = json.dumps(exec_row.result_json, ensure_ascii=False)
            for secret_val in forbidden_literals:
                assert secret_val not in dumped_exec

        idem_rows = list(session.scalars(select(IdempotencyKey)))
        for idem_row in idem_rows:
            dumped_idem = json.dumps(idem_row.response_body, ensure_ascii=False)
            for secret_val in forbidden_literals:
                assert secret_val not in dumped_idem

        assert verify_chain(session).ok is True


def test_hr_field_redaction_subagent_narrowing_sensitive_audit_and_mine_payslips(
    guard_client: TestClient,
) -> None:
    """2a. 验证跨角色与子智能体二次收窄裁剪、仅本人已发布工资条、以及 5 个敏感读审计。"""
    engine = _engine(guard_client)
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        hr_calc_user = _seed_user(session, "guard-hr-calc", Role.ADMIN)
        hr_review_user = _seed_user(session, "guard-hr-review", Role.ADMIN)
        finance_user = _seed_user(
            session,
            "guard-hr-fin",
            Role.FINANCE,
            "finance_manager",
            extra_permissions=("approval:approve", "approval:read", "salary_slip:approve"),
        )
        dept_mgr_user = _seed_user(session, "guard-dept-mgr", "department_manager")
        emp1_user = _seed_user(session, "guard-emp-1", extra_permissions=("salary_slip:read_own",))
        emp2_user = _seed_user(session, "guard-emp-2", extra_permissions=("salary_slip:read_own",))

        dept_role = session.scalar(select(IamRole).where(IamRole.slug == "department_manager"))
        assert dept_role is not None
        for idx, entity_name in enumerate(("Employee", "employee_record:read")):
            session.add(
                IamDataScopeRule(
                    id=uuid4(),
                    name=f"guard-dept-a-{idx}",
                    role_id=dept_role.id,
                    entity=entity_name,
                    scope_type="department",
                    values=["dept_a"],
                    updated_at=now,
                )
            )

        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="payrollrun",
                version=1,
                enabled=True,
                steps_json=[{"kind": "role", "role": Role.FINANCE.value}],
                updated_at=now,
            )
        )
        hr_calc_id = hr_calc_user.id
        hr_review_id = hr_review_user.id
        finance_id = finance_user.id
        dept_mgr_id = dept_mgr_user.id
        emp1_user_id = emp1_user.id
        emp2_user_id = emp2_user.id

    _use_principal(guard_client, hr_calc_id, roles=frozenset({Role.ADMIN.value}))
    e1_resp = guard_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-G-001",
            "userId": str(emp1_user_id),
            "name": "守卫员工甲",
            "departmentCode": "dept_a",
            "employmentStatus": "active",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("18000")), "currency": "CNY"},
            "idNumber": "110101199001011111",
            "bankAccount": "6222000011111111",
        },
        headers=_headers(key="guard-emp-1"),
    )
    e2_resp = guard_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-G-002",
            "userId": str(emp2_user_id),
            "name": "守卫员工乙",
            "departmentCode": "dept_b",
            "employmentStatus": "active",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("12000")), "currency": "CNY"},
            "idNumber": "110101199002022222",
            "bankAccount": "6222000022222222",
        },
        headers=_headers(key="guard-emp-2"),
    )
    assert e1_resp.status_code == 201 and e2_resp.status_code == 201
    emp1_id = e1_resp.json()["id"]
    emp2_id = e2_resp.json()["id"]

    # 1) 管理员真人完整可见敏感字段
    admin_get = guard_client.get(f"/api/v1/hr/employees/{emp1_id}")
    assert admin_get.status_code == 200
    assert admin_get.json()["baseSalary"]["amountMinor"] == to_amount_minor(Decimal("18000"))
    assert admin_get.json()["baseSalaryAmount"] == "18000.00"
    assert admin_get.json()["idNumber"] == "110101199001011111"

    # 2) 跨角色脱敏：department_manager 无薪资/身份证字段权限且仅见 dept_a
    _use_principal(guard_client, dept_mgr_id, roles=frozenset({"department_manager"}))
    mgr_list = guard_client.get("/api/v1/hr/employees")
    assert mgr_list.status_code == 200
    assert mgr_list.json()["total"] == 1
    mgr_item = mgr_list.json()["items"][0]
    assert mgr_item["id"] == emp1_id
    for sensitive_key in ("baseSalary", "baseSalaryAmount", "idNumber", "bankAccount"):
        assert sensitive_key not in mgr_item

    mgr_get = guard_client.get(f"/api/v1/hr/employees/{emp1_id}")
    assert mgr_get.status_code == 200
    for sensitive_key in ("baseSalary", "baseSalaryAmount", "idNumber", "bankAccount"):
        assert sensitive_key not in mgr_get.json()
    assert guard_client.get(f"/api/v1/hr/employees/{emp2_id}").status_code == 404

    # 3) 子智能体二次收窄：底座是 ADMIN，但 represented_permissions 剔除薪资/身份证权限
    _use_principal(
        guard_client,
        hr_calc_id,
        roles=frozenset({Role.ADMIN.value}),
        agent=True,
        represented_permissions=frozenset({"employee_record:read"}),
    )
    agent_list = guard_client.get("/api/v1/hr/employees")
    assert agent_list.status_code == 200
    assert len(agent_list.json()["items"]) == 2
    for row_item in agent_list.json()["items"]:
        for sensitive_key in ("baseSalary", "baseSalaryAmount", "idNumber", "bankAccount"):
            assert sensitive_key not in row_item

    agent_get = guard_client.get(f"/api/v1/hr/employees/{emp1_id}")
    assert agent_get.status_code == 200
    for sensitive_key in ("baseSalary", "baseSalaryAmount", "idNumber", "bankAccount"):
        assert sensitive_key not in agent_get.json()

    # 子智能体仅放行 employee.salary:read 时：薪资可见，但 idNumber 仍必须被裁剪
    _use_principal(
        guard_client,
        hr_calc_id,
        roles=frozenset({Role.ADMIN.value}),
        agent=True,
        represented_permissions=frozenset({"employee_record:read", "employee.salary:read"}),
    )
    agent_salary_only = guard_client.get(f"/api/v1/hr/employees/{emp1_id}")
    assert agent_salary_only.status_code == 200
    assert "baseSalary" in agent_salary_only.json()
    assert "baseSalaryAmount" in agent_salary_only.json()
    assert "idNumber" not in agent_salary_only.json()
    assert "bankAccount" not in agent_salary_only.json()

    # 4) 算薪 -> 复核 -> 提交 -> 审批 -> 发布前后工资条隔离 -> 5 个敏感读审计
    _use_principal(guard_client, hr_calc_id, roles=frozenset({Role.ADMIN.value}))
    rule_resp = guard_client.post(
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
        headers=_headers(key="guard-rule-create"),
    )
    assert rule_resp.status_code == 201
    rule_id = rule_resp.json()["id"]
    verify_resp = guard_client.post(
        f"/api/v1/hr/payroll-rules/{rule_id}/verify",
        json={"comment": "守卫测试核实", "expectedVersion": 1},
        headers=_headers(key="guard-rule-verify"),
    )
    assert verify_resp.status_code == 200

    ded_resp = guard_client.post(
        "/api/v1/hr/tax-deductions",
        json={
            "employeeId": emp1_id,
            "category": "child_education",
            "monthlyAmount": {"amountMinor": to_amount_minor(Decimal("2000")), "currency": "CNY"},
            "effectiveFrom": "2026-01-01",
        },
        headers=_headers(key="guard-ded-create"),
    )
    assert ded_resp.status_code == 201
    assert guard_client.get("/api/v1/hr/tax-deductions").status_code == 200

    calc_resp = guard_client.post(
        "/api/v1/hr/payroll-runs/calculate",
        json={"period": "2026-11", "ruleId": rule_id, "employeeIds": [emp1_id, emp2_id]},
        headers=_headers(key="guard-calc-run"),
    )
    assert calc_resp.status_code == 200
    run_id = calc_resp.json()["id"]

    assert guard_client.get("/api/v1/hr/payroll-runs").status_code == 200
    assert guard_client.get(f"/api/v1/hr/payroll-runs/{run_id}").status_code == 200

    _use_principal(guard_client, hr_review_id, roles=frozenset({Role.ADMIN.value}))
    review_resp = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/review",
        json={"reviewReason": "复核通过", "expectedVersion": 1},
        headers=_headers(key="guard-review-run"),
    )
    assert review_resp.status_code == 200
    submit_resp = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/submit",
        json={"comment": "提交审批", "expectedVersion": 2},
        headers=_headers(key="guard-submit-run"),
    )
    assert submit_resp.status_code == 200
    approval_id = submit_resp.json()["approvalId"]

    _use_principal(
        guard_client, finance_id, roles=frozenset({Role.FINANCE.value, "finance_manager"})
    )
    approve_resp = guard_client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "comment": "同意发薪"},
        headers=_headers(key="guard-approve-run"),
    )
    assert approve_resp.status_code == 200

    # 发布前：即使已批准但未 publish-payslips，本人工资条也必须为空
    _use_principal(guard_client, emp1_user_id, roles=frozenset())
    mine_before_emp1 = guard_client.get("/api/v1/hr/payslips/mine")
    assert mine_before_emp1.status_code == 200
    assert mine_before_emp1.json()["total"] == 0
    assert mine_before_emp1.json()["items"] == []

    # 正式发布工资条
    _use_principal(
        guard_client, finance_id, roles=frozenset({Role.FINANCE.value, "finance_manager"})
    )
    pub_resp = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/publish-payslips",
        json={"expectedVersion": 4},
        headers=_headers(key="guard-publish-slips"),
    )
    assert pub_resp.status_code == 200, pub_resp.text

    # 发布后：员工甲与员工乙仅见本人已发布工资条
    _use_principal(guard_client, emp1_user_id, roles=frozenset())
    mine_emp1 = guard_client.get("/api/v1/hr/payslips/mine")
    assert mine_emp1.status_code == 200
    assert mine_emp1.json()["total"] == 1
    assert mine_emp1.json()["items"][0]["employeeId"] == emp1_id
    assert mine_emp1.json()["items"][0]["status"] == "published"

    _use_principal(guard_client, emp2_user_id, roles=frozenset())
    mine_emp2 = guard_client.get("/api/v1/hr/payslips/mine")
    assert mine_emp2.status_code == 200
    assert mine_emp2.json()["total"] == 1
    assert mine_emp2.json()["items"][0]["employeeId"] == emp2_id
    assert mine_emp2.json()["items"][0]["status"] == "published"

    # 校验 5 个敏感读接口均已写入 AuditLog（sensitiveRead=True）且审计链完整
    expected_sensitive_actions = (
        ("Employee", "Employee.get"),
        ("TaxDeduction", "TaxDeduction.list"),
        ("PayrollRun", "PayrollRun.list"),
        ("PayrollRun", "PayrollRun.get"),
        ("Payslip", "Payslip.read_mine"),
    )
    with Session(engine) as session:
        for entity_type, action_name in expected_sensitive_actions:
            rows = list(
                session.scalars(
                    select(AuditLog).where(
                        AuditLog.entity_type == entity_type,
                        AuditLog.action == action_name,
                    )
                )
            )
            assert len(rows) >= 1, f"缺少敏感读审计: {entity_type}.{action_name}"
            assert all(
                isinstance(r.diff_json, dict) and r.diff_json.get("sensitiveRead") is True
                for r in rows
            )
        assert verify_chain(session).ok is True


def test_hr_payroll_unverified_rule_sod_and_publish_approval_guard(
    guard_client: TestClient,
) -> None:
    """2b. 验证未核实规则 422、算薪人/复核人 SoD 禁自审、无已批准 Approval 禁止发布工资条。"""
    engine = _engine(guard_client)
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        hr_calc_user = _seed_user(
            session,
            "guard-sod-calc",
            Role.ADMIN,
            Role.FINANCE,
            extra_permissions=("approval:approve", "approval:read"),
        )
        hr_review_user = _seed_user(
            session,
            "guard-sod-review",
            Role.ADMIN,
            Role.FINANCE,
            extra_permissions=("approval:approve", "approval:read"),
        )
        finance_user = _seed_user(
            session,
            "guard-sod-fin",
            Role.FINANCE,
            "finance_manager",
            extra_permissions=("approval:approve", "approval:read", "salary_slip:approve"),
        )
        emp_user = _seed_user(session, "guard-sod-emp")
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="payrollrun",
                version=1,
                enabled=True,
                steps_json=[{"kind": "role", "role": Role.FINANCE.value}],
                updated_at=now,
            )
        )
        hr_calc_id = hr_calc_user.id
        hr_review_id = hr_review_user.id
        finance_id = finance_user.id
        emp_user_id = emp_user.id

    _use_principal(
        guard_client, hr_calc_id, roles=frozenset({Role.ADMIN.value, Role.FINANCE.value})
    )
    emp_resp = guard_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-SOD-1",
            "userId": str(emp_user_id),
            "name": "红线员工",
            "departmentCode": "dept_default",
            "employmentStatus": "active",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("16000")), "currency": "CNY"},
        },
        headers=_headers(key="sod-emp-1"),
    )
    assert emp_resp.status_code == 201
    emp_id = emp_resp.json()["id"]

    # 1) 尚无已核实规则时，按城市算薪必须报 422 UNVERIFIED_RULE_VERSION
    no_rule_calc = guard_client.post(
        "/api/v1/hr/payroll-runs/calculate",
        json={"period": "2026-11", "city": "SZ"},
        headers=_headers(key="sod-no-rule"),
    )
    assert no_rule_calc.status_code == 422
    assert no_rule_calc.json()["code"] == "UNVERIFIED_RULE_VERSION"

    # 创建未核实规则并指定 ruleId 算薪，同样必须报 422 UNVERIFIED_RULE_VERSION
    rule_resp = guard_client.post(
        "/api/v1/hr/payroll-rules",
        json={
            "city": "SZ",
            "effectiveFrom": "2026-01-01",
            "pensionRate": "0.08",
            "medicalRate": "0.02",
            "unemploymentRate": "0.005",
            "housingFundRate": "0.07",
            "baseMinAmount": "5000",
            "baseMaxAmount": "30000",
            "taxThresholdAmount": "5000",
        },
        headers=_headers(key="sod-rule-create"),
    )
    assert rule_resp.status_code == 201
    rule_id = rule_resp.json()["id"]

    unverified_calc = guard_client.post(
        "/api/v1/hr/payroll-runs/calculate",
        json={"period": "2026-11", "ruleId": rule_id},
        headers=_headers(key="sod-unverified-calc"),
    )
    assert unverified_calc.status_code == 422
    assert unverified_calc.json()["code"] == "UNVERIFIED_RULE_VERSION"

    # 核实规则并算薪
    assert (
        guard_client.post(
            f"/api/v1/hr/payroll-rules/{rule_id}/verify",
            json={"comment": "核实", "expectedVersion": 1},
            headers=_headers(key="sod-rule-verify"),
        ).status_code
        == 200
    )
    calc_resp = guard_client.post(
        "/api/v1/hr/payroll-runs/calculate",
        json={"period": "2026-11", "ruleId": rule_id, "employeeIds": [emp_id]},
        headers=_headers(key="sod-calc-ok"),
    )
    assert calc_resp.status_code == 200
    run_id = calc_resp.json()["id"]

    # 2) 未提交审批前禁止 publish-payslips -> 409 APPROVAL_REQUIRED
    _use_principal(
        guard_client, finance_id, roles=frozenset({Role.FINANCE.value, "finance_manager"})
    )
    pub_no_submit = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/publish-payslips",
        json={"expectedVersion": 1},
        headers=_headers(key="sod-pub-no-submit"),
    )
    assert pub_no_submit.status_code == 409
    assert pub_no_submit.json()["code"] == "APPROVAL_REQUIRED"

    # 复核（由 hr_review 独立角色复核）
    _use_principal(
        guard_client, hr_review_id, roles=frozenset({Role.ADMIN.value, Role.FINANCE.value})
    )
    review_resp = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/review",
        json={"reviewReason": "复核确认", "expectedVersion": 1},
        headers=_headers(key="sod-review-ok"),
    )
    assert review_resp.status_code == 200

    # 复核后、提交前仍禁止 publish-payslips
    _use_principal(
        guard_client, finance_id, roles=frozenset({Role.FINANCE.value, "finance_manager"})
    )
    pub_reviewed_only = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/publish-payslips",
        json={"expectedVersion": 2},
        headers=_headers(key="sod-pub-reviewed-only"),
    )
    assert pub_reviewed_only.status_code == 409
    assert pub_reviewed_only.json()["code"] == "APPROVAL_REQUIRED"

    # 提交审批
    _use_principal(
        guard_client, hr_review_id, roles=frozenset({Role.ADMIN.value, Role.FINANCE.value})
    )
    sub_resp = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/submit",
        json={"comment": "提交财务审批", "expectedVersion": 2},
        headers=_headers(key="sod-submit-ok"),
    )
    assert sub_resp.status_code == 200
    approval_id = sub_resp.json()["approvalId"]

    # 审批处于 pending（未批准）时禁止 publish-payslips -> 409 APPROVAL_REQUIRED
    _use_principal(
        guard_client, finance_id, roles=frozenset({Role.FINANCE.value, "finance_manager"})
    )
    pub_pending = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/publish-payslips",
        json={"expectedVersion": 3},
        headers=_headers(key="sod-pub-pending"),
    )
    assert pub_pending.status_code == 409
    assert pub_pending.json()["code"] == "APPROVAL_REQUIRED"

    # 3) SoD 禁自审：算薪人尝试审批本人算薪批次被拒；复核人/提交人尝试自审被拒
    _use_principal(
        guard_client, hr_calc_id, roles=frozenset({Role.ADMIN.value, Role.FINANCE.value})
    )
    calc_self_approve = guard_client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "comment": "算薪人越权审批"},
        headers=_headers(key="sod-calc-self-approve"),
    )
    assert calc_self_approve.status_code in {403, 404}
    assert calc_self_approve.json()["code"] in {"FORBIDDEN", "SOD_VIOLATION"}

    _use_principal(
        guard_client, hr_review_id, roles=frozenset({Role.ADMIN.value, Role.FINANCE.value})
    )
    review_self_approve = guard_client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "approve", "comment": "复核人越权审批"},
        headers=_headers(key="sod-review-self-approve"),
    )
    assert review_self_approve.status_code in {403, 404}
    assert review_self_approve.json()["code"] in {"FORBIDDEN", "SOD_VIOLATION"}

    with Session(engine) as session:
        app_row = session.get(Approval, UUID(approval_id))
        run_row = session.get(HrPayrollRun, UUID(run_id))
        assert app_row is not None and app_row.state == "pending"
        assert run_row is not None and run_row.status == "pending"

    # 4) 审批被驳回（rejected）后也绝不允许 publish-payslips -> 409 APPROVAL_REQUIRED
    _use_principal(
        guard_client, finance_id, roles=frozenset({Role.FINANCE.value, "finance_manager"})
    )
    reject_resp = guard_client.post(
        f"/api/v1/approvals/{approval_id}/decide",
        json={"decision": "reject", "comment": "金额待复核"},
        headers=_headers(key="sod-fin-reject"),
    )
    assert reject_resp.status_code == 200
    assert reject_resp.json()["status"] == "rejected"

    pub_rejected = guard_client.post(
        f"/api/v1/hr/payroll-runs/{run_id}/publish-payslips",
        json={"expectedVersion": 3},
        headers=_headers(key="sod-pub-rejected"),
    )
    assert pub_rejected.status_code == 409
    assert pub_rejected.json()["code"] == "APPROVAL_REQUIRED"


def test_hr_employee_resign_cascade_revokes_user_session_delegation_im_and_assets(
    guard_client: TestClient,
) -> None:
    """2c. 验证员工离职同事务停用账号、吊销会话/委托、解绑 IM 与回收资产。"""
    engine = _engine(guard_client)
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        admin = _seed_user(session, "guard-resign-admin", Role.ADMIN)
        emp_user = _seed_user(
            session,
            "guard-resign-emp",
            Role.OPERATOR,
            extra_permissions=("integration:read",),
        )
        admin_id = admin.id
        emp_user_id = emp_user.id

    # 为员工创建真实会话、IM OAuth 绑定，并准备委托与固定资产
    emp_csrf = _login(guard_client, "guard-resign-emp")
    start_im = guard_client.post(
        "/api/v1/im/bindings/feishu/start",
        json={},
        headers=_headers(emp_csrf, "resign-im-start"),
    )
    assert start_im.status_code == 200, start_im.text
    oauth_state = start_im.json()["state"]
    oauth_cb = guard_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": oauth_state, "externalUserId": "ext-resign-emp-1"},
        follow_redirects=False,
    )
    assert oauth_cb.status_code == 302
    assert guard_client.get("/api/v1/im/bindings/me").status_code == 200
    emp_cookies = dict(guard_client.cookies)
    guard_client.cookies.clear()

    # 管理员创建在职员工并挂载 Delegation 与 OfficeAsset
    _use_principal(guard_client, admin_id, roles=frozenset({Role.ADMIN.value}))
    emp_resp = guard_client.post(
        "/api/v1/hr/employees",
        json={
            "employeeNo": "EMP-RESIGN-1",
            "userId": str(emp_user_id),
            "name": "离职测试员工",
            "departmentCode": "dept_default",
            "employmentStatus": "active",
            "baseSalary": {"amountMinor": to_amount_minor(Decimal("11000")), "currency": "CNY"},
        },
        headers=_headers(key="resign-emp-create"),
    )
    assert emp_resp.status_code == 201, emp_resp.text
    emp_id = emp_resp.json()["id"]

    delegation_id = uuid4()
    asset_id = uuid4()
    with Session(engine) as session, session.begin():
        sess_row = session.scalar(
            select(UserSession).where(
                UserSession.user_id == emp_user_id,
                UserSession.revoked_at.is_(None),
            )
        )
        assert sess_row is not None
        session_id = sess_row.id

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
            OfficeAsset(
                id=asset_id,
                asset_code="AST-RESIGN-01",
                name="测试笔记本",
                category="laptop",
                currency="CNY",
                purchase_amount=Decimal("12000.0000"),
                status="assigned",
                holder_employee_id=UUID(emp_id),
                checked_out_at=now,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )

    # 触发离职状态流转
    resign_resp = guard_client.post(
        f"/api/v1/hr/employees/{emp_id}/status",
        json={"status": "resigned", "expectedVersion": 1},
        headers=_headers(key="resign-emp-status"),
    )
    assert resign_resp.status_code == 200, resign_resp.text
    assert resign_resp.json()["employmentStatus"] == "resigned"
    cleanup = resign_resp.json()["offboardCleanup"]
    assert cleanup["deactivatedUser"] is True
    assert cleanup["revokedSessionCount"] == 1
    assert cleanup["revokedDelegationCount"] == 1
    assert cleanup["unboundImCount"] == 1
    assert cleanup["reclaimedAssetCount"] == 1

    with Session(engine) as session:
        user_row = session.get(AppUser, emp_user_id)
        revoked_sess = session.get(UserSession, session_id)
        revoked_del = session.get(Delegation, delegation_id)
        unbound_im = session.scalar(
            select(ImBinding).where(
                ImBinding.user_id == emp_user_id,
                ImBinding.channel == "feishu",
            )
        )
        reclaimed_asset = session.get(OfficeAsset, asset_id)

        assert user_row is not None and user_row.is_active is False
        assert revoked_sess is not None and revoked_sess.revoked_at is not None
        assert revoked_del is not None and revoked_del.status == "revoked"
        assert revoked_del.revoke_reason == "employee_resigned"
        assert (
            unbound_im is not None
            and unbound_im.status == "unbound"
            and unbound_im.unbound_at is not None
        )
        assert (
            reclaimed_asset is not None
            and reclaimed_asset.status == "idle"
            and reclaimed_asset.holder_employee_id is None
            and reclaimed_asset.checked_out_at is None
        )

    # 清除 override 后验证原会话与再登录全部失效
    _app(guard_client).dependency_overrides.pop(get_principal, None)
    for cookie_name, cookie_val in emp_cookies.items():
        guard_client.cookies.set(cookie_name, cookie_val)
    assert guard_client.get("/api/v1/im/bindings/me").status_code == 401
    guard_client.cookies.clear()
    relogin = guard_client.post(
        "/api/v1/auth/login",
        json={"username": "guard-resign-emp", "password": _TEST_PASSWORD},
    )
    assert relogin.status_code in {401, 403}


def test_im_callback_five_gates_security_chain_and_nonce_replay(
    guard_client: TestClient,
) -> None:
    """3. 验证 IM 回调五重门控拦截、SecurityEvent 哈希链与 nonce 幂等重放/篡改 409。"""
    engine = _engine(guard_client)
    feishu_secret = "feishu-guard-callback-secret-001"
    now = datetime.now(UTC)

    with Session(engine) as session, session.begin():
        admin = _seed_user(session, "guard-cb-admin", Role.ADMIN)
        submitter = _seed_user(
            session, "guard-cb-sub", Role.OPERATOR, extra_permissions=("sku_cost:write",)
        )
        active_approver = _seed_user(
            session,
            "guard-cb-fin",
            Role.FINANCE,
            extra_permissions=("integration:read",),
        )
        inactive_approver = _seed_user(
            session,
            "guard-cb-inactive",
            Role.FINANCE,
            active=False,
            extra_permissions=("integration:read",),
        )
        normal_approval = _create_pending_skucost_approval(
            session, submitter_id=submitter.id, amount_minor=to_amount_minor(Decimal("12000"))
        )
        large_approval = _create_pending_skucost_approval(
            session, submitter_id=submitter.id, amount_minor=to_amount_minor(Decimal("90000"))
        )
        normal_id = str(normal_approval.id)
        normal_hash = str(normal_approval.payload_hash)
        normal_target = normal_approval.target_id
        large_id = str(large_approval.id)
        large_hash = str(large_approval.payload_hash)
        inactive_user_id = inactive_approver.id
        _ = (admin.id, active_approver.id)

    # 管理员配置 IM 审批及回调密钥
    admin_csrf = _login(guard_client, "guard-cb-admin")
    cfg_resp = guard_client.put(
        "/api/v1/im/approval-settings",
        json={
            "enabled": True,
            "allowedTypes": ["skucost"],
            "channels": ["feishu"],
            "cardTtlMinutes": 1440,
            "currency": "CNY",
            "webOnlyThresholdAmount": "50000",
            "callbackSecrets": {"feishu": feishu_secret},
            "expectedVersion": 0,
        },
        headers=_headers(admin_csrf, "guard-cb-cfg"),
    )
    assert cfg_resp.status_code == 200, cfg_resp.text
    guard_client.cookies.clear()

    # 在职财务通过 OAuth 完成飞书绑定
    fin_csrf = _login(guard_client, "guard-cb-fin")
    start_resp = guard_client.post(
        "/api/v1/im/bindings/feishu/start",
        json={},
        headers=_headers(fin_csrf, "guard-cb-bind-start"),
    )
    assert start_resp.status_code == 200
    cb_oauth = guard_client.get(
        "/api/v1/im/bindings/feishu/oauth-callback",
        params={"state": start_resp.json()["state"], "externalUserId": "ext-fin-active"},
        follow_redirects=False,
    )
    assert cb_oauth.status_code == 302
    guard_client.cookies.clear()

    # 准备已停用离职员工的残留 IM 绑定记录（测试门控对停用用户绑定的直接拦截）
    with Session(engine) as session, session.begin():
        session.add(
            ImBinding(
                id=uuid4(),
                user_id=inactive_user_id,
                channel="feishu",
                external_user_id="ext-fin-inactive",
                oauth_state=None,
                status="bound",
                bound_at=now,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )

    now_ts = int(datetime.now(UTC).timestamp())

    def assert_rejected_and_logged(
        *,
        payload: dict[str, Any],
        expected_status: int,
        expected_reason: str,
        expected_code: str | None = None,
    ) -> None:
        with Session(engine) as s_before:
            before_count = int(s_before.scalar(select(func.count(SecurityEvent.id))) or 0)
        resp = guard_client.post("/api/v1/im/callbacks/feishu", json=payload)
        assert resp.status_code == expected_status, resp.text
        if expected_code is not None:
            assert resp.json()["code"] == expected_code
        with Session(engine) as s_after:
            events = list(s_after.scalars(select(SecurityEvent).order_by(SecurityEvent.seq)))
            assert len(events) == before_count + 1
            latest = events[-1]
            assert latest.event == SecurityEventName.PERMISSION_DENIED.value
            assert latest.detail_json is not None
            assert latest.detail_json["reason"] == expected_reason
            assert verify_security_chain(s_after) is True

    # 门控 1: 错误签名
    assert_rejected_and_logged(
        payload=_signed_callback_body(
            channel="feishu",
            secret="wrong-callback-secret",
            approval_id=normal_id,
            external_user_id="ext-fin-active",
            decision="approve",
            content_hash=normal_hash,
            nonce="guard-nonce-bad-sig",
            timestamp=now_ts,
        ),
        expected_status=403,
        expected_reason="invalid_signature",
    )

    # 门控 2: 过期时间戳 (>300s，包括过去与未来偏移)
    assert_rejected_and_logged(
        payload=_signed_callback_body(
            channel="feishu",
            secret=feishu_secret,
            approval_id=normal_id,
            external_user_id="ext-fin-active",
            decision="approve",
            content_hash=normal_hash,
            nonce="guard-nonce-expired-past",
            timestamp=now_ts - 301,
        ),
        expected_status=403,
        expected_reason="timestamp_expired",
    )
    assert_rejected_and_logged(
        payload=_signed_callback_body(
            channel="feishu",
            secret=feishu_secret,
            approval_id=normal_id,
            external_user_id="ext-fin-active",
            decision="approve",
            content_hash=normal_hash,
            nonce="guard-nonce-expired-future",
            timestamp=now_ts + 301,
        ),
        expected_status=403,
        expected_reason="timestamp_expired",
    )

    # 门控 3: 未绑定外部账号
    assert_rejected_and_logged(
        payload=_signed_callback_body(
            channel="feishu",
            secret=feishu_secret,
            approval_id=normal_id,
            external_user_id="ext-unbound-stranger",
            decision="approve",
            content_hash=normal_hash,
            nonce="guard-nonce-unbound",
            timestamp=now_ts,
        ),
        expected_status=403,
        expected_reason="im_binding_not_found",
    )

    # 门控 4: 已停用离职员工绑定
    assert_rejected_and_logged(
        payload=_signed_callback_body(
            channel="feishu",
            secret=feishu_secret,
            approval_id=normal_id,
            external_user_id="ext-fin-inactive",
            decision="approve",
            content_hash=normal_hash,
            nonce="guard-nonce-inactive",
            timestamp=now_ts,
        ),
        expected_status=403,
        expected_reason="bound_user_inactive",
    )

    # 门控 5: 超额 (> web_only_threshold_amount = 50000)
    assert_rejected_and_logged(
        payload=_signed_callback_body(
            channel="feishu",
            secret=feishu_secret,
            approval_id=large_id,
            external_user_id="ext-fin-active",
            decision="approve",
            content_hash=large_hash,
            nonce="guard-nonce-large",
            timestamp=now_ts,
        ),
        expected_status=403,
        expected_reason="web_only_threshold_exceeded",
        expected_code="AMOUNT_LIMIT_EXCEEDED",
    )

    # 门控 6: 篡改 contentHash
    assert_rejected_and_logged(
        payload=_signed_callback_body(
            channel="feishu",
            secret=feishu_secret,
            approval_id=normal_id,
            external_user_id="ext-fin-active",
            decision="approve",
            content_hash="a" * 64,
            nonce="guard-nonce-tamper-hash",
            timestamp=now_ts,
        ),
        expected_status=409,
        expected_reason="payload_hash_mismatch",
        expected_code="PAYLOAD_HASH_MISMATCH",
    )

    # 正常回调通过并完成审批生效
    ok_payload = _signed_callback_body(
        channel="feishu",
        secret=feishu_secret,
        approval_id=normal_id,
        external_user_id="ext-fin-active",
        decision="approve",
        content_hash=normal_hash,
        nonce="guard-nonce-ok-1",
        timestamp=now_ts,
    )
    ok_resp = guard_client.post("/api/v1/im/callbacks/feishu", json=ok_payload)
    assert ok_resp.status_code == 200, ok_resp.text
    ok_data = ok_resp.json()
    assert ok_data["replayed"] is False
    assert ok_data["status"] == "approved"
    assert ok_data["applied"] is True

    with Session(engine) as session:
        sku_cost = session.get(SkuCost, UUID(normal_target))
        assert sku_cost is not None
        assert sku_cost.unit_cost == Decimal("12000.0000")

    # 重复 nonce 原样重放：返回首次结果且绝不二次触发审批
    with patch.object(
        ApprovalGatewayImpl,
        "decide",
        side_effect=AssertionError("重复 nonce 重放禁止二次触发 ApprovalGatewayImpl.decide"),
    ):
        replay_resp = guard_client.post("/api/v1/im/callbacks/feishu", json=ok_payload)
        assert replay_resp.status_code == 200, replay_resp.text
        replay_data = replay_resp.json()
        assert replay_data["replayed"] is True
        assert replay_data["approvalId"] == normal_id
        assert replay_data["decision"] == "approve"
        assert replay_data["status"] == "approved"
        assert replay_data["applied"] is True

    # 同 nonce 篡改参数返回 409 IDEMPOTENCY_REPLAY_MISMATCH 并写入 SecurityEvent
    assert_rejected_and_logged(
        payload=_signed_callback_body(
            channel="feishu",
            secret=feishu_secret,
            approval_id=normal_id,
            external_user_id="ext-fin-active",
            decision="reject",
            content_hash=normal_hash,
            nonce="guard-nonce-ok-1",
            timestamp=now_ts,
        ),
        expected_status=409,
        expected_reason="replay_payload_mismatch",
        expected_code="IDEMPOTENCY_REPLAY_MISMATCH",
    )

    with Session(engine) as session:
        replay_rows = list(
            session.scalars(
                select(ImCallbackReplay).where(
                    ImCallbackReplay.channel == "feishu",
                    ImCallbackReplay.nonce == "guard-nonce-ok-1",
                )
            )
        )
        assert len(replay_rows) == 1
        approve_audits = list(
            session.scalars(
                select(AuditLog).where(
                    AuditLog.approval_id == UUID(normal_id),
                    AuditLog.action == "approval.approve",
                )
            )
        )
        assert len(approve_audits) == 1
        assert verify_security_chain(session) is True
        assert verify_chain(session).ok is True
