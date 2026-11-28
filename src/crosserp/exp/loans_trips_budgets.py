"""员工借款、差旅申请与预算管理业务服务 (P3-01-loans-trips-budgets)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, Money
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import lock_for_update
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    AppUser,
    Budget,
    EmployeeAdvance,
    EntityVersion,
    ExpenseClaim,
    TravelRequest,
)
from crosserp.exp.scope import (
    DEFAULT_DEPARTMENT,
    apply_exp_scope,
    ensure_exp_record_visible,
    ensure_exp_record_writable,
    resolve_exp_scope,
)
from crosserp.ledger.write_service import create_balanced_voucher_draft, resolve_posting_accounts
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

_MINOR_DIVISOR = Decimal(10000)
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")
_CLAIM_MATCHABLE_STATUSES = ("draft", "pending", "approved")
_BUDGET_STATUSES = ("draft", "active", "closed")


class LoanCreateInput(CamelModel):
    """新建借款单请求体."""

    employee_id: UUID | None = Field(default=None, alias="employeeId")
    department: str = Field(default=DEFAULT_DEPARTMENT, min_length=1, max_length=64)
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    amount: Money | None = Field(default=None)
    amount_minor: StrictInt | None = Field(default=None, alias="amountMinor", gt=0)
    reason: str = Field(default="", max_length=512)
    loan_no: str | None = Field(default=None, alias="loanNo", max_length=64)


class LoanPayInput(CamelModel):
    """借款付款请求体."""

    period: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    payment_account: str | None = Field(default=None, alias="paymentAccount", max_length=64)
    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class LoanRepayInput(CamelModel):
    """登记还款请求体."""

    amount: Money | None = Field(default=None)
    amount_minor: StrictInt | None = Field(default=None, alias="amountMinor", gt=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    period: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class LoanOffsetInput(CamelModel):
    """借款冲抵报销请求体."""

    claim_id: UUID | None = Field(default=None, alias="claimId")
    amount: Money | None = Field(default=None)
    amount_minor: StrictInt | None = Field(default=None, alias="amountMinor", gt=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    period: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class TripCreateInput(CamelModel):
    """新建差旅申请请求体."""

    employee_id: UUID | None = Field(default=None, alias="employeeId")
    department: str = Field(default=DEFAULT_DEPARTMENT, min_length=1, max_length=64)
    destination: str | None = Field(default=None, max_length=128)
    purpose: str = Field(default="", max_length=512)
    start_date: date | None = Field(default=None, alias="startDate")
    end_date: date | None = Field(default=None, alias="endDate")
    start_on: date | None = Field(default=None, alias="startOn")
    end_on: date | None = Field(default=None, alias="endOn")
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    budget: Money | None = Field(default=None)
    budget_minor: StrictInt | None = Field(default=None, alias="budgetMinor", gt=0)
    trip_no: str | None = Field(default=None, alias="tripNo", max_length=64)


class TripSubmitInput(CamelModel):
    """差旅提交审批请求体."""

    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class TripMatchSuggestionInput(CamelModel):
    """差旅报销匹配建议请求体."""

    limit: StrictInt = Field(default=10, ge=1, le=50)
    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)


class TripMatchInput(CamelModel):
    """确认差旅与报销匹配请求体."""

    claim_id: UUID | None = Field(default=None, alias="claimId")
    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class BudgetUpdateInput(CamelModel):
    """编制或修改预算请求体."""

    amount: Money | None = Field(default=None)
    amount_minor: StrictInt | None = Field(default=None, alias="amountMinor", ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    status: Literal["draft", "active", "closed"] | None = Field(default=None)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class BudgetAdjustmentInput(CamelModel):
    """预算调整申请请求体."""

    delta_amount: Money | None = Field(default=None, alias="deltaAmount")
    delta_minor: StrictInt | None = Field(default=None, alias="deltaMinor")
    amount: Money | None = Field(default=None)
    amount_minor: StrictInt | None = Field(default=None, alias="amountMinor")
    target_amount: Money | None = Field(default=None, alias="targetAmount")
    target_minor: StrictInt | None = Field(default=None, alias="targetMinor", ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    reason: str | None = Field(default=None, max_length=500)
    comment: str | None = Field(default=None, max_length=500)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _money(amount: Decimal, currency: str) -> dict[str, int | str]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _minor_to_decimal(amount_minor: int) -> Decimal:
    return Decimal(amount_minor) / _MINOR_DIVISOR


def _parse_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _normalize_currency(raw_currency: str) -> str:
    code = raw_currency.strip().upper()
    if _CURRENCY_RE.fullmatch(code) is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "币种必须是 3 位大写 ISO 代码",
            details={"currency": raw_currency},
            status_code=422,
        )
    return code


def _resolve_positive_money(
    *,
    money_obj: Money | None,
    minor_value: int | None,
    currency_hint: str,
    field_label: str,
) -> tuple[Decimal, str]:
    resolved_currency = _normalize_currency(currency_hint)
    if money_obj is not None and minor_value is not None:
        money_curr = _normalize_currency(money_obj.currency)
        if money_obj.amount_minor != minor_value or money_curr != resolved_currency:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"{field_label}字段冲突",
                status_code=422,
            )
    if money_obj is not None:
        curr = _normalize_currency(money_obj.currency)
        if money_obj.amount_minor <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"{field_label}必须大于 0",
                status_code=422,
            )
        return _minor_to_decimal(money_obj.amount_minor), curr
    if minor_value is not None:
        if minor_value <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"{field_label}必须大于 0",
                status_code=422,
            )
        return _minor_to_decimal(minor_value), resolved_currency
    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        f"{field_label}不能为空",
        status_code=422,
    )


def _check_period_open_fast(session: Session, period: str) -> None:
    period_row = session.scalar(select(AccountingPeriod).where(AccountingPeriod.period == period))
    if period_row is not None and period_row.status == "closed":
        raise APIError(
            ErrorCode.PERIOD_CLOSED,
            f"会计期间 {period} 已结账",
            details={"period": period},
            status_code=409,
        )


def _has_pending_action_approval(
    session: Session,
    *,
    target_type: str,
    target_id: UUID,
    action: str,
) -> bool:
    rows = session.scalars(
        select(Approval).where(
            Approval.target_type == target_type,
            Approval.target_id == str(target_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    for item in rows:
        res = item.resolution
        if isinstance(res, Mapping) and "effect" in res:
            eff = res["effect"]
            if isinstance(eff, Mapping) and "action" in eff and eff["action"] == action:
                return True
    return False


def _ensure_baseline_version(
    session: Session,
    *,
    entity_type: str,
    entity_id: UUID,
    version: int,
    created_at: datetime,
    created_by: UUID | None,
    action_id: str,
    after_json: dict[str, Any],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == entity_type,
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type=entity_type,
                entity_id=str(entity_id),
                version=int(version),
                changed_at=created_at,
                actor_type="human",
                actor_id=created_by,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id=action_id,
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _provenance(principal: Principal, action: str) -> dict[str, Any]:
    return {
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
        "actionId": action,
    }


def _loan_dict(row: EmployeeAdvance) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "loanId": str(row.id),
        "loanNo": row.loan_no,
        "employeeId": str(row.employee_id),
        "department": row.department,
        "currency": row.currency,
        "amount": _money(row.amount, row.currency),
        "outstanding": _money(row.outstanding, row.currency),
        "status": row.status,
        "reason": row.reason,
        "voucherId": None if row.voucher_id is None else str(row.voucher_id),
        "offsetClaimId": None if row.offset_claim_id is None else str(row.offset_claim_id),
        "paidBy": None if row.paid_by is None else str(row.paid_by),
        "paidAt": None if row.paid_at is None else row.paid_at.isoformat(),
        "repayments": list(row.repayments_json),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
        "provenance": dict(row.provenance_json),
    }


def _trip_dict(row: TravelRequest) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "tripId": str(row.id),
        "tripNo": row.trip_no,
        "employeeId": str(row.employee_id),
        "department": row.department,
        "destination": row.destination,
        "purpose": row.purpose,
        "startDate": None if row.start_date is None else row.start_date.isoformat(),
        "endDate": None if row.end_date is None else row.end_date.isoformat(),
        "currency": row.currency,
        "budget": _money(row.budget, row.currency),
        "status": row.status,
        "matchedClaimId": None if row.matched_claim_id is None else str(row.matched_claim_id),
        "suggestions": list(row.suggestions_json),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
        "provenance": dict(row.provenance_json),
    }


def _budget_dict(row: Budget) -> dict[str, Any]:
    remaining = row.amount - row.used
    return {
        "id": str(row.id),
        "budgetId": str(row.id),
        "department": row.department,
        "period": row.period,
        "currency": row.currency,
        "amount": _money(row.amount, row.currency),
        "used": _money(row.used, row.currency),
        "remaining": _money(remaining, row.currency),
        "status": row.status,
        "adjustments": list(row.adjustments_json),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
        "provenance": dict(row.provenance_json),
    }


def _sort_direction(sort: str | None, *, default_field: str) -> tuple[str, bool]:
    if sort is None or sort.strip() == "":
        return default_field, True
    raw = sort.strip()
    if raw.startswith("-"):
        return raw[1:], True
    if raw.startswith("+"):
        return raw[1:], False
    return raw, False


def _paginate_and_sort(
    rows: list[Any],
    *,
    page: int,
    page_size: int,
    sort: str | None,
    key_map: dict[str, Any],
    default_field: str,
) -> tuple[list[Any], int]:
    field, desc = _sort_direction(sort, default_field=default_field)
    if field not in key_map:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的排序字段: {field}",
            details={"sort": sort},
            status_code=422,
        )
    ordered = sorted(rows, key=key_map[field], reverse=desc)
    total = len(ordered)
    start = (page - 1) * page_size
    return ordered[start : start + page_size], total


# ==============================================================================
# EmployeeAdvance (借款管理)
# ==============================================================================


def list_loans(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询员工借款单列表 (严格执行 exp 数据范围过滤)."""
    permission_service.require(principal, "employee_advance:read")
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:read"
    )
    stmt = apply_exp_scope(
        select(EmployeeAdvance),
        scope,
        employee_col=EmployeeAdvance.employee_id,
        department_col=EmployeeAdvance.department,
    )
    rows = list(session.scalars(stmt))
    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        rows = [
            row
            for row in rows
            if needle in str(row.id).casefold()
            or (row.loan_no is not None and needle in row.loan_no.casefold())
            or needle in row.department.casefold()
            or needle in row.reason.casefold()
            or needle in row.status.casefold()
        ]
    sliced, total = _paginate_and_sort(
        rows,
        page=page,
        page_size=page_size,
        sort=sort,
        key_map={
            "createdAt": lambda r: (r.created_at, str(r.id)),
            "updatedAt": lambda r: (r.updated_at, str(r.id)),
            "amount": lambda r: (r.amount, str(r.id)),
            "outstanding": lambda r: (r.outstanding, str(r.id)),
            "status": lambda r: (r.status, str(r.id)),
            "loanNo": lambda r: ("" if r.loan_no is None else r.loan_no, str(r.id)),
        },
        default_field="createdAt",
    )
    return {
        "items": [permission_service.serialize(principal, _loan_dict(row), {}) for row in sliced],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_loan(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    loan_id_raw: str,
) -> dict[str, Any]:
    """查询借款单详情 (越权返回 404)."""
    permission_service.require(principal, "employee_advance:read")
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:read"
    )
    loan_id = _parse_uuid(loan_id_raw, message="借款单不存在")
    row = session.get(EmployeeAdvance, loan_id)
    if row is None:
        raise not_found(message="借款单不存在")
    ensure_exp_record_visible(scope, employee_id=row.employee_id, department=row.department)
    return permission_service.serialize(principal, _loan_dict(row), {})


def employee_advance_version(session: Session, entity_id: str) -> int:
    """读取借款单版本号 (未落库返回 0)."""
    row = session.get(EmployeeAdvance, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def _execute_employee_advance_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    loan_id: UUID,
    employee_id: UUID,
    department: str,
    amount_dec: Decimal,
    currency: str,
    reason: str,
    loan_no: str | None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    resolved_no = (
        loan_no
        if loan_no is not None and loan_no.strip() != ""
        else f"LOAN-{now.strftime('%Y%m%d')}-{loan_id.hex[:8].upper()}"
    )
    row = EmployeeAdvance(
        id=loan_id,
        loan_no=resolved_no,
        employee_id=employee_id,
        department=department,
        currency=currency,
        amount=amount_dec,
        outstanding=Decimal("0.0000"),
        status="approved",
        reason=reason,
        voucher_id=None,
        offset_claim_id=None,
        paid_by=None,
        paid_at=None,
        repayments_json=[],
        version=1,
        created_by=principal.effective_user_id,
        created_at=now,
        updated_at=now,
        provenance_json=_provenance(principal, "EmployeeAdvance.create"),
    )
    session.add(row)
    session.flush()
    detail = permission_service.serialize(principal, _loan_dict(row), {})
    return {
        **detail,
        "applied": True,
        **action_audit(before=None, after=detail),
    }


def apply_employee_advance_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后创建借款单并置为 approved."""
    permission_service.require(principal, "employee_advance:create")
    payload = LoanCreateInput.model_validate(effect["payload"])
    loan_id = UUID(str(effect["entityId"]))
    if session.get(EmployeeAdvance, loan_id) is not None:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "借款单已存在",
            details={"expectedVersion": effect["boundVersion"], "actualVersion": 1},
        )
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:create"
    )
    employee_id = (
        principal.effective_user_id if payload.employee_id is None else payload.employee_id
    )
    if employee_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    if session.get(AppUser, employee_id) is None:
        raise not_found(message="员工不存在")
    ensure_exp_record_writable(scope, employee_id=employee_id, department=payload.department)
    amount_dec, currency = _resolve_positive_money(
        money_obj=payload.amount,
        minor_value=payload.amount_minor,
        currency_hint=payload.currency,
        field_label="借款金额",
    )
    return _execute_employee_advance_create(
        session,
        principal,
        permission_service,
        loan_id=loan_id,
        employee_id=employee_id,
        department=payload.department,
        amount_dec=amount_dec,
        currency=currency,
        reason=payload.reason.strip(),
        loan_no=payload.loan_no,
    )


def create_loan(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    payload: LoanCreateInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建借款单 (high 风险: 审批通过后落库置 approved)."""
    permission_service.require(principal, "employee_advance:create")
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:create"
    )
    employee_id = (
        principal.effective_user_id if payload.employee_id is None else payload.employee_id
    )
    if employee_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    if session.get(AppUser, employee_id) is None:
        raise not_found(message="员工不存在")
    ensure_exp_record_writable(scope, employee_id=employee_id, department=payload.department)
    amount_dec, currency = _resolve_positive_money(
        money_obj=payload.amount,
        minor_value=payload.amount_minor,
        currency_hint=payload.currency,
        field_label="借款金额",
    )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="EmployeeAdvance.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    loan_id = uuid4()

    def business_action() -> dict[str, Any]:
        return _execute_employee_advance_create(
            session,
            principal,
            permission_service,
            loan_id=loan_id,
            employee_id=employee_id,
            department=payload.department,
            amount_dec=amount_dec,
            currency=currency,
            reason=payload.reason.strip(),
            loan_no=payload.loan_no,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_advance:create",
            risk_tier=RiskTier.HIGH,
            action="EmployeeAdvance.create",
            entity="EmployeeAdvance",
            entity_id=loan_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_employee_advance_pay(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    loan: EmployeeAdvance,
    period: str,
) -> dict[str, Any]:
    if loan.status != "approved":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已审批的借款单可执行付款",
            status_code=409,
        )
    if principal.effective_user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    before = permission_service.serialize(principal, _loan_dict(loan), {})
    accounts = resolve_posting_accounts(allow_placeholder=True)
    adv_acc = accounts["employee_advance"]
    bank_acc = accounts["bank_deposit"]
    lines = [
        VoucherLineDraft(
            line_no=1,
            account_key=adv_acc.key,
            account_code=adv_acc.code,
            account_name=adv_acc.name,
            debit=loan.amount,
            credit=Decimal("0.0000"),
            summary=f"员工借款付款 {loan.loan_no or str(loan.id)}",
            source_ref=str(loan.id),
        ),
        VoucherLineDraft(
            line_no=2,
            account_key=bank_acc.key,
            account_code=bank_acc.code,
            account_name=bank_acc.name,
            debit=Decimal("0.0000"),
            credit=loan.amount,
            summary=f"员工借款付款 {loan.loan_no or str(loan.id)}",
            source_ref=str(loan.id),
        ),
    ]
    voucher = create_balanced_voucher_draft(
        session,
        store_id=None,
        period=period,
        source_type="employee_advance_pay",
        source_id=str(loan.id),
        currency=loan.currency,
        origin="agent" if principal.is_agent else "human",
        created_by=str(principal.effective_user_id),
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=lines,
        allow_closed_period=False,
        provenance_json={
            "loanId": str(loan.id),
            "loanNo": loan.loan_no,
            "action": "EmployeeAdvance.pay",
        },
    )
    now = datetime.now(UTC)
    loan.status = "paid"
    loan.outstanding = loan.amount
    loan.voucher_id = voucher.id
    loan.paid_by = principal.effective_user_id
    loan.paid_at = now
    loan.version = int(loan.version) + 1
    loan.updated_at = now
    session.flush()
    after = permission_service.serialize(principal, _loan_dict(loan), {})
    return {
        **after,
        "voucherId": str(voucher.id),
        "voucherNo": voucher.voucher_no,
        "voucherState": voucher.state,
        "applied": True,
        **action_audit(before=before, after=after),
    }


def apply_employee_advance_pay(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后执行借款付款并生成付款凭证草稿."""
    permission_service.require(principal, "employee_advance:submit")
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:submit"
    )
    loan = session.scalar(
        lock_for_update(
            session, select(EmployeeAdvance).where(EmployeeAdvance.id == UUID(effect["entityId"]))
        )
    )
    if loan is None:
        raise not_found(message="借款单不存在")
    ensure_exp_record_writable(scope, employee_id=loan.employee_id, department=loan.department)
    payload = LoanPayInput.model_validate(effect["payload"])
    period = payload.period if payload.period is not None else datetime.now(UTC).strftime("%Y-%m")
    return _execute_employee_advance_pay(
        session,
        principal,
        permission_service,
        loan=loan,
        period=period,
    )


def pay_loan(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    loan_id_raw: str,
    payload: LoanPayInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """借款付款 (high 风险: 审批后借 employee_advance 贷 bank_deposit 生成凭证草稿)."""
    permission_service.require(principal, "employee_advance:submit")
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:submit"
    )
    loan_id = _parse_uuid(loan_id_raw, message="借款单不存在")
    loan = session.scalar(
        lock_for_update(session, select(EmployeeAdvance).where(EmployeeAdvance.id == loan_id))
    )
    if loan is None:
        raise not_found(message="借款单不存在")
    ensure_exp_record_writable(scope, employee_id=loan.employee_id, department=loan.department)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="EmployeeAdvance.pay",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if loan.status != "approved":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已审批的借款单可执行付款",
            status_code=409,
        )
    if _has_pending_action_approval(
        session,
        target_type="EmployeeAdvance",
        target_id=loan.id,
        action="EmployeeAdvance.pay",
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该借款单存在待审批的付款申请",
            status_code=409,
        )
    period = payload.period if payload.period is not None else datetime.now(UTC).strftime("%Y-%m")
    _check_period_open_fast(session, period)
    _ensure_baseline_version(
        session,
        entity_type="EmployeeAdvance",
        entity_id=loan.id,
        version=int(loan.version),
        created_at=loan.created_at,
        created_by=loan.created_by,
        action_id="EmployeeAdvance.create",
        after_json=_loan_dict(loan),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_advance:submit",
            risk_tier=RiskTier.HIGH,
            action="EmployeeAdvance.pay",
            entity="EmployeeAdvance",
            entity_id=loan.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_employee_advance_pay(
                session,
                principal,
                permission_service,
                loan=loan,
                period=period,
            ),
        ),
    )


def repay_loan(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    loan_id_raw: str,
    payload: LoanRepayInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """登记员工借款还款 (critical 危动作: AI 禁用 403; 超额还款抛 422)."""
    permission_service.require(principal, "employee_advance:write")
    if principal.is_agent:
        raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行高危动作", status_code=403)
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:write"
    )
    loan_id = _parse_uuid(loan_id_raw, message="借款单不存在")
    loan = session.scalar(
        lock_for_update(session, select(EmployeeAdvance).where(EmployeeAdvance.id == loan_id))
    )
    if loan is None:
        raise not_found(message="借款单不存在")
    ensure_exp_record_writable(scope, employee_id=loan.employee_id, department=loan.department)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="EmployeeAdvance.repay",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if loan.status != "paid" or loan.outstanding <= Decimal("0"):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已付款且存在未还余额的借款单可登记还款",
            status_code=409,
        )

    currency_hint = loan.currency if payload.currency is None else payload.currency
    repay_amount, repay_currency = _resolve_positive_money(
        money_obj=payload.amount,
        minor_value=payload.amount_minor,
        currency_hint=currency_hint,
        field_label="还款金额",
    )
    if repay_currency != loan.currency:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "还款币种与借款币种不一致",
            details={"loanCurrency": loan.currency, "repayCurrency": repay_currency},
            status_code=422,
        )
    if repay_amount > loan.outstanding:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "还款金额不能超过未还余额",
            details={
                "repayAmountMinor": to_amount_minor(repay_amount),
                "outstandingMinor": to_amount_minor(loan.outstanding),
            },
            status_code=422,
        )

    period = payload.period if payload.period is not None else datetime.now(UTC).strftime("%Y-%m")
    _check_period_open_fast(session, period)
    _ensure_baseline_version(
        session,
        entity_type="EmployeeAdvance",
        entity_id=loan.id,
        version=int(loan.version),
        created_at=loan.created_at,
        created_by=loan.created_by,
        action_id="EmployeeAdvance.create",
        after_json=_loan_dict(loan),
    )

    def business_action() -> dict[str, Any]:
        if principal.effective_user_id is None:
            raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
        before = permission_service.serialize(principal, _loan_dict(loan), {})
        repayment_id = uuid4()
        accounts = resolve_posting_accounts(allow_placeholder=True)
        bank_acc = accounts["bank_deposit"]
        adv_acc = accounts["employee_advance"]
        lines = [
            VoucherLineDraft(
                line_no=1,
                account_key=bank_acc.key,
                account_code=bank_acc.code,
                account_name=bank_acc.name,
                debit=repay_amount,
                credit=Decimal("0.0000"),
                summary=f"员工借款还款 {loan.loan_no or str(loan.id)}",
                source_ref=str(loan.id),
            ),
            VoucherLineDraft(
                line_no=2,
                account_key=adv_acc.key,
                account_code=adv_acc.code,
                account_name=adv_acc.name,
                debit=Decimal("0.0000"),
                credit=repay_amount,
                summary=f"员工借款还款 {loan.loan_no or str(loan.id)}",
                source_ref=str(loan.id),
            ),
        ]
        voucher = create_balanced_voucher_draft(
            session,
            store_id=None,
            period=period,
            source_type="employee_advance_repay",
            source_id=f"{loan.id}:{repayment_id}",
            currency=loan.currency,
            origin="human",
            created_by=str(principal.effective_user_id),
            on_behalf_of=principal.on_behalf_of,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json={
                "loanId": str(loan.id),
                "repaymentId": str(repayment_id),
                "action": "EmployeeAdvance.repay",
            },
        )
        now = datetime.now(UTC)
        new_outstanding = loan.outstanding - repay_amount
        loan.outstanding = new_outstanding
        if new_outstanding == Decimal("0.0000"):
            loan.status = "repaid"
        note = payload.comment if payload.comment is not None else payload.reason
        repayments = list(loan.repayments_json)
        repayments.append(
            {
                "repaymentId": str(repayment_id),
                "kind": "repay",
                "amount": _money(repay_amount, loan.currency),
                "voucherId": str(voucher.id),
                "voucherNo": voucher.voucher_no,
                "actorId": str(principal.effective_user_id),
                "at": now.isoformat(),
                "note": note,
            }
        )
        loan.repayments_json = repayments
        flag_modified(loan, "repayments_json")
        loan.version = int(loan.version) + 1
        loan.updated_at = now
        session.flush()
        after = permission_service.serialize(principal, _loan_dict(loan), {})
        return {
            **after,
            "repaymentId": str(repayment_id),
            "voucherId": str(voucher.id),
            "voucherNo": voucher.voucher_no,
            "voucherState": voucher.state,
            "applied": True,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_advance:write",
            risk_tier=RiskTier.CRITICAL,
            action="EmployeeAdvance.repay",
            entity="EmployeeAdvance",
            entity_id=loan.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _validate_loan_offset(
    loan: EmployeeAdvance,
    claim: ExpenseClaim,
    payload: LoanOffsetInput,
) -> tuple[Decimal, str]:
    if loan.status != "paid" or loan.outstanding <= Decimal("0"):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已付款且存在未还余额的借款单可冲抵报销",
            status_code=409,
        )
    if claim.employee_id != loan.employee_id:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "借款冲抵只能关联同一员工的报销单",
            status_code=422,
        )
    if claim.currency != loan.currency:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "借款与报销单币种不一致",
            details={"loanCurrency": loan.currency, "claimCurrency": claim.currency},
            status_code=422,
        )
    if claim.status != "approved":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已审批通过的报销单可用于冲抵借款",
            status_code=409,
        )
    max_offset = min(loan.outstanding, claim.total)
    if payload.amount is None and payload.amount_minor is None:
        offset_amount = max_offset
    else:
        currency_hint = loan.currency if payload.currency is None else payload.currency
        offset_amount, offset_currency = _resolve_positive_money(
            money_obj=payload.amount,
            minor_value=payload.amount_minor,
            currency_hint=currency_hint,
            field_label="冲抵金额",
        )
        if offset_currency != loan.currency:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "冲抵币种与借款币种不一致",
                status_code=422,
            )
    if offset_amount <= Decimal("0") or offset_amount > max_offset:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "冲抵金额不能超过未还余额与报销单总额的较小值",
            details={
                "offsetAmountMinor": to_amount_minor(offset_amount),
                "maxOffsetMinor": to_amount_minor(max_offset),
            },
            status_code=422,
        )
    period = payload.period if payload.period is not None else datetime.now(UTC).strftime("%Y-%m")
    return offset_amount, period


def _execute_employee_advance_offset(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    loan: EmployeeAdvance,
    claim: ExpenseClaim,
    payload: LoanOffsetInput,
) -> dict[str, Any]:
    if principal.effective_user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    offset_amount, period = _validate_loan_offset(loan, claim, payload)
    before = permission_service.serialize(principal, _loan_dict(loan), {})
    offset_id = uuid4()
    accounts = resolve_posting_accounts(allow_placeholder=True)
    exp_acc = accounts["admin_expense"]
    adv_acc = accounts["employee_advance"]
    lines = [
        VoucherLineDraft(
            line_no=1,
            account_key=exp_acc.key,
            account_code=exp_acc.code,
            account_name=exp_acc.name,
            debit=offset_amount,
            credit=Decimal("0.0000"),
            summary=f"借款冲抵报销 {loan.loan_no or str(loan.id)}",
            source_ref=str(claim.id),
        ),
        VoucherLineDraft(
            line_no=2,
            account_key=adv_acc.key,
            account_code=adv_acc.code,
            account_name=adv_acc.name,
            debit=Decimal("0.0000"),
            credit=offset_amount,
            summary=f"借款冲抵报销 {loan.loan_no or str(loan.id)}",
            source_ref=str(loan.id),
        ),
    ]
    voucher = create_balanced_voucher_draft(
        session,
        store_id=None,
        period=period,
        source_type="employee_advance_offset",
        source_id=f"{loan.id}:{offset_id}",
        currency=loan.currency,
        origin="agent" if principal.is_agent else "human",
        created_by=str(principal.effective_user_id),
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=lines,
        allow_closed_period=False,
        provenance_json={
            "loanId": str(loan.id),
            "claimId": str(claim.id),
            "offsetId": str(offset_id),
            "action": "EmployeeAdvance.offset",
        },
    )
    now = datetime.now(UTC)
    new_outstanding = loan.outstanding - offset_amount
    loan.outstanding = new_outstanding
    loan.offset_claim_id = claim.id
    if new_outstanding == Decimal("0.0000"):
        loan.status = "repaid"
    note = payload.comment if payload.comment is not None else payload.reason
    repayments = list(loan.repayments_json)
    repayments.append(
        {
            "repaymentId": str(offset_id),
            "kind": "offset",
            "claimId": str(claim.id),
            "amount": _money(offset_amount, loan.currency),
            "voucherId": str(voucher.id),
            "voucherNo": voucher.voucher_no,
            "actorId": str(principal.effective_user_id),
            "at": now.isoformat(),
            "note": note,
        }
    )
    loan.repayments_json = repayments
    flag_modified(loan, "repayments_json")
    loan.version = int(loan.version) + 1
    loan.updated_at = now
    session.flush()
    after = permission_service.serialize(principal, _loan_dict(loan), {})
    return {
        **after,
        "offsetId": str(offset_id),
        "voucherId": str(voucher.id),
        "voucherNo": voucher.voucher_no,
        "voucherState": voucher.state,
        "applied": True,
        **action_audit(before=before, after=after),
    }


def apply_employee_advance_offset(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后执行借款冲抵报销并生成调整凭证草稿."""
    permission_service.require(principal, "employee_advance:write")
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:write"
    )
    loan = session.scalar(
        lock_for_update(
            session, select(EmployeeAdvance).where(EmployeeAdvance.id == UUID(effect["entityId"]))
        )
    )
    if loan is None:
        raise not_found(message="借款单不存在")
    ensure_exp_record_writable(scope, employee_id=loan.employee_id, department=loan.department)
    payload = LoanOffsetInput.model_validate(effect["payload"])
    if payload.claim_id is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "报销单 ID 不能为空", status_code=422)
    claim = session.scalar(
        lock_for_update(session, select(ExpenseClaim).where(ExpenseClaim.id == payload.claim_id))
    )
    if claim is None:
        raise not_found(message="报销单不存在")
    return _execute_employee_advance_offset(
        session,
        principal,
        permission_service,
        loan=loan,
        claim=claim,
        payload=payload,
    )


def offset_loan(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    loan_id_raw: str,
    payload: LoanOffsetInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """借款冲抵报销 (high 风险: 审批后借 admin_expense 贷 employee_advance 生草稿)."""
    permission_service.require(principal, "employee_advance:write")
    scope = resolve_exp_scope(
        permission_service, principal, "EmployeeAdvance", permission="employee_advance:write"
    )
    loan_id = _parse_uuid(loan_id_raw, message="借款单不存在")
    loan = session.scalar(
        lock_for_update(session, select(EmployeeAdvance).where(EmployeeAdvance.id == loan_id))
    )
    if loan is None:
        raise not_found(message="借款单不存在")
    ensure_exp_record_writable(scope, employee_id=loan.employee_id, department=loan.department)
    if payload.claim_id is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "报销单 ID 不能为空", status_code=422)

    claim = session.scalar(
        lock_for_update(session, select(ExpenseClaim).where(ExpenseClaim.id == payload.claim_id))
    )
    if claim is None:
        raise not_found(message="报销单不存在")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="EmployeeAdvance.offset",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if _has_pending_action_approval(
        session,
        target_type="EmployeeAdvance",
        target_id=loan.id,
        action="EmployeeAdvance.offset",
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该借款单存在待审批的冲抵申请",
            status_code=409,
        )
    _offset_amount, period = _validate_loan_offset(loan, claim, payload)
    _check_period_open_fast(session, period)
    _ensure_baseline_version(
        session,
        entity_type="EmployeeAdvance",
        entity_id=loan.id,
        version=int(loan.version),
        created_at=loan.created_at,
        created_by=loan.created_by,
        action_id="EmployeeAdvance.create",
        after_json=_loan_dict(loan),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_advance:write",
            risk_tier=RiskTier.HIGH,
            action="EmployeeAdvance.offset",
            entity="EmployeeAdvance",
            entity_id=loan.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_employee_advance_offset(
                session,
                principal,
                permission_service,
                loan=loan,
                claim=claim,
                payload=payload,
            ),
        ),
    )


register_effect("EmployeeAdvance.create", apply_employee_advance_create, employee_advance_version)
register_effect("EmployeeAdvance.pay", apply_employee_advance_pay, employee_advance_version)
register_effect("EmployeeAdvance.offset", apply_employee_advance_offset, employee_advance_version)


# ==============================================================================
# TravelRequest (差旅申请与匹配)
# ==============================================================================


def list_trips(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询差旅申请列表 (严格执行 exp 数据范围过滤)."""
    permission_service.require(principal, "travel_request:read")
    scope = resolve_exp_scope(
        permission_service, principal, "TravelRequest", permission="travel_request:read"
    )
    stmt = apply_exp_scope(
        select(TravelRequest),
        scope,
        employee_col=TravelRequest.employee_id,
        department_col=TravelRequest.department,
    )
    rows = list(session.scalars(stmt))
    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        rows = [
            row
            for row in rows
            if needle in str(row.id).casefold()
            or (row.trip_no is not None and needle in row.trip_no.casefold())
            or needle in row.department.casefold()
            or needle in row.destination.casefold()
            or needle in row.purpose.casefold()
            or needle in row.status.casefold()
        ]
    sliced, total = _paginate_and_sort(
        rows,
        page=page,
        page_size=page_size,
        sort=sort,
        key_map={
            "createdAt": lambda r: (r.created_at, str(r.id)),
            "updatedAt": lambda r: (r.updated_at, str(r.id)),
            "budget": lambda r: (r.budget, str(r.id)),
            "status": lambda r: (r.status, str(r.id)),
            "destination": lambda r: (r.destination, str(r.id)),
            "tripNo": lambda r: ("" if r.trip_no is None else r.trip_no, str(r.id)),
        },
        default_field="createdAt",
    )
    return {
        "items": [permission_service.serialize(principal, _trip_dict(row), {}) for row in sliced],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_trip(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    payload: TripCreateInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建差旅申请 (medium 风险: 自动生效并写入 24h TravelRequest.cancel_draft 撤销记录)."""
    permission_service.require(principal, "travel_request:create")
    scope = resolve_exp_scope(
        permission_service, principal, "TravelRequest", permission="travel_request:create"
    )
    employee_id = (
        principal.effective_user_id if payload.employee_id is None else payload.employee_id
    )
    if employee_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    if session.get(AppUser, employee_id) is None:
        raise not_found(message="员工不存在")
    ensure_exp_record_writable(scope, employee_id=employee_id, department=payload.department)

    destination = "" if payload.destination is None else payload.destination.strip()
    if destination == "":
        raise APIError(ErrorCode.VALIDATION_FAILED, "差旅目的地不能为空", status_code=422)
    start_date = payload.start_date if payload.start_date is not None else payload.start_on
    end_date = payload.end_date if payload.end_date is not None else payload.end_on
    if start_date is not None and end_date is not None and end_date < start_date:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "结束日期不能早于开始日期",
            status_code=422,
        )
    budget_dec, currency = _resolve_positive_money(
        money_obj=payload.budget,
        minor_value=payload.budget_minor,
        currency_hint=payload.currency,
        field_label="差旅预算",
    )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="TravelRequest.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    trip_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        resolved_no = (
            payload.trip_no
            if payload.trip_no is not None and payload.trip_no.strip() != ""
            else f"TRIP-{now.strftime('%Y%m%d')}-{trip_id.hex[:8].upper()}"
        )
        row = TravelRequest(
            id=trip_id,
            trip_no=resolved_no,
            employee_id=employee_id,
            department=payload.department,
            destination=destination,
            purpose=payload.purpose.strip(),
            start_date=start_date,
            end_date=end_date,
            currency=currency,
            budget=budget_dec,
            status="draft",
            matched_claim_id=None,
            suggestions_json=[],
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "TravelRequest.create"),
        )
        session.add(row)
        session.flush()
        detail = permission_service.serialize(principal, _trip_dict(row), {})
        return {
            **detail,
            "applied": True,
            "undoAction": "TravelRequest.cancel_draft",
            **action_audit(before={}, after=detail),
            "undo": {
                "action": "TravelRequest.cancel_draft",
                "payload": {"permission": "travel_request:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="travel_request:create",
            risk_tier=RiskTier.MEDIUM,
            action="TravelRequest.create",
            entity="TravelRequest",
            entity_id=trip_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def travel_request_version(session: Session, entity_id: str) -> int:
    """读取差旅申请版本号."""
    row = session.get(TravelRequest, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def _execute_travel_request_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    trip: TravelRequest,
) -> dict[str, Any]:
    if trip.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的差旅申请可提交审批",
            status_code=409,
        )
    before = permission_service.serialize(principal, _trip_dict(trip), {})
    now = datetime.now(UTC)
    trip.status = "approved"
    trip.version = int(trip.version) + 1
    trip.updated_at = now
    session.flush()
    after = permission_service.serialize(principal, _trip_dict(trip), {})
    return {
        **after,
        "applied": True,
        **action_audit(before=before, after=after),
    }


def apply_travel_request_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后将差旅申请推进至 approved."""
    permission_service.require(principal, "travel_request:submit")
    scope = resolve_exp_scope(
        permission_service, principal, "TravelRequest", permission="travel_request:submit"
    )
    trip = session.scalar(
        lock_for_update(
            session, select(TravelRequest).where(TravelRequest.id == UUID(effect["entityId"]))
        )
    )
    if trip is None:
        raise not_found(message="差旅申请不存在")
    ensure_exp_record_writable(scope, employee_id=trip.employee_id, department=trip.department)
    return _execute_travel_request_submit(
        session,
        principal,
        permission_service,
        trip=trip,
    )


def submit_trip(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    trip_id_raw: str,
    payload: TripSubmitInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """差旅提交审批 (high 风险: 审批通过后置为 approved)."""
    permission_service.require(principal, "travel_request:submit")
    scope = resolve_exp_scope(
        permission_service, principal, "TravelRequest", permission="travel_request:submit"
    )
    trip_id = _parse_uuid(trip_id_raw, message="差旅申请不存在")
    trip = session.scalar(
        lock_for_update(session, select(TravelRequest).where(TravelRequest.id == trip_id))
    )
    if trip is None:
        raise not_found(message="差旅申请不存在")
    ensure_exp_record_writable(scope, employee_id=trip.employee_id, department=trip.department)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="TravelRequest.submit",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if trip.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的差旅申请可提交审批",
            status_code=409,
        )
    if _has_pending_action_approval(
        session,
        target_type="TravelRequest",
        target_id=trip.id,
        action="TravelRequest.submit",
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该差旅申请存在待审批的提交请求",
            status_code=409,
        )
    _ensure_baseline_version(
        session,
        entity_type="TravelRequest",
        entity_id=trip.id,
        version=int(trip.version),
        created_at=trip.created_at,
        created_by=trip.created_by,
        action_id="TravelRequest.create",
        after_json=_trip_dict(trip),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="travel_request:submit",
            risk_tier=RiskTier.HIGH,
            action="TravelRequest.submit",
            entity="TravelRequest",
            entity_id=trip.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_travel_request_submit(
                session,
                principal,
                permission_service,
                trip=trip,
            ),
        ),
    )


def _score_claim_candidate(trip: TravelRequest, claim: ExpenseClaim) -> tuple[int, list[str]]:
    score = 0
    reasons: list[str] = []
    if claim.employee_id == trip.employee_id:
        score += 50
        reasons.append("同一申请人")
    if claim.department == trip.department:
        score += 20
        reasons.append("同一部门")
    if claim.currency == trip.currency:
        score += 15
        reasons.append("币种一致")
    if claim.travel_request_id is not None and claim.travel_request_id == trip.id:
        score += 30
        reasons.append("已关联该差旅申请")
    if trip.budget > Decimal("0") and claim.total <= trip.budget:
        score += 15
        reasons.append("金额在差旅预算内")
    return score, reasons


def match_suggestion_trip(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    trip_id_raw: str,
    payload: TripMatchSuggestionInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """AI 建议匹配报销单 (low 风险: 只读扫描候选报销单, 严禁修改任何业务单据)."""
    permission_service.require(principal, "travel_request:read")
    trip_scope = resolve_exp_scope(
        permission_service, principal, "TravelRequest", permission="travel_request:read"
    )
    trip_id = _parse_uuid(trip_id_raw, message="差旅申请不存在")
    trip = session.get(TravelRequest, trip_id)
    if trip is None:
        raise not_found(message="差旅申请不存在")
    ensure_exp_record_visible(trip_scope, employee_id=trip.employee_id, department=trip.department)

    claim_scope = resolve_exp_scope(
        permission_service, principal, "ExpenseClaim", permission="expense_claim:read"
    )
    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="TravelRequest.match_suggestion",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    def business_action() -> dict[str, Any]:
        stmt = apply_exp_scope(
            select(ExpenseClaim).where(
                or_(
                    ExpenseClaim.employee_id == trip.employee_id,
                    ExpenseClaim.department == trip.department,
                ),
                ExpenseClaim.status.in_(_CLAIM_MATCHABLE_STATUSES),
            ),
            claim_scope,
            employee_col=ExpenseClaim.employee_id,
            department_col=ExpenseClaim.department,
        )
        claims = list(session.scalars(stmt))
        scored: list[tuple[int, datetime, dict[str, Any]]] = []
        for claim in claims:
            score, reasons = _score_claim_candidate(trip, claim)
            candidate_raw = {
                "claimId": str(claim.id),
                "claimNo": claim.claim_no,
                "employeeId": str(claim.employee_id),
                "department": claim.department,
                "status": claim.status,
                "currency": claim.currency,
                "total": _money(claim.total, claim.currency),
                "score": score,
                "reasons": reasons,
            }
            scored.append(
                (
                    score,
                    claim.created_at,
                    permission_service.serialize(principal, candidate_raw, {}),
                )
            )
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        candidates = [item[2] for item in scored[: payload.limit]]
        response = {
            "id": str(trip.id),
            "tripId": str(trip.id),
            "matchedClaimId": None if trip.matched_claim_id is None else str(trip.matched_claim_id),
            "readOnly": True,
            "candidates": candidates,
            "total": len(candidates),
            "applied": True,
        }
        DefaultAuditRecorder(session).record(
            principal=principal,
            entity="TravelRequest",
            action="TravelRequest.match_suggestion",
            diff={"before": {"tripId": str(trip.id)}, "after": {"candidateCount": len(candidates)}},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        return response

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="travel_request:read",
            risk_tier=RiskTier.LOW,
            action="TravelRequest.match_suggestion",
            entity="TravelRequest",
            entity_id=None,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _validate_trip_match(trip: TravelRequest, claim: ExpenseClaim) -> None:
    if trip.status != "approved":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已审批通过的差旅申请可匹配报销单",
            status_code=409,
        )
    if trip.matched_claim_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该差旅申请已绑定报销单",
            status_code=409,
        )
    if claim.employee_id != trip.employee_id:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "差旅申请只能匹配同一员工的报销单",
            status_code=422,
        )
    if claim.travel_request_id is not None and claim.travel_request_id != trip.id:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该报销单已匹配其他差旅申请",
            status_code=409,
        )


def _execute_travel_request_match(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    trip: TravelRequest,
    claim: ExpenseClaim,
) -> dict[str, Any]:
    _validate_trip_match(trip, claim)
    before = permission_service.serialize(principal, _trip_dict(trip), {})
    now = datetime.now(UTC)
    trip.matched_claim_id = claim.id
    trip.version = int(trip.version) + 1
    trip.updated_at = now
    if claim.travel_request_id is None:
        claim.travel_request_id = trip.id
        claim.updated_at = now
    session.flush()
    after = permission_service.serialize(principal, _trip_dict(trip), {})
    return {
        **after,
        "applied": True,
        **action_audit(before=before, after=after),
    }


def apply_travel_request_match(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后写入 TravelRequest.matched_claim_id."""
    permission_service.require(principal, "travel_request:write")
    scope = resolve_exp_scope(
        permission_service, principal, "TravelRequest", permission="travel_request:write"
    )
    trip = session.scalar(
        lock_for_update(
            session, select(TravelRequest).where(TravelRequest.id == UUID(effect["entityId"]))
        )
    )
    if trip is None:
        raise not_found(message="差旅申请不存在")
    ensure_exp_record_writable(scope, employee_id=trip.employee_id, department=trip.department)
    payload = TripMatchInput.model_validate(effect["payload"])
    if payload.claim_id is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "报销单 ID 不能为空", status_code=422)
    claim = session.scalar(
        lock_for_update(session, select(ExpenseClaim).where(ExpenseClaim.id == payload.claim_id))
    )
    if claim is None:
        raise not_found(message="报销单不存在")
    return _execute_travel_request_match(
        session,
        principal,
        permission_service,
        trip=trip,
        claim=claim,
    )


def match_trip(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    trip_id_raw: str,
    payload: TripMatchInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """确认差旅与报销匹配 (high 风险: 审批通过后写入 matched_claim_id)."""
    permission_service.require(principal, "travel_request:write")
    scope = resolve_exp_scope(
        permission_service, principal, "TravelRequest", permission="travel_request:write"
    )
    trip_id = _parse_uuid(trip_id_raw, message="差旅申请不存在")
    trip = session.scalar(
        lock_for_update(session, select(TravelRequest).where(TravelRequest.id == trip_id))
    )
    if trip is None:
        raise not_found(message="差旅申请不存在")
    ensure_exp_record_writable(scope, employee_id=trip.employee_id, department=trip.department)
    if payload.claim_id is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "报销单 ID 不能为空", status_code=422)

    claim = session.scalar(
        lock_for_update(session, select(ExpenseClaim).where(ExpenseClaim.id == payload.claim_id))
    )
    if claim is None:
        raise not_found(message="报销单不存在")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="TravelRequest.match",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if _has_pending_action_approval(
        session,
        target_type="TravelRequest",
        target_id=trip.id,
        action="TravelRequest.match",
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该差旅申请存在待审批的匹配确认请求",
            status_code=409,
        )
    _validate_trip_match(trip, claim)
    _ensure_baseline_version(
        session,
        entity_type="TravelRequest",
        entity_id=trip.id,
        version=int(trip.version),
        created_at=trip.created_at,
        created_by=trip.created_by,
        action_id="TravelRequest.create",
        after_json=_trip_dict(trip),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="travel_request:write",
            risk_tier=RiskTier.HIGH,
            action="TravelRequest.match",
            entity="TravelRequest",
            entity_id=trip.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_travel_request_match(
                session,
                principal,
                permission_service,
                trip=trip,
                claim=claim,
            ),
        ),
    )


register_effect("TravelRequest.submit", apply_travel_request_submit, travel_request_version)
register_effect("TravelRequest.match", apply_travel_request_match, travel_request_version)


# ==============================================================================
# Budget (预算查询、编制与调整审批)
# ==============================================================================


def list_budgets(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询预算列表 (严格执行 exp 部门数据范围过滤)."""
    permission_service.require(principal, "budget:read")
    scope = resolve_exp_scope(permission_service, principal, "Budget", permission="budget:read")
    stmt = apply_exp_scope(
        select(Budget),
        scope,
        employee_col=None,
        department_col=Budget.department,
    )
    rows = list(session.scalars(stmt))
    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        rows = [
            row
            for row in rows
            if needle in str(row.id).casefold()
            or needle in row.department.casefold()
            or needle in row.period.casefold()
            or needle in row.status.casefold()
        ]
    sliced, total = _paginate_and_sort(
        rows,
        page=page,
        page_size=page_size,
        sort=sort,
        key_map={
            "createdAt": lambda r: (r.created_at, str(r.id)),
            "updatedAt": lambda r: (r.updated_at, str(r.id)),
            "period": lambda r: (r.period, str(r.id)),
            "department": lambda r: (r.department, str(r.id)),
            "amount": lambda r: (r.amount, str(r.id)),
            "used": lambda r: (r.used, str(r.id)),
            "status": lambda r: (r.status, str(r.id)),
        },
        default_field="period",
    )
    return {
        "items": [permission_service.serialize(principal, _budget_dict(row), {}) for row in sliced],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_budget(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    budget_id_raw: str,
) -> dict[str, Any]:
    """查询预算详情与执行占用 (越权返回 404)."""
    permission_service.require(principal, "budget:read")
    scope = resolve_exp_scope(permission_service, principal, "Budget", permission="budget:read")
    budget_id = _parse_uuid(budget_id_raw, message="预算不存在")
    row = session.get(Budget, budget_id)
    if row is None:
        raise not_found(message="预算不存在")
    ensure_exp_record_visible(scope, employee_id=None, department=row.department)
    linked_claim_count = session.scalar(
        select(func.count()).select_from(ExpenseClaim).where(ExpenseClaim.budget_id == row.id)
    )
    detail = _budget_dict(row)
    detail["linkedClaimCount"] = int(0 if linked_claim_count is None else linked_claim_count)
    return permission_service.serialize(principal, detail, {})


def budget_version(session: Session, entity_id: str) -> int:
    """读取预算版本号."""
    row = session.get(Budget, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def _resolve_budget_update_amount(
    payload: BudgetUpdateInput,
    *,
    new_currency: str,
    used: Decimal,
) -> Decimal:
    if (
        payload.amount is not None
        and payload.amount_minor is not None
        and payload.amount.amount_minor != payload.amount_minor
    ):
        raise APIError(ErrorCode.VALIDATION_FAILED, "预算金额字段冲突", status_code=422)
    if payload.amount is not None:
        money_currency = _normalize_currency(payload.amount.currency)
        if money_currency != new_currency:
            raise APIError(ErrorCode.VALIDATION_FAILED, "预算币种不一致", status_code=422)
        if payload.amount.amount_minor < 0:
            raise APIError(ErrorCode.VALIDATION_FAILED, "预算金额不能为负数", status_code=422)
        resolved = _minor_to_decimal(payload.amount.amount_minor)
    else:
        assert payload.amount_minor is not None
        if payload.amount_minor < 0:
            raise APIError(ErrorCode.VALIDATION_FAILED, "预算金额不能为负数", status_code=422)
        resolved = _minor_to_decimal(payload.amount_minor)
    if resolved < used:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "预算额度不能低于已占用金额",
            details={
                "newAmountMinor": to_amount_minor(resolved),
                "usedMinor": to_amount_minor(used),
            },
            status_code=422,
        )
    return resolved


def update_budget(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    budget_id_raw: str,
    payload: BudgetUpdateInput,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """编制/修改预算 (critical 危动作: AI 禁用 403, HTTP 层幂等)."""
    permission_service.require(principal, "budget:write")
    if principal.is_agent:
        raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行高危动作", status_code=403)
    scope = resolve_exp_scope(permission_service, principal, "Budget", permission="budget:write")
    budget_id = _parse_uuid(budget_id_raw, message="预算不存在")
    row = session.scalar(lock_for_update(session, select(Budget).where(Budget.id == budget_id)))
    if row is None:
        raise not_found(message="预算不存在")
    ensure_exp_record_writable(scope, employee_id=None, department=row.department)

    if (
        payload.amount is None
        and payload.amount_minor is None
        and payload.currency is None
        and payload.status is None
    ):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "除 expectedVersion 外至少需要修改一个字段",
            details={"rule": "EMPTY_UPDATE"},
            status_code=422,
        )

    if row.status == "closed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已关闭的预算不可修改",
            status_code=409,
        )
    if payload.status is not None and payload.status != row.status:
        allowed_targets: dict[str, set[str]] = {
            "draft": {"active"},
            "active": {"closed"},
        }
        if row.status not in allowed_targets or payload.status not in allowed_targets[row.status]:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"预算状态不允许从 {row.status} 变更为 {payload.status}",
                status_code=409,
            )

    new_currency = row.currency
    if payload.currency is not None:
        requested_currency = _normalize_currency(payload.currency)
        if requested_currency != row.currency and (
            row.status != "draft" or row.used > Decimal("0")
        ):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "仅未使用草稿预算允许变更币种",
                status_code=422,
            )
        new_currency = requested_currency

    new_amount = (
        _resolve_budget_update_amount(payload, new_currency=new_currency, used=row.used)
        if payload.amount is not None or payload.amount_minor is not None
        else None
    )

    _ensure_baseline_version(
        session,
        entity_type="Budget",
        entity_id=row.id,
        version=int(row.version),
        created_at=row.created_at,
        created_by=row.created_by,
        action_id="Budget.create",
        after_json=_budget_dict(row),
    )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)

    def business_action() -> dict[str, Any]:
        before = permission_service.serialize(principal, _budget_dict(row), {})
        if new_amount is not None:
            row.amount = new_amount
        row.currency = new_currency
        if payload.status is not None:
            row.status = payload.status
        row.version = int(row.version) + 1
        row.updated_at = datetime.now(UTC)
        session.flush()
        after = permission_service.serialize(principal, _budget_dict(row), {})
        return {
            **after,
            "applied": True,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="budget:write",
            risk_tier=RiskTier.CRITICAL,
            action="Budget.update",
            entity="Budget",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=None,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _resolve_budget_delta(budget: Budget, payload: BudgetAdjustmentInput) -> Decimal:
    if payload.delta_amount is not None:
        if _normalize_currency(payload.delta_amount.currency) != budget.currency:
            raise APIError(ErrorCode.VALIDATION_FAILED, "调整币种不一致", status_code=422)
        return _minor_to_decimal(payload.delta_amount.amount_minor)
    if payload.delta_minor is not None:
        return _minor_to_decimal(payload.delta_minor)
    if payload.amount is not None:
        if _normalize_currency(payload.amount.currency) != budget.currency:
            raise APIError(ErrorCode.VALIDATION_FAILED, "调整币种不一致", status_code=422)
        return _minor_to_decimal(payload.amount.amount_minor)
    if payload.amount_minor is not None:
        return _minor_to_decimal(payload.amount_minor)
    if payload.target_amount is not None:
        if _normalize_currency(payload.target_amount.currency) != budget.currency:
            raise APIError(ErrorCode.VALIDATION_FAILED, "目标币种不一致", status_code=422)
        return _minor_to_decimal(payload.target_amount.amount_minor) - budget.amount
    if payload.target_minor is not None:
        return _minor_to_decimal(payload.target_minor) - budget.amount
    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        "预算调整额不能为零或为空",
        status_code=422,
    )


def _resolve_budget_adjustment(
    budget: Budget,
    payload: BudgetAdjustmentInput,
) -> tuple[Decimal, str]:
    currency_hint = budget.currency if payload.currency is None else payload.currency
    normalized_currency = _normalize_currency(currency_hint)
    if normalized_currency != budget.currency:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "预算调整币种与预算币种不一致",
            status_code=422,
        )

    delta_dec = _resolve_budget_delta(budget, payload)
    if delta_dec == Decimal("0"):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "预算调整额不能为零或为空",
            status_code=422,
        )
    if budget.status == "closed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已关闭的预算不可申请调整",
            status_code=409,
        )
    new_amount = budget.amount + delta_dec
    if new_amount < Decimal("0") or new_amount < budget.used:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "调整后预算额度不能低于零或已占用金额",
            details={
                "currentAmountMinor": to_amount_minor(budget.amount),
                "deltaMinor": to_amount_minor(delta_dec),
                "usedMinor": to_amount_minor(budget.used),
            },
            status_code=422,
        )
    raw_reason = payload.reason if payload.reason is not None else payload.comment
    reason_text = "" if raw_reason is None else raw_reason.strip()
    if reason_text == "":
        raise APIError(ErrorCode.VALIDATION_FAILED, "预算调整原因不能为空", status_code=422)
    return delta_dec, reason_text


def _execute_budget_adjustments(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    budget: Budget,
    payload: BudgetAdjustmentInput,
) -> dict[str, Any]:
    delta_dec, reason_text = _resolve_budget_adjustment(budget, payload)
    before = permission_service.serialize(principal, _budget_dict(budget), {})
    previous_amount = budget.amount
    new_amount = previous_amount + delta_dec
    now = datetime.now(UTC)
    adjustment_id = uuid4()
    adjustments = list(budget.adjustments_json)
    adjustments.append(
        {
            "adjustmentId": str(adjustment_id),
            "delta": _money(delta_dec, budget.currency),
            "previousAmount": _money(previous_amount, budget.currency),
            "newAmount": _money(new_amount, budget.currency),
            "reason": reason_text,
            "requestedBy": None
            if principal.effective_user_id is None
            else str(principal.effective_user_id),
            "appliedAt": now.isoformat(),
        }
    )
    budget.amount = new_amount
    budget.adjustments_json = adjustments
    flag_modified(budget, "adjustments_json")
    budget.version = int(budget.version) + 1
    budget.updated_at = now
    session.flush()
    after = permission_service.serialize(principal, _budget_dict(budget), {})
    return {
        **after,
        "adjustmentId": str(adjustment_id),
        "applied": True,
        **action_audit(before=before, after=after),
    }


def apply_budget_adjustments(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后应用预算调整并追加 adjustments_json."""
    permission_service.require(principal, "budget:submit")
    scope = resolve_exp_scope(permission_service, principal, "Budget", permission="budget:submit")
    budget = session.scalar(
        lock_for_update(session, select(Budget).where(Budget.id == UUID(effect["entityId"])))
    )
    if budget is None:
        raise not_found(message="预算不存在")
    ensure_exp_record_writable(scope, employee_id=None, department=budget.department)
    payload = BudgetAdjustmentInput.model_validate(effect["payload"])
    return _execute_budget_adjustments(
        session,
        principal,
        permission_service,
        budget=budget,
        payload=payload,
    )


def submit_budget_adjustment(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    budget_id_raw: str,
    payload: BudgetAdjustmentInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交预算调整申请 (high 风险: 审批通过前严禁直接改 Budget.amount)."""
    permission_service.require(principal, "budget:submit")
    scope = resolve_exp_scope(permission_service, principal, "Budget", permission="budget:submit")
    budget_id = _parse_uuid(budget_id_raw, message="预算不存在")
    budget = session.scalar(lock_for_update(session, select(Budget).where(Budget.id == budget_id)))
    if budget is None:
        raise not_found(message="预算不存在")
    ensure_exp_record_writable(scope, employee_id=None, department=budget.department)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Budget.adjustments",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if _has_pending_action_approval(
        session,
        target_type="Budget",
        target_id=budget.id,
        action="Budget.adjustments",
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该预算存在待审批的调整申请",
            status_code=409,
        )
    _resolve_budget_adjustment(budget, payload)
    _ensure_baseline_version(
        session,
        entity_type="Budget",
        entity_id=budget.id,
        version=int(budget.version),
        created_at=budget.created_at,
        created_by=budget.created_by,
        action_id="Budget.create",
        after_json=_budget_dict(budget),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="budget:submit",
            risk_tier=RiskTier.HIGH,
            action="Budget.adjustments",
            entity="Budget",
            entity_id=budget.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_budget_adjustments(
                session,
                principal,
                permission_service,
                budget=budget,
                payload=payload,
            ),
        ),
    )


register_effect("Budget.adjustments", apply_budget_adjustments, budget_version)

__all__ = [
    "BudgetAdjustmentInput",
    "BudgetUpdateInput",
    "LoanCreateInput",
    "LoanOffsetInput",
    "LoanPayInput",
    "LoanRepayInput",
    "TripCreateInput",
    "TripMatchInput",
    "TripMatchSuggestionInput",
    "TripSubmitInput",
    "create_loan",
    "create_trip",
    "get_budget",
    "get_loan",
    "list_budgets",
    "list_loans",
    "list_trips",
    "match_suggestion_trip",
    "match_trip",
    "offset_loan",
    "pay_loan",
    "repay_loan",
    "submit_budget_adjustment",
    "submit_trip",
    "update_budget",
]
