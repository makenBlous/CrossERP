"""Stage 5B 底座单元测试: 费用数据范围解析与 3 个新实体的 24h 撤销注册."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine

from crosserp.api.errors import APIError, ErrorCode
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.migrate import upgrade_head
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    ExpenseClaim,
    ExportRebateCase,
    IamDataScopeRule,
    IamRole,
    Notification,
    StockCount,
    StockCountLine,
    Store,
    TravelRequest,
    TwinDrift,
    UserRole,
    Voucher,
    VoucherLine,
    Warehouse,
)
from crosserp.db.session import session_scope
from crosserp.exp.scope import (
    ExpScope,
    apply_exp_scope,
    ensure_claim_pay_scope,
    ensure_exp_record_visible,
    ensure_exp_record_writable,
    exp_scope_allows_row,
    resolve_exp_scope,
)
from crosserp.iam.service import IAMService
from crosserp.platform.permissions import DefaultPermissionService
from crosserp.platform.principal import Principal


class _StubPermissionService:
    """只实现 data_scope_filter 的最小替身, 用于验证支付账户等规则解析."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def require(self, principal: Principal, permission: str, resource: Any = None) -> None:
        return

    def data_scope_filter(self, principal: Principal, entity: str) -> dict[str, Any]:
        return dict(self.payload)

    def store_scope(self, principal: Principal, entity: str) -> Any:
        raise AssertionError("exp/scope 不应调用 store_scope")

    def warehouse_scope(self, principal: Principal, entity: str) -> Any:
        raise AssertionError("exp/scope 不应调用 warehouse_scope")

    def period_scope(self, principal: Principal, entity: str) -> Any:
        raise AssertionError("exp/scope 不应调用 period_scope")

    def legal_entity_scope(self, principal: Principal, entity: str) -> Any:
        raise AssertionError("exp/scope 不应调用 legal_entity_scope")

    def serialize(
        self, principal: Principal, record: dict[str, Any], field_permissions: dict[str, str]
    ) -> dict[str, Any]:
        return dict(record)

    def current_permissions(self, principal: Principal) -> frozenset[str]:
        return frozenset()


def _seed_user_with_role(session: Any, username: str, role_slug: str) -> Principal:
    user = create_user(session, username=username, password="S5b-base-test-password-1")
    session.add(UserRole(user_id=user.id, role=role_slug, granted_at=datetime.now(UTC)))
    session.flush()
    return Principal(user_id=user.id, roles=frozenset({role_slug}))


def test_exp_scope_roles_and_fail_closed(engine: Engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    now = datetime.now(UTC)

    with session_scope(engine) as session:
        owner_p = _seed_user_with_role(session, "s5b-owner", "owner_manager")
        dept_mgr_p = _seed_user_with_role(session, "s5b-dept", "department_manager")
        emp_a_p = _seed_user_with_role(session, "s5b-emp-a", "employee")
        emp_b_p = _seed_user_with_role(session, "s5b-emp-b", "employee")
        cashier_p = _seed_user_with_role(session, "s5b-cashier", "cashier")
        hr_p = _seed_user_with_role(session, "s5b-hr", "hr_admin")

        assert emp_a_p.effective_user_id is not None
        assert emp_b_p.effective_user_id is not None
        assert dept_mgr_p.effective_user_id is not None

        c_default_a = ExpenseClaim(
            employee_id=emp_a_p.effective_user_id,
            department="dept_default",
            status="draft",
            currency="CNY",
            total=Decimal("100.0000"),
            lines_json=[],
            attachments_json=[],
            origin="human",
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        c_other_b = ExpenseClaim(
            employee_id=emp_b_p.effective_user_id,
            department="dept_other",
            status="approved",
            currency="CNY",
            total=Decimal("200.0000"),
            lines_json=[],
            attachments_json=[],
            origin="human",
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        c_other_mgr = ExpenseClaim(
            employee_id=dept_mgr_p.effective_user_id,
            department="dept_other",
            status="draft",
            currency="CNY",
            total=Decimal("50.0000"),
            lines_json=[],
            attachments_json=[],
            origin="human",
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        session.add_all([c_default_a, c_other_b, c_other_mgr])
        session.flush()
        id_default_a = c_default_a.id
        id_other_b = c_other_b.id
        id_other_mgr = c_other_mgr.id

    perm = DefaultPermissionService(IAMService(engine))

    # 1. all 角色: 全部可见可写, 且允许打款
    owner_scope = resolve_exp_scope(perm, owner_p, "ExpenseClaim")
    assert owner_scope.allow_all is True
    assert exp_scope_allows_row(
        owner_scope, employee_id=emp_b_p.effective_user_id, department="dept_other"
    )
    ensure_claim_pay_scope(owner_scope)

    # 2. department 角色: 默认 dept_default + 本人单据可见可写; dept_other 他人单据 404/403
    dept_scope = resolve_exp_scope(perm, dept_mgr_p, "ExpenseClaim")
    assert dept_scope.allow_all is False
    assert dept_scope.departments == frozenset({"dept_default"})
    assert dept_scope.allow_self is True
    ensure_exp_record_visible(
        dept_scope, employee_id=emp_a_p.effective_user_id, department="dept_default"
    )
    ensure_exp_record_visible(
        dept_scope, employee_id=dept_mgr_p.effective_user_id, department="dept_other"
    )
    with pytest.raises(APIError) as vis_exc:
        ensure_exp_record_visible(
            dept_scope, employee_id=emp_b_p.effective_user_id, department="dept_other"
        )
    assert vis_exc.value.status_code == 404
    with pytest.raises(APIError) as write_exc:
        ensure_exp_record_writable(
            dept_scope, employee_id=emp_b_p.effective_user_id, department="dept_other"
        )
    assert write_exc.value.status_code == 403
    assert write_exc.value.code == ErrorCode.DATA_SCOPE_DENIED
    with pytest.raises(APIError) as pay_exc:
        ensure_claim_pay_scope(dept_scope)
    assert pay_exc.value.status_code == 403
    assert pay_exc.value.code == ErrorCode.DATA_SCOPE_DENIED

    # 3. self 角色: 仅本人单据
    emp_scope = resolve_exp_scope(perm, emp_a_p, "ExpenseClaim")
    assert emp_scope.allow_self is True
    assert emp_scope.departments == frozenset()
    ensure_exp_record_writable(
        emp_scope, employee_id=emp_a_p.effective_user_id, department="dept_default"
    )
    with pytest.raises(APIError) as emp_vis_exc:
        ensure_exp_record_visible(
            emp_scope, employee_id=emp_b_p.effective_user_id, department="dept_default"
        )
    assert emp_vis_exc.value.status_code == 404

    # 4. cashier(paymentAccount): 仅放行 ensure_claim_pay_scope, 普通读写均拒绝
    cashier_scope = resolve_exp_scope(
        perm, cashier_p, "ExpenseClaim", permission="payment_entry:submit"
    )
    assert cashier_scope.allow_payment_account is True
    ensure_claim_pay_scope(cashier_scope)
    assert not exp_scope_allows_row(
        cashier_scope, employee_id=emp_a_p.effective_user_id, department="dept_default"
    )
    with pytest.raises(APIError) as cashier_write_exc:
        ensure_exp_record_writable(
            cashier_scope, employee_id=emp_a_p.effective_user_id, department="dept_default"
        )
    assert cashier_write_exc.value.status_code == 403

    # 5. 其他维度(如 hr_admin 的 employees)失败关闭
    hr_scope = resolve_exp_scope(perm, hr_p, "ExpenseClaim")
    assert hr_scope.allow_all is False
    assert hr_scope.allow_self is False
    assert hr_scope.departments == frozenset()
    with pytest.raises(APIError) as hr_vis_exc:
        ensure_exp_record_visible(
            hr_scope, employee_id=hr_p.effective_user_id, department="dept_default"
        )
    assert hr_vis_exc.value.status_code == 404
    with pytest.raises(APIError) as hr_pay_exc:
        ensure_claim_pay_scope(hr_scope)
    assert hr_pay_exc.value.status_code == 403

    # 6. apply_exp_scope SQL 过滤验证
    with session_scope(engine) as session:
        dept_ids = list(
            session.scalars(
                apply_exp_scope(
                    select(ExpenseClaim.id),
                    dept_scope,
                    employee_col=ExpenseClaim.employee_id,
                    department_col=ExpenseClaim.department,
                )
            )
        )
        assert set(dept_ids) == {id_default_a, id_other_mgr}
        emp_ids = list(
            session.scalars(
                apply_exp_scope(
                    select(ExpenseClaim.id),
                    emp_scope,
                    employee_col=ExpenseClaim.employee_id,
                    department_col=ExpenseClaim.department,
                )
            )
        )
        assert set(emp_ids) == {id_default_a}
        owner_ids = list(
            session.scalars(
                apply_exp_scope(
                    select(ExpenseClaim.id),
                    owner_scope,
                    employee_col=ExpenseClaim.employee_id,
                    department_col=ExpenseClaim.department,
                )
            )
        )
        assert set(owner_ids) == {id_default_a, id_other_b, id_other_mgr}
        hr_ids = list(
            session.scalars(
                apply_exp_scope(
                    select(ExpenseClaim.id),
                    hr_scope,
                    employee_col=ExpenseClaim.employee_id,
                    department_col=ExpenseClaim.department,
                )
            )
        )
        assert hr_ids == []

    # 7. IamDataScopeRule 自定义 filters["department"] 覆盖默认 dept_default
    with session_scope(engine) as session:
        dept_role = session.scalar(select(IamRole).where(IamRole.slug == "department_manager"))
        assert dept_role is not None
        session.add(
            IamDataScopeRule(
                name="dept-sales-only",
                entity="ExpenseClaim",
                scope_type="department",
                values=["dept_sales"],
                role_id=dept_role.id,
                updated_at=now,
            )
        )
    perm_custom = DefaultPermissionService(IAMService(engine))
    custom_dept_scope = resolve_exp_scope(perm_custom, dept_mgr_p, "ExpenseClaim")
    assert custom_dept_scope.departments == frozenset({"dept_sales"})
    assert exp_scope_allows_row(
        custom_dept_scope, employee_id=emp_b_p.effective_user_id, department="dept_sales"
    )
    assert not exp_scope_allows_row(
        custom_dept_scope, employee_id=emp_a_p.effective_user_id, department="dept_default"
    )


def test_exp_scope_payment_account_filter_and_stub() -> None:
    uid = uuid4()
    principal = Principal(user_id=uid, roles=frozenset({"cashier"}))
    stub = _StubPermissionService(
        {
            "entity": "ExpenseClaim",
            "scopes": ["paymentAccount"],
            "filters": {"paymentAccount": ["bank_cny_01"]},
        }
    )
    scope: ExpScope = resolve_exp_scope(stub, principal, "ExpenseClaim")
    ensure_claim_pay_scope(scope, payment_account="bank_cny_01")
    with pytest.raises(APIError) as exc_info:
        ensure_claim_pay_scope(scope, payment_account="bank_cny_02")
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == ErrorCode.DATA_SCOPE_DENIED


def test_undo_restore_export_rebate_case(engine: Engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    now = datetime.now(UTC)

    assert CATALOG_UNDO_RESTORE.supports("ExportRebateCase")
    with session_scope(engine) as session:
        case = ExportRebateCase(
            case_no="ERC-001",
            currency="CNY",
            rebate_amount=Decimal("500.0000"),
            docs_json=[{"docType": "customs", "fileId": str(uuid4())}],
            completeness="complete",
            status="complete",
            validation_summary_json={"missing": []},
            version=2,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        filed_case = ExportRebateCase(
            case_no="ERC-002",
            currency="CNY",
            rebate_amount=Decimal("600.0000"),
            docs_json=[{"docType": "invoice", "fileId": str(uuid4())}],
            completeness="complete",
            status="filed",
            validation_summary_json={"missing": []},
            version=3,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        session.add_all([case, filed_case])
        session.flush()

        CATALOG_UNDO_RESTORE.restore(
            session,
            "ExportRebateCase",
            str(case.id),
            {
                "docs_json": [],
                "completeness": "incomplete",
                "status": "collecting",
                "validation_summary_json": {"missing": ["customs"]},
                "version": 1,
            },
        )
        assert case.docs_json == []
        assert case.completeness == "incomplete"
        assert case.status == "collecting"
        assert case.validation_summary_json == {"missing": ["customs"]}
        assert case.version == 3

        with pytest.raises(APIError) as filed_exc:
            CATALOG_UNDO_RESTORE.restore(
                session,
                "ExportRebateCase",
                str(filed_case.id),
                {"status": "complete"},
            )
        assert filed_exc.value.status_code == 409
        assert filed_exc.value.code == ErrorCode.ILLEGAL_TRANSITION


def test_undo_restore_travel_request_cancel_draft(engine: Engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    now = datetime.now(UTC)

    assert CATALOG_UNDO_RESTORE.supports("TravelRequest")
    assert CATALOG_UNDO_RESTORE.restorable_fields("TravelRequest") == frozenset({"_reverse"})

    with session_scope(engine) as session:
        emp_a = _seed_user_with_role(session, "s5b-trip-a", "employee")
        emp_b = _seed_user_with_role(session, "s5b-trip-b", "employee")
        assert emp_a.effective_user_id is not None
        assert emp_b.effective_user_id is not None

        draft_trip = TravelRequest(
            trip_no="TR-001",
            employee_id=emp_a.effective_user_id,
            department="dept_default",
            destination="深圳",
            purpose="工厂考察",
            currency="CNY",
            budget=Decimal("1200.0000"),
            status="draft",
            suggestions_json=[],
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        pending_trip = TravelRequest(
            trip_no="TR-002",
            employee_id=emp_a.effective_user_id,
            department="dept_default",
            destination="杭州",
            purpose="参会",
            currency="CNY",
            budget=Decimal("800.0000"),
            status="pending",
            suggestions_json=[],
            version=2,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        session.add_all([draft_trip, pending_trip])
        session.flush()
        draft_id = draft_trip.id
        pending_id = pending_trip.id

    perm = DefaultPermissionService(IAMService(engine))
    with session_scope(engine) as session:
        # 越权撤销他人草稿 -> 403 DATA_SCOPE_DENIED
        with pytest.raises(APIError) as scope_exc:
            CATALOG_UNDO_RESTORE.apply_reverse(
                session,
                action="TravelRequest.cancel_draft",
                entity_id=str(draft_id),
                payload={},
                principal=emp_b,
                permission_service=perm,
            )
        assert scope_exc.value.status_code == 403
        assert scope_exc.value.code == ErrorCode.DATA_SCOPE_DENIED

        # 非 draft 状态不可撤销 -> 409 ILLEGAL_TRANSITION
        with pytest.raises(APIError) as status_exc:
            CATALOG_UNDO_RESTORE.apply_reverse(
                session,
                action="TravelRequest.cancel_draft",
                entity_id=str(pending_id),
                payload={},
                principal=emp_a,
                permission_service=perm,
            )
        assert status_exc.value.status_code == 409
        assert status_exc.value.code == ErrorCode.ILLEGAL_TRANSITION

        # 本人草稿可撤销删除
        audit = CATALOG_UNDO_RESTORE.apply_reverse(
            session,
            action="TravelRequest.cancel_draft",
            entity_id=str(draft_id),
            payload={},
            principal=emp_a,
            permission_service=perm,
        )
        assert audit["before"]["status"] == "draft"
        assert audit["after"] is None
        assert session.get(TravelRequest, draft_id) is None


def test_undo_restore_twin_drift(engine: Engine) -> None:
    url = engine.url.render_as_string(hide_password=False)
    upgrade_head(url)
    now = datetime.now(UTC)

    assert CATALOG_UNDO_RESTORE.supports("TwinDrift")
    with session_scope(engine) as session:
        owner = _seed_user_with_role(session, "s5b-drift-owner", "owner_manager")
        assert owner.effective_user_id is not None

        store = Store(
            id=uuid4(),
            platform="amazon",
            marketplace="US",
            name="drift-store",
            currency="USD",
        )
        wh = Warehouse(
            id=uuid4(),
            name="测试仓",
            kind="overseas",
            country="US",
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([store, wh])
        session.flush()

        # 1. escalate 写出的未读通知在撤销时被清理
        notif = Notification(
            recipient_user_id=owner.effective_user_id,
            kind="approval",
            status="unread",
            ref_entity="TwinDrift",
            ref_id="",
            payload_json={"drift": True},
            created_at=now,
        )
        session.add(notif)
        session.flush()

        drift_escalated = TwinDrift(
            handler="uploader",
            agent_attempts=2,
            assignee_user_id=owner.effective_user_id,
            money_impact=False,
            entity_type="Inventory",
            entity_id=uuid4(),
            field="qty",
            system_value_json=10,
            external_value_json=12,
            external_source="amazon_fba",
            detected_at=now,
            status="escalated",
            correction_ref=None,
            resolution_note="待上传人核对",
            escalation_json={"notificationId": str(notif.id)},
            version=2,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        session.add(drift_escalated)
        session.flush()
        notif.ref_id = str(drift_escalated.id)

        # 2. resolve 写出的未过账草稿凭证在撤销时被安全清理
        draft_vch = Voucher(
            voucher_no="VCH-DRIFT-1",
            store_id=store.id,
            period="2026-11",
            source_type="twin_drift",
            source_id="d-draft",
            state="draft",
            docstatus=0,
            origin="agent",
            currency="CNY",
            total_debit=Decimal("10.0000"),
            total_credit=Decimal("10.0000"),
            inputs_hash="a" * 64,
            accounts_hash="b" * 64,
            created_by="agent",
            created_at=now,
            updated_at=now,
        )
        session.add(draft_vch)
        session.flush()
        session.add(
            VoucherLine(
                voucher_id=draft_vch.id,
                line_no=1,
                account_key="fx_diff",
                account_code="6603.01",
                account_name="汇兑损益",
                debit=Decimal("10.0000"),
                credit=Decimal("0"),
                summary="drift",
                source_ref="d-draft",
            )
        )
        drift_resolving_draft = TwinDrift(
            handler="agent",
            agent_attempts=1,
            assignee_user_id=None,
            money_impact=True,
            entity_type="CashTransaction",
            entity_id=uuid4(),
            field="amount",
            system_value_json="10.0000",
            external_value_json="20.0000",
            external_source="bank",
            detected_at=now,
            status="resolving",
            correction_ref=f"Voucher:{draft_vch.id}",
            resolution_note="生成调整草稿",
            escalation_json=None,
            version=2,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )

        # 3. 关联已过账凭证或已过账盘点单 -> 409 ILLEGAL_TRANSITION
        posted_vch = Voucher(
            voucher_no="VCH-DRIFT-2",
            store_id=store.id,
            period="2026-11",
            source_type="twin_drift",
            source_id="d-posted",
            state="posted",
            docstatus=1,
            origin="human",
            currency="CNY",
            total_debit=Decimal("10.0000"),
            total_credit=Decimal("10.0000"),
            inputs_hash="c" * 64,
            accounts_hash="d" * 64,
            created_by="finance",
            created_at=now,
            updated_at=now,
        )
        posted_sc = StockCount(
            warehouse_id=wh.id,
            status="posted",
            version=2,
            created_at=now,
            updated_at=now,
        )
        session.add_all([posted_vch, posted_sc])
        session.flush()
        session.add(
            StockCountLine(
                count_id=posted_sc.id,
                line_no=1,
                internal_sku="SKU-1",
                book_qty=10,
                count_qty=12,
            )
        )

        drift_posted_vch = TwinDrift(
            handler="agent",
            agent_attempts=1,
            assignee_user_id=None,
            money_impact=True,
            entity_type="CashTransaction",
            entity_id=uuid4(),
            field="amount",
            system_value_json="10",
            external_value_json="20",
            external_source="bank",
            detected_at=now,
            status="resolving",
            correction_ref=f"Voucher:{posted_vch.id}",
            resolution_note="已过账",
            escalation_json=None,
            version=2,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        drift_closed = TwinDrift(
            handler="agent",
            agent_attempts=1,
            assignee_user_id=None,
            money_impact=True,
            entity_type="StockBalance",
            entity_id=uuid4(),
            field="qty",
            system_value_json=10,
            external_value_json=12,
            external_source="wms",
            detected_at=now,
            status="closed",
            correction_ref=f"StockCount:{posted_sc.id}",
            resolution_note="已关闭",
            escalation_json=None,
            version=3,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        session.add_all([drift_resolving_draft, drift_posted_vch, drift_closed])
        session.flush()

        # 执行 escalate 撤销
        CATALOG_UNDO_RESTORE.restore(
            session,
            "TwinDrift",
            str(drift_escalated.id),
            {
                "status": "open",
                "handler": "agent",
                "agent_attempts": 0,
                "assignee_user_id": None,
                "correction_ref": None,
                "resolution_note": None,
                "escalation_json": None,
                "version": 1,
            },
        )
        assert drift_escalated.status == "open"
        assert drift_escalated.handler == "agent"
        assert drift_escalated.agent_attempts == 0
        assert drift_escalated.assignee_user_id is None
        assert drift_escalated.escalation_json is None
        assert drift_escalated.version == 3
        assert session.get(Notification, notif.id) is None

        # 执行草稿凭证清理撤销
        CATALOG_UNDO_RESTORE.restore(
            session,
            "TwinDrift",
            str(drift_resolving_draft.id),
            {
                "status": "open",
                "handler": "agent",
                "agent_attempts": 0,
                "correction_ref": None,
                "resolution_note": None,
            },
        )
        assert drift_resolving_draft.status == "open"
        assert drift_resolving_draft.correction_ref is None
        assert session.get(Voucher, draft_vch.id) is None

        # 已过账凭证关联拒绝 409
        with pytest.raises(APIError) as posted_exc:
            CATALOG_UNDO_RESTORE.restore(
                session,
                "TwinDrift",
                str(drift_posted_vch.id),
                {"status": "open", "correction_ref": None},
            )
        assert posted_exc.value.status_code == 409
        assert posted_exc.value.code == ErrorCode.ILLEGAL_TRANSITION

        # 已关闭偏差拒绝 409
        with pytest.raises(APIError) as closed_exc:
            CATALOG_UNDO_RESTORE.restore(
                session,
                "TwinDrift",
                str(drift_closed.id),
                {"status": "open", "correction_ref": None},
            )
        assert closed_exc.value.status_code == 409
        assert closed_exc.value.code == ErrorCode.ILLEGAL_TRANSITION
