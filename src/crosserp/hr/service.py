"""P5-01a 人事组织、考勤请假、算薪规则、算薪复核审批与发薪服务."""

# 统一错误消息、实体名称与中文注释沿用项目口径.
# ruff: noqa: RUF001, RUF003

from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictBool, StrictInt, StrictStr, ValidationError, field_validator
from sqlalchemy import false, func, or_, select
from sqlalchemy.orm import Session

from crosserp.agent.guard import get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, Money
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import locale_for, parse_amount, to_amount_minor
from crosserp.db.dialects import lock_for_update
from crosserp.db.schema import (
    Approval,
    AppUser,
    Delegation,
    EntityVersion,
    FileObject,
    HrAttendanceRecord,
    HrDepartment,
    HrEmployee,
    HrLeaveRequest,
    HrPayrollRule,
    HrPayrollRun,
    HrPayslip,
    HrTaxDeduction,
    ImBinding,
    ImportBatch,
    OfficeAsset,
    RawRow,
    UserSession,
)
from crosserp.hr.scope import (
    DEFAULT_DEPARTMENT,
    FieldSerializer,
    apply_field_redaction,
    apply_hr_scope,
    ensure_hr_record_visible,
    ensure_hr_record_writable,
    resolve_hr_scope,
)
from crosserp.ledger.write_service import create_balanced_voucher_draft, resolve_posting_accounts
from crosserp.platform.approval_effect import build_effect, register_effect
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

MAX_ATTENDANCE_FILE_BYTES = 10 * 1024 * 1024
_MINOR_DIVISOR = Decimal(10000)
_RESIGNED_STATUSES = frozenset({"resigned", "offboarded"})
_EMPLOYEE_FIELD_PERMISSIONS: dict[str, str] = {
    "baseSalary": "employee.salary:read",
    "baseSalaryAmount": "employee.salary:read",
    "idNumber": "employee.id_number:read",
    "bankAccount": "employee.bank_account:read",
}

# 中国现行月度个人所得税 7 级超额累进税率表 (月应纳税所得额上限, 税率, 速算扣除数).
_MONTHLY_TAX_BRACKETS: tuple[tuple[Decimal | None, Decimal, Decimal], ...] = (
    (Decimal("3000"), Decimal("0.03"), Decimal("0")),
    (Decimal("12000"), Decimal("0.10"), Decimal("210")),
    (Decimal("25000"), Decimal("0.20"), Decimal("1410")),
    (Decimal("35000"), Decimal("0.25"), Decimal("2660")),
    (Decimal("55000"), Decimal("0.30"), Decimal("4410")),
    (Decimal("80000"), Decimal("0.35"), Decimal("7160")),
    (None, Decimal("0.45"), Decimal("15160")),
)

_DEPT_SORT_COLUMNS: dict[str, Any] = {
    "code": HrDepartment.code,
    "name": HrDepartment.name,
    "status": HrDepartment.status,
    "createdAt": HrDepartment.created_at,
    "updatedAt": HrDepartment.updated_at,
}

_EMPLOYEE_SORT_COLUMNS: dict[str, Any] = {
    "employeeNo": HrEmployee.employee_no,
    "name": HrEmployee.name,
    "departmentCode": HrEmployee.department_code,
    "employmentStatus": HrEmployee.employment_status,
    "createdAt": HrEmployee.created_at,
    "updatedAt": HrEmployee.updated_at,
}

_ATTENDANCE_SORT_COLUMNS: dict[str, Any] = {
    "workDate": HrAttendanceRecord.work_date,
    "status": HrAttendanceRecord.status,
    "departmentCode": HrAttendanceRecord.department_code,
    "createdAt": HrAttendanceRecord.created_at,
}

_LEAVE_SORT_COLUMNS: dict[str, Any] = {
    "startDate": HrLeaveRequest.start_date,
    "endDate": HrLeaveRequest.end_date,
    "status": HrLeaveRequest.status,
    "createdAt": HrLeaveRequest.created_at,
}

_RULE_SORT_COLUMNS: dict[str, Any] = {
    "city": HrPayrollRule.city,
    "ruleVersion": HrPayrollRule.rule_version,
    "effectiveFrom": HrPayrollRule.effective_from,
    "status": HrPayrollRule.status,
    "createdAt": HrPayrollRule.created_at,
}

_DEDUCTION_SORT_COLUMNS: dict[str, Any] = {
    "category": HrTaxDeduction.category,
    "effectiveFrom": HrTaxDeduction.effective_from,
    "monthlyAmount": HrTaxDeduction.monthly_amount,
    "createdAt": HrTaxDeduction.created_at,
}

_RUN_SORT_COLUMNS: dict[str, Any] = {
    "period": HrPayrollRun.period,
    "status": HrPayrollRun.status,
    "grossAmount": HrPayrollRun.gross_amount,
    "netAmount": HrPayrollRun.net_amount,
    "createdAt": HrPayrollRun.created_at,
}

_PAYSLIP_SORT_COLUMNS: dict[str, Any] = {
    "period": HrPayslip.period,
    "netAmount": HrPayslip.net_amount,
    "publishedAt": HrPayslip.published_at,
    "createdAt": HrPayslip.created_at,
}


def _strip_required(value: str, label: str) -> str:
    cleaned = value.strip()
    if cleaned == "":
        raise ValueError(f"{label}不能为空")
    return cleaned


def _strip_optional(value: str | None, label: str) -> str | None:
    if value is not None:
        cleaned = value.strip()
        if cleaned == "":
            raise ValueError(f"{label}不能为空白")
        return cleaned
    return None


def _validate_iso_currency(value: str) -> str:
    cleaned = value.strip().upper()
    if len(cleaned) != 3 or not cleaned.isalpha():
        raise ValueError("currency 必须是 3 位大写 ISO 货币代码")
    return cleaned


class DepartmentCreateBody(CamelModel):
    """新建部门请求体."""

    code: StrictStr = Field(min_length=1, max_length=64)
    name: StrictStr = Field(min_length=1, max_length=128)
    parent_id: UUID | None = Field(default=None, alias="parentId")
    head_user_id: UUID | None = Field(default=None, alias="headUserId")

    @field_validator("code")
    @classmethod
    def _v_code(cls, value: str) -> str:
        return _strip_required(value, "部门编码")

    @field_validator("name")
    @classmethod
    def _v_name(cls, value: str) -> str:
        return _strip_required(value, "部门名称")


class DepartmentDeactivateBody(CamelModel):
    """停用部门请求体."""

    reason: StrictStr | None = Field(default=None, max_length=512)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class EmployeeCreateBody(CamelModel):
    """新建员工请求体."""

    employee_no: StrictStr | None = Field(default=None, alias="employeeNo", max_length=64)
    user_id: UUID | None = Field(default=None, alias="userId")
    name: StrictStr = Field(min_length=1, max_length=128)
    department_id: UUID | None = Field(default=None, alias="departmentId")
    department_code: StrictStr | None = Field(default=None, alias="departmentCode", max_length=64)
    position: StrictStr = Field(default="", max_length=128)
    email: StrictStr = Field(default="", max_length=255)
    manager_user_id: UUID | None = Field(default=None, alias="managerUserId")
    employment_status: Literal["onboarding", "active"] = Field(
        default="onboarding", alias="employmentStatus"
    )
    hire_date: date | None = Field(default=None, alias="hireDate")
    base_salary: Money | None = Field(default=None, alias="baseSalary")
    base_salary_amount: StrictStr | StrictInt | None = Field(default=None, alias="baseSalaryAmount")
    currency: StrictStr = Field(default="CNY", min_length=3, max_length=3)
    id_number: StrictStr = Field(default="", alias="idNumber", max_length=128)
    bank_account: StrictStr = Field(default="", alias="bankAccount", max_length=128)
    leave_balance_days: StrictInt = Field(default=5, alias="leaveBalanceDays", ge=0, le=365)
    contract_meta: dict[str, Any] = Field(default_factory=dict, alias="contractMeta")

    @field_validator("name")
    @classmethod
    def _v_name(cls, value: str) -> str:
        return _strip_required(value, "员工姓名")

    @field_validator("employee_no")
    @classmethod
    def _v_emp_no(cls, value: str | None) -> str | None:
        return _strip_optional(value, "员工工号")

    @field_validator("currency")
    @classmethod
    def _v_currency(cls, value: str) -> str:
        return _validate_iso_currency(value)


class EmployeeUpdateBody(CamelModel):
    """修改员工信息请求体."""

    name: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    user_id: UUID | None = Field(default=None, alias="userId")
    department_id: UUID | None = Field(default=None, alias="departmentId")
    department_code: StrictStr | None = Field(default=None, alias="departmentCode", max_length=64)
    position: StrictStr | None = Field(default=None, max_length=128)
    email: StrictStr | None = Field(default=None, max_length=255)
    manager_user_id: UUID | None = Field(default=None, alias="managerUserId")
    hire_date: date | None = Field(default=None, alias="hireDate")
    base_salary: Money | None = Field(default=None, alias="baseSalary")
    base_salary_amount: StrictStr | StrictInt | None = Field(default=None, alias="baseSalaryAmount")
    currency: StrictStr | None = Field(default=None, min_length=3, max_length=3)
    id_number: StrictStr | None = Field(default=None, alias="idNumber", max_length=128)
    bank_account: StrictStr | None = Field(default=None, alias="bankAccount", max_length=128)
    leave_balance_days: StrictInt | None = Field(
        default=None, alias="leaveBalanceDays", ge=0, le=365
    )
    contract_meta: dict[str, Any] | None = Field(default=None, alias="contractMeta")
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("name")
    @classmethod
    def _v_name(cls, value: str | None) -> str | None:
        return _strip_optional(value, "员工姓名")

    @field_validator("currency")
    @classmethod
    def _v_currency(cls, value: str | None) -> str | None:
        if value is not None:
            return _validate_iso_currency(value)
        return None


class EmployeeStatusBody(CamelModel):
    """员工状态流转请求体."""

    status: Literal["onboarding", "active", "transferring", "resigned", "offboarded"]
    offboard_date: date | None = Field(default=None, alias="offboardDate")
    department_id: UUID | None = Field(default=None, alias="departmentId")
    department_code: StrictStr | None = Field(default=None, alias="departmentCode", max_length=64)
    reason: StrictStr | None = Field(default=None, max_length=512)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class AttendanceImportMetaBody(CamelModel):
    """考勤导入元信息."""

    period: StrictStr | None = Field(default=None, max_length=7)
    source: StrictStr = Field(default="file", max_length=32)
    department_code: StrictStr | None = Field(default=None, alias="departmentCode", max_length=64)


class LeaveRequestCreateBody(CamelModel):
    """提交请假申请请求体."""

    employee_id: UUID | None = Field(default=None, alias="employeeId")
    leave_type: StrictStr = Field(default="annual", alias="leaveType", min_length=1, max_length=32)
    start_date: date = Field(alias="startDate")
    end_date: date = Field(alias="endDate")
    leave_days: StrictInt | None = Field(default=None, alias="leaveDays", ge=1, le=365)
    reason: StrictStr = Field(default="", max_length=512)

    @field_validator("leave_type")
    @classmethod
    def _v_leave_type(cls, value: str) -> str:
        return _strip_required(value, "请假类型")


class PayrollRuleCreateBody(CamelModel):
    """新建社保公积金与个税规则版本请求体."""

    city: StrictStr = Field(default="SH", min_length=1, max_length=64)
    rule_version: StrictInt | None = Field(default=None, alias="ruleVersion", ge=1)
    effective_from: date = Field(alias="effectiveFrom")
    pension_rate: StrictStr = Field(default="0.08", alias="pensionRate")
    medical_rate: StrictStr = Field(default="0.02", alias="medicalRate")
    unemployment_rate: StrictStr = Field(default="0.005", alias="unemploymentRate")
    housing_fund_rate: StrictStr = Field(default="0.07", alias="housingFundRate")
    base_min_amount: Money | StrictStr | StrictInt = Field(alias="baseMinAmount")
    base_max_amount: Money | StrictStr | StrictInt = Field(alias="baseMaxAmount")
    tax_threshold_amount: Money | StrictStr | StrictInt = Field(
        default="5000", alias="taxThresholdAmount"
    )

    @field_validator("city")
    @classmethod
    def _v_city(cls, value: str) -> str:
        return _strip_required(value, "城市")


class PayrollRuleVerifyBody(CamelModel):
    """核实薪资规则请求体."""

    comment: StrictStr | None = Field(default=None, max_length=512)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class TaxDeductionCreateBody(CamelModel):
    """登记专项附加扣除请求体."""

    employee_id: UUID = Field(alias="employeeId")
    category: StrictStr = Field(min_length=1, max_length=64)
    monthly_amount: Money | StrictStr | StrictInt = Field(alias="monthlyAmount")
    currency: StrictStr = Field(default="CNY", min_length=3, max_length=3)
    effective_from: date = Field(alias="effectiveFrom")
    effective_to: date | None = Field(default=None, alias="effectiveTo")

    @field_validator("category")
    @classmethod
    def _v_category(cls, value: str) -> str:
        return _strip_required(value, "扣除项目")

    @field_validator("currency")
    @classmethod
    def _v_currency(cls, value: str) -> str:
        return _validate_iso_currency(value)


class PayrollRunCalculateBody(CamelModel):
    """发起算薪请求体."""

    period: StrictStr = Field(pattern=r"^\d{4}-\d{2}$")
    rule_id: UUID | None = Field(default=None, alias="ruleId")
    city: StrictStr = Field(default="SH", min_length=1, max_length=64)
    department_code: StrictStr | None = Field(default=None, alias="departmentCode", max_length=64)
    employee_ids: list[UUID] | None = Field(default=None, alias="employeeIds")
    currency: StrictStr = Field(default="CNY", min_length=3, max_length=3)

    @field_validator("city")
    @classmethod
    def _v_city(cls, value: str) -> str:
        return _strip_required(value, "城市")

    @field_validator("currency")
    @classmethod
    def _v_currency(cls, value: str) -> str:
        return _validate_iso_currency(value)


class PayrollAdjustmentItem(CamelModel):
    """算薪复核单人调整项."""

    employee_id: UUID = Field(alias="employeeId")
    amount: Money | StrictStr | StrictInt
    reason: StrictStr = Field(min_length=1, max_length=512)

    @field_validator("reason")
    @classmethod
    def _v_reason(cls, value: str) -> str:
        return _strip_required(value, "调整原因")


class PayrollRunReviewBody(CamelModel):
    """算薪复核请求体."""

    reason: StrictStr | None = Field(default=None, max_length=512)
    review_reason: StrictStr | None = Field(default=None, alias="reviewReason", max_length=512)
    adjustments: list[PayrollAdjustmentItem] = Field(default_factory=list)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class PayrollRunActionBody(CamelModel):
    """算薪批次提交与发薪通用请求体."""

    comment: StrictStr | None = Field(default=None, max_length=512)
    allow_placeholder: StrictBool = Field(default=False, alias="allowPlaceholder")
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _guard_critical_human(session: Session, principal: Principal) -> None:
    if principal.is_agent:
        if get_ai_mode(session) != "normal":
            raise APIError(ErrorCode.AI_MODE_OFF, "AI 已关闭，高危动作禁止调用")
        raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行高危动作", status_code=403)


def _parse_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _current_entity_version(session: Session, entity: str, entity_id: UUID) -> int:
    value = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == entity,
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if value is None:
        return 0
    return int(value)


def _check_optimistic_lock(
    session: Session,
    *,
    entity: str,
    entity_id: UUID,
    row_version: int,
    expected_version: int | None,
) -> int | None:
    if expected_version is not None and expected_version != row_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row_version},
        )
    ev = _current_entity_version(session, entity, entity_id)
    if ev == 0:
        return None
    return expected_version


def _money_payload(amount: Decimal, currency: str) -> dict[str, Any]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _parse_money_decimal(
    value: Money | StrictStr | StrictInt | None,
    *,
    currency: str,
    field_label: str,
    allow_negative: bool,
) -> tuple[Decimal, str]:
    if value is None:
        return Decimal("0"), currency
    if type(value) is Money:
        parsed_currency = value.currency.strip().upper()
        dec = Decimal(value.amount_minor) / _MINOR_DIVISOR
    elif type(value) is int:
        parsed_currency = currency
        dec = Decimal(value)
    elif type(value) is str:
        parsed_currency = currency
        try:
            dec = parse_amount(value, locale_for(None, currency))
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"{field_label}格式无效",
                details={"field": field_label},
                status_code=422,
            ) from exc
    else:
        raise APIError(ErrorCode.VALIDATION_ERROR, f"{field_label}格式无效", status_code=422)

    if not allow_negative and dec < 0:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"{field_label}不能为负数",
            details={"field": field_label},
            status_code=422,
        )
    return dec, parsed_currency


def _parse_rate_decimal(value: str, *, field_label: str) -> Decimal:
    try:
        dec = Decimal(value.strip())
    except InvalidOperation as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"{field_label}费率格式无效",
            status_code=422,
        ) from exc
    if not dec.is_finite() or dec < Decimal("0") or dec > Decimal("1"):
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"{field_label}费率必须在 0 到 1 之间",
            status_code=422,
        )
    return dec


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    default: list[Any],
) -> list[Any]:
    if sort is None or sort.strip() == "":
        return default
    raw = sort.strip()
    desc = raw.startswith("-")
    key = raw[1:] if desc else raw
    if key not in columns:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"不支持排序字段: {key}",
            details={"sort": sort},
            status_code=422,
        )
    col = columns[key]
    return [col.desc() if desc else col.asc()]


def _provenance(principal: Principal, action: str) -> dict[str, Any]:
    return {
        "actionId": action,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _paginate(stmt: Any, session: Session, *, page: int, page_size: int) -> tuple[list[Any], int]:
    all_rows = list(session.scalars(stmt))
    total = len(all_rows)
    offset = (page - 1) * page_size
    return all_rows[offset : offset + page_size], total


def _serialize_department(row: HrDepartment) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "code": row.code,
        "name": row.name,
        "parentId": None if row.parent_id is None else str(row.parent_id),
        "headUserId": None if row.head_user_id is None else str(row.head_user_id),
        "status": row.status,
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }


def _serialize_employee(
    row: HrEmployee,
    *,
    iam_service: FieldSerializer,
    principal: Principal,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": str(row.id),
        "employeeNo": row.employee_no,
        "userId": None if row.user_id is None else str(row.user_id),
        "name": row.name,
        "departmentId": None if row.department_id is None else str(row.department_id),
        "departmentCode": row.department_code,
        "position": row.position,
        "email": row.email,
        "managerUserId": None if row.manager_user_id is None else str(row.manager_user_id),
        "employmentStatus": row.employment_status,
        "status": row.employment_status,
        "hireDate": None if row.hire_date is None else row.hire_date.isoformat(),
        "offboardDate": None if row.offboard_date is None else row.offboard_date.isoformat(),
        "baseSalary": _money_payload(row.base_salary_amount, row.currency),
        "baseSalaryAmount": str(row.base_salary_amount.quantize(Decimal("0.01"))),
        "currency": row.currency,
        "idNumber": row.id_number,
        "bankAccount": row.bank_account,
        "leaveBalanceDays": row.leave_balance_days,
        "contractMeta": row.contract_meta_json,
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }
    return apply_field_redaction(iam_service, principal, record, _EMPLOYEE_FIELD_PERMISSIONS)


def _serialize_attendance(row: HrAttendanceRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "employeeId": str(row.employee_id),
        "userId": None if row.user_id is None else str(row.user_id),
        "departmentCode": row.department_code,
        "workDate": row.work_date.isoformat(),
        "status": row.status,
        "checkInAt": None
        if row.check_in_at is None
        else row.check_in_at.astimezone(UTC).isoformat(),
        "checkOutAt": (
            None if row.check_out_at is None else row.check_out_at.astimezone(UTC).isoformat()
        ),
        "lateMinutes": row.late_minutes,
        "overtimeMinutes": row.overtime_minutes,
        "importBatchId": None if row.import_batch_id is None else str(row.import_batch_id),
        "sourceFile": row.source_file,
        "rowNo": row.row_no,
        "version": row.version,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }


def _projected_leave_status(session: Session, row: HrLeaveRequest) -> str:
    if row.status == "pending" and row.approval_id is not None:
        approval = session.get(Approval, row.approval_id)
        if approval is not None and approval.state in {"approved", "rejected"}:
            return approval.state
    return row.status


def _serialize_leave(session: Session, row: HrLeaveRequest) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "employeeId": str(row.employee_id),
        "employeeUserId": None if row.employee_user_id is None else str(row.employee_user_id),
        "departmentCode": row.department_code,
        "leaveType": row.leave_type,
        "startDate": row.start_date.isoformat(),
        "endDate": row.end_date.isoformat(),
        "leaveDays": row.leave_days,
        "reason": row.reason,
        "status": _projected_leave_status(session, row),
        "approvalId": None if row.approval_id is None else str(row.approval_id),
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }


def _serialize_payroll_rule(row: HrPayrollRule) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "city": row.city,
        "ruleVersion": row.rule_version,
        "effectiveFrom": row.effective_from.isoformat(),
        "pensionRate": str(row.pension_rate),
        "medicalRate": str(row.medical_rate),
        "unemploymentRate": str(row.unemployment_rate),
        "housingFundRate": str(row.housing_fund_rate),
        "baseMinAmount": _money_payload(row.base_min_amount, "CNY"),
        "baseMaxAmount": _money_payload(row.base_max_amount, "CNY"),
        "taxThresholdAmount": _money_payload(row.tax_threshold_amount, "CNY"),
        "verified": row.verified,
        "verifiedBy": None if row.verified_by is None else str(row.verified_by),
        "verifiedAt": None
        if row.verified_at is None
        else row.verified_at.astimezone(UTC).isoformat(),
        "status": row.status,
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }


def _serialize_tax_deduction(row: HrTaxDeduction) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "employeeId": str(row.employee_id),
        "employeeUserId": None if row.employee_user_id is None else str(row.employee_user_id),
        "departmentCode": row.department_code,
        "category": row.category,
        "monthlyAmount": _money_payload(row.monthly_amount, row.currency),
        "currency": row.currency,
        "effectiveFrom": row.effective_from.isoformat(),
        "effectiveTo": None if row.effective_to is None else row.effective_to.isoformat(),
        "status": row.status,
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }


def _serialize_payslip(row: HrPayslip) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "payrollRunId": str(row.payroll_run_id),
        "employeeId": str(row.employee_id),
        "employeeUserId": None if row.employee_user_id is None else str(row.employee_user_id),
        "departmentCode": row.department_code,
        "period": row.period,
        "currency": row.currency,
        "grossAmount": _money_payload(row.gross_amount, row.currency),
        "socialPersonalAmount": _money_payload(row.social_personal_amount, row.currency),
        "housingFundPersonalAmount": _money_payload(row.housing_fund_personal_amount, row.currency),
        "taxableCumulativeAmount": _money_payload(row.taxable_cumulative_amount, row.currency),
        "taxAmount": _money_payload(row.tax_amount, row.currency),
        "netAmount": _money_payload(row.net_amount, row.currency),
        "ruleVersion": row.rule_version,
        "status": row.status,
        "adjustmentReason": row.adjustment_reason,
        "publishedAt": (
            None if row.published_at is None else row.published_at.astimezone(UTC).isoformat()
        ),
        "version": row.version,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }


def _projected_run_status(session: Session, row: HrPayrollRun) -> str:
    if row.status == "pending" and row.approval_id is not None:
        approval = session.get(Approval, row.approval_id)
        if approval is not None and approval.state in {"approved", "rejected"}:
            return approval.state
    return row.status


def _serialize_payroll_run(
    session: Session, row: HrPayrollRun, *, include_payslips: bool
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(row.id),
        "period": row.period,
        "ruleId": str(row.rule_id),
        "ruleVersion": row.rule_version,
        "inputHash": row.input_hash,
        "status": _projected_run_status(session, row),
        "employeeCount": row.employee_count,
        "currency": row.currency,
        "grossAmount": _money_payload(row.gross_amount, row.currency),
        "netAmount": _money_payload(row.net_amount, row.currency),
        "taxAmount": _money_payload(row.tax_amount, row.currency),
        "reviewReason": row.review_reason,
        "reviewedBy": None if row.reviewed_by is None else str(row.reviewed_by),
        "reviewedAt": None
        if row.reviewed_at is None
        else row.reviewed_at.astimezone(UTC).isoformat(),
        "submittedBy": None if row.submitted_by is None else str(row.submitted_by),
        "submittedAt": (
            None if row.submitted_at is None else row.submitted_at.astimezone(UTC).isoformat()
        ),
        "approvalId": None if row.approval_id is None else str(row.approval_id),
        "voucherId": None if row.voucher_id is None else str(row.voucher_id),
        "publishedBy": None if row.published_by is None else str(row.published_by),
        "publishedAt": (
            None if row.published_at is None else row.published_at.astimezone(UTC).isoformat()
        ),
        "adjustments": row.adjustments_json,
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }
    if include_payslips:
        payslips = list(
            session.scalars(
                select(HrPayslip)
                .where(HrPayslip.payroll_run_id == row.id)
                .order_by(HrPayslip.created_at.asc(), HrPayslip.id.asc())
            )
        )
        payload["payslips"] = [_serialize_payslip(item) for item in payslips]
    return payload


def _resolve_department(
    session: Session,
    *,
    department_id: UUID | None,
    department_code: str | None,
) -> tuple[UUID | None, str]:
    if department_id is not None:
        dept = session.get(HrDepartment, department_id)
        if dept is None:
            raise not_found(message="部门不存在")
        if dept.status != "active":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION, "部门已停用，不能挂接员工", status_code=409
            )
        return dept.id, dept.code
    if department_code is not None and department_code.strip() != "":
        code = department_code.strip()
        dept = session.scalar(select(HrDepartment).where(HrDepartment.code == code))
        if dept is not None:
            if dept.status != "active":
                raise APIError(
                    ErrorCode.ILLEGAL_TRANSITION, "部门已停用，不能挂接员工", status_code=409
                )
            return dept.id, dept.code
        return None, code
    return None, DEFAULT_DEPARTMENT


# ---------------------------------------------------------------------------
# 1-3. 部门接口
# ---------------------------------------------------------------------------


def list_departments(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """1. GET /hr/departments — 查询部门列表."""
    permission_service.require(principal, "employee_record:read")
    scope = resolve_hr_scope(
        permission_service, principal, "Department", permission="employee_record:read"
    )
    ordering = _resolve_ordering(
        sort, _DEPT_SORT_COLUMNS, [HrDepartment.created_at.asc(), HrDepartment.code.asc()]
    )
    stmt = apply_hr_scope(
        select(HrDepartment),
        scope,
        user_id_col=HrDepartment.head_user_id,
        department_col=HrDepartment.code,
    )
    if q is not None and q.strip() != "":
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(HrDepartment.code.ilike(like), HrDepartment.name.ilike(like)))
    rows, total = _paginate(stmt.order_by(*ordering), session, page=page, page_size=page_size)
    return {
        "items": [_serialize_department(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_department(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: DepartmentCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """2. POST /hr/departments — 新建部门 (Critical, 仅真人)."""
    permission_service.require(principal, "employee_record:write")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "Department", permission="employee_record:write"
    )
    ensure_hr_record_writable(scope, employee_user_id=body.head_user_id, department_code=body.code)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="Department.create"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    existing = session.scalar(select(HrDepartment).where(HrDepartment.code == body.code))
    if existing is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"部门编码 {body.code} 已存在",
            details={"code": body.code},
            status_code=409,
        )
    if body.parent_id is not None and session.get(HrDepartment, body.parent_id) is None:
        raise not_found(message="上级部门不存在")
    if body.head_user_id is not None and session.get(AppUser, body.head_user_id) is None:
        raise not_found(message="部门负责人账号不存在")

    dept_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = HrDepartment(
            id=dept_id,
            code=body.code,
            name=body.name,
            parent_id=body.parent_id,
            head_user_id=body.head_user_id,
            status="active",
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "Department.create"),
        )
        session.add(row)
        session.flush()
        detail = _serialize_department(row)
        return {**detail, "applied": True, **action_audit(before=None, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_record:write",
            risk_tier=RiskTier.CRITICAL,
            action="Department.create",
            entity="Department",
            entity_id=dept_id,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def deactivate_department(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    dept_id_raw: str,
    body: DepartmentDeactivateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """3. POST /hr/departments/{id}/deactivate — 停用部门 (有未离职员工拒绝 409)."""
    permission_service.require(principal, "employee_record:write")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "Department", permission="employee_record:write"
    )
    dept_id = _parse_uuid(dept_id_raw, message="部门不存在")
    row = session.get(HrDepartment, dept_id)
    if row is None:
        raise not_found(message="部门不存在")
    ensure_hr_record_writable(scope, employee_user_id=row.head_user_id, department_code=row.code)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload,
            action="Department.deactivate",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status == "inactive":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "部门已处于停用状态", status_code=409)

    active_emp_count = session.scalar(
        select(func.count(HrEmployee.id)).where(
            or_(HrEmployee.department_id == row.id, HrEmployee.department_code == row.code),
            HrEmployee.employment_status.notin_(tuple(_RESIGNED_STATUSES)),
        )
    )
    if active_emp_count is not None and int(active_emp_count) > 0:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "部门下存在未迁出或未离职员工，无法停用",
            details={"departmentId": str(row.id), "activeEmployeeCount": int(active_emp_count)},
            status_code=409,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Department",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(HrDepartment).where(HrDepartment.id == row.id))
        )
        if locked is None:
            raise not_found(message="部门不存在")
        if locked.status == "inactive":
            raise APIError(ErrorCode.ILLEGAL_TRANSITION, "部门已处于停用状态", status_code=409)
        before = _serialize_department(locked)
        locked.status = "inactive"
        locked.version += 1
        locked.updated_at = datetime.now(UTC)
        locked.provenance_json = _provenance(principal, "Department.deactivate")
        session.flush()
        after = _serialize_department(locked)
        return {**after, "applied": True, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_record:write",
            risk_tier=RiskTier.CRITICAL,
            action="Department.deactivate",
            entity="Department",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 4-8. 员工接口
# ---------------------------------------------------------------------------


def list_employees(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    iam_service: FieldSerializer,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """4. GET /hr/employees — 员工档案列表 (范围过滤 + 字段脱敏)."""
    permission_service.require(principal, "employee_record:read")
    scope = resolve_hr_scope(
        permission_service, principal, "Employee", permission="employee_record:read"
    )
    ordering = _resolve_ordering(
        sort,
        _EMPLOYEE_SORT_COLUMNS,
        [HrEmployee.created_at.desc(), HrEmployee.employee_no.asc()],
    )
    stmt = apply_hr_scope(
        select(HrEmployee),
        scope,
        user_id_col=HrEmployee.user_id,
        department_col=HrEmployee.department_code,
    )
    if q is not None and q.strip() != "":
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                HrEmployee.employee_no.ilike(like),
                HrEmployee.name.ilike(like),
                HrEmployee.department_code.ilike(like),
                HrEmployee.position.ilike(like),
            )
        )
    rows, total = _paginate(stmt.order_by(*ordering), session, page=page, page_size=page_size)
    return {
        "items": [
            _serialize_employee(row, iam_service=iam_service, principal=principal) for row in rows
        ],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_employee(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    iam_service: FieldSerializer,
    body: EmployeeCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """5. POST /hr/employees — 新建员工 (Critical, 仅真人)."""
    permission_service.require(principal, "employee_record:write")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "Employee", permission="employee_record:write"
    )

    dept_id, dept_code = _resolve_department(
        session, department_id=body.department_id, department_code=body.department_code
    )
    ensure_hr_record_writable(scope, employee_user_id=body.user_id, department_code=dept_code)

    if body.user_id is not None and session.get(AppUser, body.user_id) is None:
        raise not_found(message="关联系统账号不存在")
    if body.manager_user_id is not None and session.get(AppUser, body.manager_user_id) is None:
        raise not_found(message="直属上级账号不存在")

    salary_input = body.base_salary if body.base_salary is not None else body.base_salary_amount
    salary_dec, salary_currency = _parse_money_decimal(
        salary_input, currency=body.currency, field_label="基本薪资", allow_negative=False
    )

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="Employee.create"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    emp_id = uuid4()
    resolved_no = (
        body.employee_no if body.employee_no is not None else f"EMP-{emp_id.hex[:8].upper()}"
    )
    if session.scalar(select(HrEmployee).where(HrEmployee.employee_no == resolved_no)) is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"员工工号 {resolved_no} 已存在",
            details={"employeeNo": resolved_no},
            status_code=409,
        )

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = HrEmployee(
            id=emp_id,
            employee_no=resolved_no,
            user_id=body.user_id,
            name=body.name,
            department_id=dept_id,
            department_code=dept_code,
            position=body.position.strip(),
            email=body.email.strip(),
            manager_user_id=body.manager_user_id,
            employment_status=body.employment_status,
            hire_date=body.hire_date,
            offboard_date=None,
            base_salary_amount=salary_dec,
            currency=salary_currency,
            id_number=body.id_number.strip(),
            bank_account=body.bank_account.strip(),
            leave_balance_days=body.leave_balance_days,
            contract_meta_json=body.contract_meta,
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "Employee.create"),
        )
        session.add(row)
        session.flush()
        detail = _serialize_employee(row, iam_service=iam_service, principal=principal)
        return {**detail, "applied": True, **action_audit(before=None, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_record:write",
            risk_tier=RiskTier.CRITICAL,
            action="Employee.create",
            entity="Employee",
            entity_id=emp_id,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_employee(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    iam_service: FieldSerializer,
    emp_id_raw: str,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """6. GET /hr/employees/{id} — 员工详情 (范围校验 + 字段脱敏 + 敏感读审计)."""
    permission_service.require(principal, "employee_record:read")
    scope = resolve_hr_scope(
        permission_service, principal, "Employee", permission="employee_record:read"
    )
    emp_id = _parse_uuid(emp_id_raw, message="员工不存在")
    row = session.get(HrEmployee, emp_id)
    if row is None:
        raise not_found(message="员工不存在")
    ensure_hr_record_visible(
        scope, employee_user_id=row.user_id, department_code=row.department_code
    )

    detail = _serialize_employee(row, iam_service=iam_service, principal=principal)
    DefaultAuditRecorder(session).record(
        principal=principal,
        entity="Employee",
        action="Employee.get",
        diff={
            "employeeId": str(row.id),
            "employeeNo": row.employee_no,
            "sensitiveRead": True,
        },
        request_id=request_id,
        tool_call_id=tool_call_id,
    )
    return detail


def update_employee(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    iam_service: FieldSerializer,
    emp_id_raw: str,
    body: EmployeeUpdateBody,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """7. PATCH /hr/employees/{id} — 修改员工信息 (Critical, 乐观锁)."""
    permission_service.require(principal, "employee_record:write")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "Employee", permission="employee_record:write"
    )
    emp_id = _parse_uuid(emp_id_raw, message="员工不存在")
    row = session.get(HrEmployee, emp_id)
    if row is None:
        raise not_found(message="员工不存在")
    ensure_hr_record_writable(
        scope, employee_user_id=row.user_id, department_code=row.department_code
    )

    updatable = body.model_fields_set - {"expected_version"}
    if not updatable:
        raise APIError(ErrorCode.VALIDATION_ERROR, "至少需要提供一个更新字段", status_code=422)

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Employee",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    next_dept_id = row.department_id
    next_dept_code = row.department_code
    if body.department_id is not None or body.department_code is not None:
        next_dept_id, next_dept_code = _resolve_department(
            session, department_id=body.department_id, department_code=body.department_code
        )
        ensure_hr_record_writable(
            scope, employee_user_id=row.user_id, department_code=next_dept_code
        )

    if body.user_id is not None and session.get(AppUser, body.user_id) is None:
        raise not_found(message="关联系统账号不存在")
    if body.manager_user_id is not None and session.get(AppUser, body.manager_user_id) is None:
        raise not_found(message="直属上级账号不存在")

    next_currency = row.currency if body.currency is None else body.currency
    next_salary = row.base_salary_amount
    if body.base_salary is not None:
        next_salary, next_currency = _parse_money_decimal(
            body.base_salary, currency=next_currency, field_label="基本薪资", allow_negative=False
        )
    elif body.base_salary_amount is not None:
        next_salary, next_currency = _parse_money_decimal(
            body.base_salary_amount,
            currency=next_currency,
            field_label="基本薪资",
            allow_negative=False,
        )

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(HrEmployee).where(HrEmployee.id == row.id))
        )
        if locked is None:
            raise not_found(message="员工不存在")
        before = _serialize_employee(locked, iam_service=iam_service, principal=principal)
        if body.name is not None:
            locked.name = body.name
        if body.user_id is not None:
            locked.user_id = body.user_id
        locked.department_id = next_dept_id
        locked.department_code = next_dept_code
        if body.position is not None:
            locked.position = body.position.strip()
        if body.email is not None:
            locked.email = body.email.strip()
        if body.manager_user_id is not None:
            locked.manager_user_id = body.manager_user_id
        if body.hire_date is not None:
            locked.hire_date = body.hire_date
        locked.base_salary_amount = next_salary
        locked.currency = next_currency
        if body.id_number is not None:
            locked.id_number = body.id_number.strip()
        if body.bank_account is not None:
            locked.bank_account = body.bank_account.strip()
        if body.leave_balance_days is not None:
            locked.leave_balance_days = body.leave_balance_days
        if body.contract_meta is not None:
            locked.contract_meta_json = body.contract_meta
        locked.version += 1
        locked.updated_at = datetime.now(UTC)
        locked.provenance_json = _provenance(principal, "Employee.update")
        session.flush()
        after = _serialize_employee(locked, iam_service=iam_service, principal=principal)
        return {**after, "applied": True, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_record:write",
            risk_tier=RiskTier.CRITICAL,
            action="Employee.update",
            entity="Employee",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=None,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def transition_employee_status(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    iam_service: FieldSerializer,
    emp_id_raw: str,
    body: EmployeeStatusBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """8. POST /hr/employees/{id}/status — 入职/转正/调岗/离职 (离职同事务清理)."""
    permission_service.require(principal, "employee_record:write")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "Employee", permission="employee_record:write"
    )
    emp_id = _parse_uuid(emp_id_raw, message="员工不存在")
    row = session.get(HrEmployee, emp_id)
    if row is None:
        raise not_found(message="员工不存在")
    ensure_hr_record_writable(
        scope, employee_user_id=row.user_id, department_code=row.department_code
    )

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="Employee.status"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    allowed_targets: dict[str, set[str]] = {
        "onboarding": {"active", "resigned", "offboarded"},
        "active": {"transferring", "resigned", "offboarded"},
        "transferring": {"active", "resigned", "offboarded"},
        "resigned": set(),
        "offboarded": set(),
    }
    current = row.employment_status
    try:
        valid_next = allowed_targets[current]
    except KeyError:
        valid_next = set()
    if body.status not in valid_next:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"员工状态不能从 {current} 流转到 {body.status}",
            details={"fromStatus": current, "toStatus": body.status},
            status_code=409,
        )

    next_dept_id = row.department_id
    next_dept_code = row.department_code
    if body.department_id is not None or body.department_code is not None:
        next_dept_id, next_dept_code = _resolve_department(
            session, department_id=body.department_id, department_code=body.department_code
        )
        ensure_hr_record_writable(
            scope, employee_user_id=row.user_id, department_code=next_dept_code
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Employee",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(HrEmployee).where(HrEmployee.id == row.id))
        )
        if locked is None:
            raise not_found(message="员工不存在")
        if locked.employment_status != current:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "员工状态已被并发修改",
                status_code=409,
            )
        before = _serialize_employee(locked, iam_service=iam_service, principal=principal)
        now = datetime.now(UTC)
        locked.employment_status = body.status
        locked.department_id = next_dept_id
        locked.department_code = next_dept_code

        deactivated_user = False
        revoked_sessions = 0
        revoked_delegations = 0
        unbound_ims = 0
        reclaimed_assets = 0

        if body.status in _RESIGNED_STATUSES:
            locked.offboard_date = now.date() if body.offboard_date is None else body.offboard_date
            if locked.user_id is not None:
                linked_user = session.get(AppUser, locked.user_id)
                if linked_user is not None and linked_user.is_active:
                    linked_user.is_active = False
                    deactivated_user = True
                for sess_row in session.scalars(
                    select(UserSession).where(
                        UserSession.user_id == locked.user_id, UserSession.revoked_at.is_(None)
                    )
                ):
                    sess_row.revoked_at = now
                    revoked_sessions += 1
                for del_row in session.scalars(
                    select(Delegation).where(
                        Delegation.user_id == locked.user_id, Delegation.status == "active"
                    )
                ):
                    del_row.status = "revoked"
                    del_row.revoke_reason = "employee_resigned"
                    del_row.updated_at = now
                    revoked_delegations += 1
                for im_row in session.scalars(
                    select(ImBinding).where(
                        ImBinding.user_id == locked.user_id, ImBinding.status != "unbound"
                    )
                ):
                    im_row.status = "unbound"
                    im_row.unbound_at = now
                    im_row.updated_at = now
                    im_row.version += 1
                    unbound_ims += 1

            for asset in session.scalars(
                select(OfficeAsset).where(OfficeAsset.holder_employee_id == locked.id)
            ):
                asset.status = "idle"
                asset.holder_employee_id = None
                asset.checked_out_at = None
                asset.updated_at = now
                asset.version += 1
                reclaimed_assets += 1

        locked.version += 1
        locked.updated_at = now
        locked.provenance_json = _provenance(principal, "Employee.status")
        session.flush()
        after = _serialize_employee(locked, iam_service=iam_service, principal=principal)
        return {
            **after,
            "applied": True,
            "offboardCleanup": {
                "deactivatedUser": deactivated_user,
                "revokedSessionCount": revoked_sessions,
                "revokedDelegationCount": revoked_delegations,
                "unboundImCount": unbound_ims,
                "reclaimedAssetCount": reclaimed_assets,
            },
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_record:write",
            risk_tier=RiskTier.CRITICAL,
            action="Employee.status",
            entity="Employee",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 9-10. 考勤记录与导入
# ---------------------------------------------------------------------------


def list_attendance_records(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """9. GET /hr/attendance — 查询考勤记录."""
    permission_service.require(principal, "attendance:read")
    scope = resolve_hr_scope(
        permission_service, principal, "AttendanceRecord", permission="attendance:read"
    )
    ordering = _resolve_ordering(
        sort,
        _ATTENDANCE_SORT_COLUMNS,
        [HrAttendanceRecord.work_date.desc(), HrAttendanceRecord.created_at.desc()],
    )
    stmt = apply_hr_scope(
        select(HrAttendanceRecord),
        scope,
        user_id_col=HrAttendanceRecord.user_id,
        department_col=HrAttendanceRecord.department_code,
    )
    if q is not None and q.strip() != "":
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                HrAttendanceRecord.status.ilike(like),
                HrAttendanceRecord.department_code.ilike(like),
                HrAttendanceRecord.source_file.ilike(like),
            )
        )
    rows, total = _paginate(stmt.order_by(*ordering), session, page=page, page_size=page_size)
    return {
        "items": [_serialize_attendance(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _store_file_object(
    session: Session,
    *,
    file_storage: FileStorage,
    filename: str,
    content_type: str | None,
    content: bytes,
    uploaded_by: UUID,
) -> FileObject:
    digest = hashlib.sha256(content).hexdigest()
    existing = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
    if existing is not None:
        return existing
    stored_path = file_storage.write(digest, content)
    row = FileObject(
        id=uuid4(),
        sha256=digest,
        filename=filename[:512],
        content_type=content_type,
        size=len(content),
        storage_path=str(stored_path),
        uploaded_by=uploaded_by,
        created_at=datetime.now(UTC),
    )
    session.add(row)
    session.flush()
    return row


def _parse_attendance_rows(filename: str, content: bytes) -> list[dict[str, Any]]:
    text_body = content.decode("utf-8-sig")
    stripped = text_body.lstrip()
    if filename.casefold().endswith(".json") or stripped.startswith("["):
        try:
            loaded = json.loads(text_body)
        except json.JSONDecodeError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, "考勤 JSON 文件解析失败", status_code=422
            ) from exc
        if type(loaded) is not list:
            raise APIError(ErrorCode.VALIDATION_ERROR, "考勤 JSON 必须是记录数组", status_code=422)
        rows: list[dict[str, Any]] = []
        for item in loaded:
            if type(item) is not dict:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR, "考勤 JSON 元素必须是对象", status_code=422
                )
            rows.append(dict(item))
        return rows

    reader = csv.DictReader(io.StringIO(text_body))
    if reader.fieldnames is None:
        raise APIError(ErrorCode.VALIDATION_ERROR, "考勤 CSV 缺少表头", status_code=422)
    return [dict(row) for row in reader]


def _pick_field(row: dict[str, Any], candidates: tuple[str, ...]) -> str:
    for key in candidates:
        if key in row and row[key] is not None:
            val = str(row[key]).strip()
            if val != "":
                return val
    return ""


def _pick_int(row: dict[str, Any], candidates: tuple[str, ...]) -> int:
    raw = _pick_field(row, candidates)
    if raw == "":
        return 0
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR, f"考勤数值列无效: {raw}", status_code=422
        ) from exc
    if parsed < 0:
        raise APIError(ErrorCode.VALIDATION_ERROR, f"考勤数值不能为负: {raw}", status_code=422)
    return parsed


def import_attendance_upload(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    filename: str,
    content_type: str | None,
    content: bytes,
    meta_raw: str | None,
    file_storage: FileStorage,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """10. POST /hr/attendance/imports — multipart 导入考勤 (Critical, 仅真人, 按文件哈希去重)."""
    permission_service.require(principal, "attendance:write")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "AttendanceRecord", permission="attendance:write"
    )
    actor_id = principal.effective_user_id
    if actor_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    if not content:
        raise APIError(ErrorCode.VALIDATION_ERROR, "考勤导入文件不能为空", status_code=422)
    if len(content) > MAX_ATTENDANCE_FILE_BYTES:
        raise APIError(ErrorCode.VALIDATION_ERROR, "考勤导入文件超过大小限制", status_code=422)

    if meta_raw is not None and meta_raw.strip() != "":
        try:
            meta = AttendanceImportMetaBody.model_validate_json(meta_raw)
        except ValidationError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "meta 参数 JSON 格式无效",
                details={"errors": str(exc)},
                status_code=422,
            ) from exc
    else:
        meta = AttendanceImportMetaBody()

    file_sha256 = hashlib.sha256(content).hexdigest()
    parsed_rows = _parse_attendance_rows(filename, content)
    if not parsed_rows:
        raise APIError(ErrorCode.VALIDATION_ERROR, "考勤导入文件没有任何数据行", status_code=422)

    payload_for_idem: dict[str, Any] = {
        "fileName": filename,
        "fileSha256": file_sha256,
        "rowCount": len(parsed_rows),
        "meta": meta.model_dump(by_alias=True, mode="json"),
    }
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_for_idem,
            action="IngestBatch.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    dup_batch = session.scalar(select(ImportBatch).where(ImportBatch.done_sha256 == file_sha256))
    if dup_batch is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "相同哈希的考勤文件已成功导入，拒绝重复导入",
            details={"existingBatchId": str(dup_batch.id), "fileSha256": file_sha256},
            status_code=409,
        )

    batch_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        file_obj = _store_file_object(
            session,
            file_storage=file_storage,
            filename=filename,
            content_type=content_type,
            content=content,
            uploaded_by=actor_id,
        )
        batch = ImportBatch(
            id=batch_id,
            connector_id="hr_attendance",
            connector_version="1.0",
            file_name=filename[:512],
            file_sha256=file_sha256,
            done_sha256=file_sha256,
            retry_of_batch_id=None,
            failure_code=None,
            failure_reason=None,
            imported_at=now,
            row_count=len(parsed_rows),
            status="done",
            error_count=0,
            source=meta.source,
            kind="attendance",
            mapping_rule_version="v1",
            counts_json={
                "landed": len(parsed_rows),
                "valid": 0,
                "duplicate": 0,
                "quarantined": 0,
                "projected": 0,
            },
            landed_count=len(parsed_rows),
            valid_count=0,
            duplicate_count=0,
            quarantined_count=0,
            projected_count=0,
            created_by=actor_id,
            on_behalf_of=principal.on_behalf_of,
            version=1,
            supersedes_id=None,
            received_at=now,
            updated_at=now,
        )
        session.add(batch)
        session.flush()

        valid_count = 0
        duplicate_count = 0
        projected_count = 0
        created_records: list[dict[str, Any]] = []

        for idx, raw in enumerate(parsed_rows, start=1):
            row_sha = hashlib.sha256(
                json.dumps(raw, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            session.add(
                RawRow(
                    batch_id=batch.id,
                    row_no=idx,
                    payload_json=raw,
                    sha256=row_sha,
                    received_at=now,
                )
            )
            emp_id_str = _pick_field(raw, ("employeeId", "employee_id"))
            emp_no_str = _pick_field(raw, ("employeeNo", "employee_no"))
            emp_row: HrEmployee | None
            emp_row = None
            if emp_id_str != "":
                emp_row = session.get(HrEmployee, _parse_uuid(emp_id_str, message="员工不存在"))
            elif emp_no_str != "":
                emp_row = session.scalar(
                    select(HrEmployee).where(HrEmployee.employee_no == emp_no_str)
                )
            if emp_row is None:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    f"第 {idx} 行未匹配到有效员工",
                    details={"rowNo": idx},
                    status_code=422,
                )
            ensure_hr_record_writable(
                scope,
                employee_user_id=emp_row.user_id,
                department_code=emp_row.department_code,
            )

            date_raw = _pick_field(raw, ("workDate", "work_date", "date"))
            if date_raw == "":
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    f"第 {idx} 行缺少考勤日期",
                    details={"rowNo": idx},
                    status_code=422,
                )
            try:
                work_dt = date.fromisoformat(date_raw)
            except ValueError as exc:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    f"第 {idx} 行考勤日期格式无效: {date_raw}",
                    details={"rowNo": idx},
                    status_code=422,
                ) from exc

            att_status = _pick_field(raw, ("status",))
            if att_status == "":
                att_status = "present"
            late_min = _pick_int(raw, ("lateMinutes", "late_minutes"))
            overtime_min = _pick_int(raw, ("overtimeMinutes", "overtime_minutes"))

            valid_count += 1
            existing_att = session.scalar(
                select(HrAttendanceRecord).where(
                    HrAttendanceRecord.employee_id == emp_row.id,
                    HrAttendanceRecord.work_date == work_dt,
                )
            )
            if existing_att is not None:
                duplicate_count += 1
                continue

            att_row = HrAttendanceRecord(
                id=uuid4(),
                employee_id=emp_row.id,
                user_id=emp_row.user_id,
                department_code=emp_row.department_code,
                work_date=work_dt,
                status=att_status,
                check_in_at=None,
                check_out_at=None,
                late_minutes=late_min,
                overtime_minutes=overtime_min,
                import_batch_id=batch.id,
                source_file=filename[:255],
                row_no=idx,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={
                    **_provenance(principal, "IngestBatch.create"),
                    "importBatchId": str(batch.id),
                    "fileId": str(file_obj.id),
                    "fileSha256": file_sha256,
                    "rowNo": idx,
                },
            )
            session.add(att_row)
            projected_count += 1
            created_records.append(_serialize_attendance(att_row))

        batch.valid_count = valid_count
        batch.duplicate_count = duplicate_count
        batch.projected_count = projected_count
        batch.counts_json = {
            "landed": len(parsed_rows),
            "valid": valid_count,
            "duplicate": duplicate_count,
            "quarantined": 0,
            "projected": projected_count,
        }
        session.flush()
        after = {
            "id": str(batch.id),
            "batchId": str(batch.id),
            "fileId": str(file_obj.id),
            "fileName": batch.file_name,
            "fileSha256": file_sha256,
            "status": batch.status,
            "rowCount": batch.row_count,
            "validCount": valid_count,
            "duplicateCount": duplicate_count,
            "projectedCount": projected_count,
            "records": created_records,
            "applied": True,
        }
        return {**after, **action_audit(before=None, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="attendance:write",
            risk_tier=RiskTier.CRITICAL,
            action="IngestBatch.create",
            entity="IngestBatch",
            entity_id=batch_id,
            payload=payload_for_idem,
            idempotency_key=idempotency_key,
            source_batch_id=batch_id,
            source_file=filename[:255],
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 11-12. 请假单与审批回调
# ---------------------------------------------------------------------------


def list_leave_requests(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """11. GET /hr/leave-requests — 请假单列表."""
    permission_service.require(principal, "leave_application:read")
    scope = resolve_hr_scope(
        permission_service, principal, "LeaveRequest", permission="leave_application:read"
    )
    ordering = _resolve_ordering(
        sort,
        _LEAVE_SORT_COLUMNS,
        [HrLeaveRequest.created_at.desc(), HrLeaveRequest.start_date.desc()],
    )
    stmt = apply_hr_scope(
        select(HrLeaveRequest),
        scope,
        user_id_col=HrLeaveRequest.employee_user_id,
        department_col=HrLeaveRequest.department_code,
    )
    if q is not None and q.strip() != "":
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                HrLeaveRequest.leave_type.ilike(like),
                HrLeaveRequest.status.ilike(like),
                HrLeaveRequest.reason.ilike(like),
            )
        )
    rows, total = _paginate(stmt.order_by(*ordering), session, page=page, page_size=page_size)
    return {
        "items": [_serialize_leave(session, row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def leave_request_version(session: Session, entity_id: str) -> int:
    """读取请假单当前版本号."""
    row = session.get(HrLeaveRequest, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def apply_leave_request_approve(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后更新请假单状态为 approved, 并扣减年假余额."""
    leave_id = UUID(str(effect["entityId"]))
    row = session.scalar(
        lock_for_update(session, select(HrLeaveRequest).where(HrLeaveRequest.id == leave_id))
    )
    if row is None:
        raise not_found(message="请假单不存在")
    if row.status not in {"draft", "pending"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"请假单当前状态 {row.status} 不能审批通过",
            status_code=409,
        )
    before = _serialize_leave(session, row)
    now = datetime.now(UTC)
    if row.leave_type == "annual":
        emp = session.scalar(
            lock_for_update(session, select(HrEmployee).where(HrEmployee.id == row.employee_id))
        )
        if emp is not None:
            if emp.leave_balance_days < row.leave_days:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    "年假余额不足，无法批准请假",
                    status_code=422,
                )
            emp.leave_balance_days -= row.leave_days
            emp.version += 1
            emp.updated_at = now
    row.status = "approved"
    row.version += 1
    row.updated_at = now
    session.flush()
    after = _serialize_leave(session, row)
    return {**after, **action_audit(before=before, after=after)}


register_effect("LeaveRequest.create", apply_leave_request_approve, leave_request_version)
register_effect("LeaveRequest.approve", apply_leave_request_approve, leave_request_version)


def create_leave_request(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: LeaveRequestCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """12. POST /hr/leave-requests — 提交请假 (Medium, L3 可执行且 24h 可撤销)."""
    permission_service.require(principal, "leave_application:create")
    scope = resolve_hr_scope(
        permission_service, principal, "LeaveRequest", permission="leave_application:create"
    )
    if body.end_date < body.start_date:
        raise APIError(ErrorCode.VALIDATION_ERROR, "结束日期不能早于开始日期", status_code=422)

    emp: HrEmployee | None
    if body.employee_id is not None:
        emp = session.get(HrEmployee, body.employee_id)
    else:
        actor_uid = principal.effective_user_id
        if actor_uid is None:
            raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
        emp = session.scalar(select(HrEmployee).where(HrEmployee.user_id == actor_uid))
    if emp is None:
        raise not_found(message="员工不存在")

    ensure_hr_record_writable(
        scope, employee_user_id=emp.user_id, department_code=emp.department_code
    )
    if emp.employment_status in _RESIGNED_STATUSES:
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "已离职员工不能提交请假", status_code=409)

    calc_days = (body.end_date - body.start_date).days + 1
    leave_days = calc_days if body.leave_days is None else body.leave_days
    if body.leave_type == "annual" and leave_days > emp.leave_balance_days:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "年假可用余额不足",
            details={"availableDays": emp.leave_balance_days, "requestedDays": leave_days},
            status_code=422,
        )

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="LeaveRequest.create"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    leave_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = HrLeaveRequest(
            id=leave_id,
            employee_id=emp.id,
            employee_user_id=emp.user_id,
            department_code=emp.department_code,
            leave_type=body.leave_type,
            start_date=body.start_date,
            end_date=body.end_date,
            leave_days=leave_days,
            reason=body.reason.strip(),
            status="pending",
            approval_id=None,
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "LeaveRequest.create"),
        )
        session.add(row)
        session.flush()

        effect = build_effect(
            action="LeaveRequest.create",
            entity="LeaveRequest",
            entity_id=str(row.id),
            permission="leave_application:create",
            payload=payload,
            bound_version=1,
            risk_tier="medium",
            principal=principal,
            request_id=request_id,
        )
        approval = ApprovalGatewayImpl(session).submit(
            principal=principal,
            entity="LeaveRequest",
            action="LeaveRequest.create",
            payload=payload,
            risk_tier="medium",
            approval_type="leaverequest",
            target_id=str(row.id),
            effect=effect,
            request_id=request_id,
        )
        approval_row = session.get(Approval, approval.approval_id)
        if approval_row is not None and approval_row.state == "auto_effective":
            # 请假单需保持 pending 状态以支持 24h LeaveRequest.cancel_draft 撤销与后续审批决策.
            approval_row.state = "pending"
            approval_row.approver_ids = []
            session.flush()
        row.approval_id = approval.approval_id
        session.flush()

        detail = _serialize_leave(session, row)
        return {
            **detail,
            "applied": True,
            "undoAction": "LeaveRequest.cancel_draft",
            **action_audit(before={}, after=detail),
            "undo": {
                "action": "LeaveRequest.cancel_draft",
                "payload": {"permission": "leave_application:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="leave_application:create",
            risk_tier=RiskTier.MEDIUM,
            action="LeaveRequest.create",
            entity="LeaveRequest",
            entity_id=leave_id,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 13-15. 薪资规则与专项附加扣除
# ---------------------------------------------------------------------------


def list_payroll_rules(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """19. GET /hr/payroll-rules — 薪资规则版本列表."""
    permission_service.require(principal, "salary_structure:read")
    scope = resolve_hr_scope(
        permission_service, principal, "PayrollRule", permission="salary_structure:read"
    )
    ordering = _resolve_ordering(
        sort,
        _RULE_SORT_COLUMNS,
        [HrPayrollRule.city.asc(), HrPayrollRule.rule_version.desc()],
    )
    stmt = select(HrPayrollRule)
    if not scope.allow_all:
        if scope.allow_self:
            stmt = stmt.where(HrPayrollRule.created_by == scope.effective_user_id)
        else:
            stmt = stmt.where(false())
    if q is not None and q.strip() != "":
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(HrPayrollRule.city.ilike(like), HrPayrollRule.status.ilike(like)))
    rows, total = _paginate(stmt.order_by(*ordering), session, page=page, page_size=page_size)
    return {
        "items": [_serialize_payroll_rule(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_payroll_rule(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: PayrollRuleCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """20. POST /hr/payroll-rules — 新建社保公积金与个税规则版本 (Critical, 仅真人)."""
    permission_service.require(principal, "salary_structure:write")
    _guard_critical_human(session, principal)
    resolve_hr_scope(
        permission_service, principal, "PayrollRule", permission="salary_structure:write"
    )

    pension_rate = _parse_rate_decimal(body.pension_rate, field_label="养老保险")
    medical_rate = _parse_rate_decimal(body.medical_rate, field_label="医疗保险")
    unemployment_rate = _parse_rate_decimal(body.unemployment_rate, field_label="失业保险")
    housing_rate = _parse_rate_decimal(body.housing_fund_rate, field_label="住房公积金")
    base_min, _ = _parse_money_decimal(
        body.base_min_amount, currency="CNY", field_label="缴费基数下限", allow_negative=False
    )
    base_max, _ = _parse_money_decimal(
        body.base_max_amount, currency="CNY", field_label="缴费基数上限", allow_negative=False
    )
    tax_threshold, _ = _parse_money_decimal(
        body.tax_threshold_amount, currency="CNY", field_label="个税起征点", allow_negative=False
    )
    if base_max < base_min:
        raise APIError(
            ErrorCode.VALIDATION_ERROR, "缴费基数上限不能小于缴费基数下限", status_code=422
        )

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="PayrollRule.create"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    max_ver = session.scalar(
        select(func.max(HrPayrollRule.rule_version)).where(HrPayrollRule.city == body.city)
    )
    next_rule_ver = (
        (1 if max_ver is None else int(max_ver) + 1)
        if body.rule_version is None
        else body.rule_version
    )
    dup_rule = session.scalar(
        select(HrPayrollRule).where(
            HrPayrollRule.city == body.city, HrPayrollRule.rule_version == next_rule_ver
        )
    )
    if dup_rule is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"城市 {body.city} 规则版本 v{next_rule_ver} 已存在",
            status_code=409,
        )

    rule_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = HrPayrollRule(
            id=rule_id,
            city=body.city,
            rule_version=next_rule_ver,
            effective_from=body.effective_from,
            pension_rate=pension_rate,
            medical_rate=medical_rate,
            unemployment_rate=unemployment_rate,
            housing_fund_rate=housing_rate,
            base_min_amount=base_min,
            base_max_amount=base_max,
            tax_threshold_amount=tax_threshold,
            verified=False,
            verified_by=None,
            verified_at=None,
            status="draft",
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "PayrollRule.create"),
        )
        session.add(row)
        session.flush()
        detail = _serialize_payroll_rule(row)
        return {**detail, "applied": True, **action_audit(before=None, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="salary_structure:write",
            risk_tier=RiskTier.CRITICAL,
            action="PayrollRule.create",
            entity="PayrollRule",
            entity_id=rule_id,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def verify_payroll_rule(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    rule_id_raw: str,
    body: PayrollRuleVerifyBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """21. POST /hr/payroll-rules/{id}/verify — 核实规则版本 (Critical, 仅真人)."""
    permission_service.require(principal, "salary_structure:approve")
    _guard_critical_human(session, principal)
    resolve_hr_scope(
        permission_service, principal, "PayrollRule", permission="salary_structure:approve"
    )
    rule_id = _parse_uuid(rule_id_raw, message="薪资规则不存在")
    row = session.get(HrPayrollRule, rule_id)
    if row is None:
        raise not_found(message="薪资规则不存在")

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="PayrollRule.verify"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.verified:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION, "薪资规则已核实，无需重复操作", status_code=409
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="PayrollRule",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(HrPayrollRule).where(HrPayrollRule.id == row.id))
        )
        if locked is None:
            raise not_found(message="薪资规则不存在")
        if locked.verified:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION, "薪资规则已核实，无需重复操作", status_code=409
            )
        before = _serialize_payroll_rule(locked)
        now = datetime.now(UTC)
        for old_active in session.scalars(
            select(HrPayrollRule).where(
                HrPayrollRule.city == locked.city,
                HrPayrollRule.id != locked.id,
                HrPayrollRule.status == "active",
            )
        ):
            old_active.status = "superseded"
            old_active.version += 1
            old_active.updated_at = now
        locked.verified = True
        locked.verified_by = principal.effective_user_id
        locked.verified_at = now
        locked.status = "active"
        locked.version += 1
        locked.updated_at = now
        locked.provenance_json = _provenance(principal, "PayrollRule.verify")
        session.flush()
        after = _serialize_payroll_rule(locked)
        return {**after, "applied": True, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="salary_structure:approve",
            risk_tier=RiskTier.CRITICAL,
            action="PayrollRule.verify",
            entity="PayrollRule",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def list_tax_deductions(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """22. GET /hr/tax-deductions — 专项附加扣除列表 (写敏感读审计)."""
    permission_service.require(principal, "employee_tax_exemption_declaration:read")
    scope = resolve_hr_scope(
        permission_service,
        principal,
        "TaxDeduction",
        permission="employee_tax_exemption_declaration:read",
    )
    ordering = _resolve_ordering(
        sort,
        _DEDUCTION_SORT_COLUMNS,
        [HrTaxDeduction.effective_from.desc(), HrTaxDeduction.created_at.desc()],
    )
    stmt = apply_hr_scope(
        select(HrTaxDeduction),
        scope,
        user_id_col=HrTaxDeduction.employee_user_id,
        department_col=HrTaxDeduction.department_code,
    )
    if q is not None and q.strip() != "":
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(HrTaxDeduction.category.ilike(like), HrTaxDeduction.status.ilike(like))
        )
    rows, total = _paginate(stmt.order_by(*ordering), session, page=page, page_size=page_size)
    DefaultAuditRecorder(session).record(
        principal=principal,
        entity="TaxDeduction",
        action="TaxDeduction.list",
        diff={"sensitiveRead": True, "count": len(rows)},
        request_id=request_id,
        tool_call_id=tool_call_id,
    )
    return {
        "items": [_serialize_tax_deduction(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_tax_deduction(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: TaxDeductionCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """23. POST /hr/tax-deductions — 登记专项附加扣除 (Critical, 仅真人)."""
    permission_service.require(principal, "employee_tax_exemption_declaration:write")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service,
        principal,
        "TaxDeduction",
        permission="employee_tax_exemption_declaration:write",
    )

    emp = session.get(HrEmployee, body.employee_id)
    if emp is None:
        raise not_found(message="员工不存在")
    ensure_hr_record_writable(
        scope, employee_user_id=emp.user_id, department_code=emp.department_code
    )
    if body.effective_to is not None and body.effective_to < body.effective_from:
        raise APIError(ErrorCode.VALIDATION_ERROR, "结束日期不能早于生效日期", status_code=422)

    monthly_dec, currency = _parse_money_decimal(
        body.monthly_amount,
        currency=body.currency,
        field_label="月度扣除金额",
        allow_negative=False,
    )
    if monthly_dec <= 0:
        raise APIError(ErrorCode.VALIDATION_ERROR, "月度扣除金额必须大于零", status_code=422)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="TaxDeduction.create"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    deduction_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = HrTaxDeduction(
            id=deduction_id,
            employee_id=emp.id,
            employee_user_id=emp.user_id,
            department_code=emp.department_code,
            category=body.category,
            monthly_amount=monthly_dec,
            currency=currency,
            effective_from=body.effective_from,
            effective_to=body.effective_to,
            status="active",
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "TaxDeduction.create"),
        )
        session.add(row)
        session.flush()
        detail = _serialize_tax_deduction(row)
        return {**detail, "applied": True, **action_audit(before=None, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="employee_tax_exemption_declaration:write",
            risk_tier=RiskTier.CRITICAL,
            action="TaxDeduction.create",
            entity="TaxDeduction",
            entity_id=deduction_id,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 16-24. 确定性算薪、复核、提交审批、发薪凭证与我的工资条
# ---------------------------------------------------------------------------


def _period_bounds(period: str) -> tuple[date, date]:
    year_str, month_str = period.split("-", 1)
    year = int(year_str)
    month = int(month_str)
    if month < 1 or month > 12:
        raise APIError(ErrorCode.VALIDATION_ERROR, "账期月份无效", status_code=422)
    start_dt = date(year, month, 1)
    end_dt = date(year, 12, 31) if month == 12 else date(year, month + 1, 1) - date.resolution
    return start_dt, end_dt


def _calculate_monthly_tax(taxable_income: Decimal) -> Decimal:
    if taxable_income <= Decimal("0"):
        return Decimal("0")
    for upper, rate, quick_deduction in _MONTHLY_TAX_BRACKETS:
        if upper is None or taxable_income <= upper:
            raw_tax = taxable_income * rate - quick_deduction
            if raw_tax < Decimal("0"):
                return Decimal("0")
            return raw_tax.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return Decimal("0")


def _compute_employee_payslip_values(
    session: Session,
    *,
    emp: HrEmployee,
    rule: HrPayrollRule,
    period: str,
    adjustment: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """纯 Decimal 确定性计算员工月薪、社保、公积金、个税与实发."""
    period_start, period_end = _period_bounds(period)
    base_salary = emp.base_salary_amount
    gross = base_salary + adjustment
    if gross < Decimal("0"):
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"员工 {emp.name} 调整后应发工资不能为负",
            status_code=422,
        )

    if base_salary <= Decimal("0"):
        contrib_base = Decimal("0")
    else:
        clamped_low = max(base_salary, rule.base_min_amount)
        contrib_base = min(clamped_low, rule.base_max_amount)

    social_rate = rule.pension_rate + rule.medical_rate + rule.unemployment_rate
    social_personal = (contrib_base * social_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    housing_personal = (contrib_base * rule.housing_fund_rate).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    deduction_rows = list(
        session.scalars(
            select(HrTaxDeduction).where(
                HrTaxDeduction.employee_id == emp.id,
                HrTaxDeduction.status == "active",
                HrTaxDeduction.effective_from <= period_end,
                or_(
                    HrTaxDeduction.effective_to.is_(None),
                    HrTaxDeduction.effective_to >= period_start,
                ),
            )
        )
    )
    special_deduction = sum((item.monthly_amount for item in deduction_rows), start=Decimal("0"))

    raw_taxable = (
        gross - social_personal - housing_personal - rule.tax_threshold_amount - special_deduction
    )
    taxable_amount = raw_taxable if raw_taxable > Decimal("0") else Decimal("0")
    tax_amount = _calculate_monthly_tax(taxable_amount)
    net_amount = gross - social_personal - housing_personal - tax_amount
    if net_amount < Decimal("0"):
        net_amount = Decimal("0")
    return (
        gross,
        social_personal,
        housing_personal,
        taxable_amount,
        tax_amount,
        net_amount,
        special_deduction,
    )


def _compute_run_input_hash(
    *,
    period: str,
    rule_id: UUID,
    rule_version: int,
    snapshots: list[dict[str, Any]],
) -> str:
    canonical = json.dumps(
        {
            "period": period,
            "ruleId": str(rule_id),
            "ruleVersion": rule_version,
            "items": sorted(snapshots, key=lambda x: str(x["employeeId"])),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _payroll_run_visible(session: Session, scope: Any, run: HrPayrollRun) -> bool:
    if scope.allow_all:
        return True
    payslips = list(session.scalars(select(HrPayslip).where(HrPayslip.payroll_run_id == run.id)))
    if not payslips:
        return bool(scope.allow_self and run.created_by == scope.effective_user_id)
    for slip in payslips:
        if slip.department_code in scope.departments:
            return True
        if scope.allow_self and slip.employee_user_id == scope.effective_user_id:
            return True
    return False


def list_payroll_runs(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """13. GET /hr/payroll-runs — 薪资批次列表 (写敏感读审计)."""
    permission_service.require(principal, "salary_slip:read")
    scope = resolve_hr_scope(
        permission_service, principal, "PayrollRun", permission="salary_slip:read"
    )
    ordering = _resolve_ordering(
        sort, _RUN_SORT_COLUMNS, [HrPayrollRun.period.desc(), HrPayrollRun.created_at.desc()]
    )
    stmt = select(HrPayrollRun)
    if q is not None and q.strip() != "":
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(HrPayrollRun.period.ilike(like), HrPayrollRun.status.ilike(like)))
    all_rows = [
        row
        for row in session.scalars(stmt.order_by(*ordering))
        if _payroll_run_visible(session, scope, row)
    ]
    total = len(all_rows)
    offset = (page - 1) * page_size
    sliced = all_rows[offset : offset + page_size]

    DefaultAuditRecorder(session).record(
        principal=principal,
        entity="PayrollRun",
        action="PayrollRun.list",
        diff={"sensitiveRead": True, "count": len(sliced)},
        request_id=request_id,
        tool_call_id=tool_call_id,
    )
    return {
        "items": [_serialize_payroll_run(session, row, include_payslips=False) for row in sliced],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_payroll_run(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    run_id_raw: str,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """15. GET /hr/payroll-runs/{id} — 薪资批次详情 (写敏感读审计)."""
    permission_service.require(principal, "salary_slip:read")
    scope = resolve_hr_scope(
        permission_service, principal, "PayrollRun", permission="salary_slip:read"
    )
    run_id = _parse_uuid(run_id_raw, message="薪资批次不存在")
    row = session.get(HrPayrollRun, run_id)
    if row is None or not _payroll_run_visible(session, scope, row):
        raise not_found(message="薪资批次不存在")

    DefaultAuditRecorder(session).record(
        principal=principal,
        entity="PayrollRun",
        action="PayrollRun.get",
        diff={"payrollRunId": str(row.id), "period": row.period, "sensitiveRead": True},
        request_id=request_id,
        tool_call_id=tool_call_id,
    )
    return _serialize_payroll_run(session, row, include_payslips=True)


def calculate_payroll_run(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: PayrollRunCalculateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """14. POST /hr/payroll-runs/calculate — 发起确定性算薪 (Critical, 仅真人, 校验规则已核实)."""
    permission_service.require(principal, "salary_slip:create")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "PayrollRun", permission="salary_slip:create"
    )
    _period_bounds(body.period)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload,
            action="PayrollRun.calculate",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    rule: HrPayrollRule | None
    if body.rule_id is not None:
        rule = session.get(HrPayrollRule, body.rule_id)
        if rule is None:
            raise not_found(message="薪资规则不存在")
        if not rule.verified:
            raise APIError(
                ErrorCode.UNVERIFIED_RULE_VERSION,
                "薪资规则版本未核实，不能用于正式算薪",
                details={"ruleId": str(rule.id), "ruleVersion": rule.rule_version},
                status_code=422,
            )
    else:
        rule = session.scalar(
            select(HrPayrollRule)
            .where(HrPayrollRule.city == body.city, HrPayrollRule.verified.is_(True))
            .order_by(HrPayrollRule.rule_version.desc())
        )
        if rule is None:
            raise APIError(
                ErrorCode.UNVERIFIED_RULE_VERSION,
                f"城市 {body.city} 尚无已核实的薪资规则版本",
                details={"city": body.city},
                status_code=422,
            )

    emp_stmt = apply_hr_scope(
        select(HrEmployee).where(HrEmployee.employment_status.notin_(tuple(_RESIGNED_STATUSES))),
        scope,
        user_id_col=HrEmployee.user_id,
        department_col=HrEmployee.department_code,
    )
    if body.department_code is not None and body.department_code.strip() != "":
        emp_stmt = emp_stmt.where(HrEmployee.department_code == body.department_code.strip())
    if body.employee_ids is not None:
        if not body.employee_ids:
            raise APIError(ErrorCode.VALIDATION_ERROR, "employeeIds 不能为空列表", status_code=422)
        emp_stmt = emp_stmt.where(HrEmployee.id.in_(body.employee_ids))
    employees = list(session.scalars(emp_stmt.order_by(HrEmployee.employee_no.asc())))
    if body.employee_ids is not None and len(employees) != len(set(body.employee_ids)):
        raise APIError(
            ErrorCode.VALIDATION_ERROR, "部分员工不存在或不在数据范围内", status_code=422
        )
    if not employees:
        raise APIError(ErrorCode.VALIDATION_ERROR, "没有符合算薪条件的在职员工", status_code=422)

    run_id = uuid4()
    resolved_rule = rule

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        total_gross = Decimal("0")
        total_tax = Decimal("0")
        total_net = Decimal("0")
        snapshots: list[dict[str, Any]] = []
        slip_rows: list[HrPayslip] = []

        for emp in employees:
            (
                gross,
                social_p,
                housing_p,
                taxable_p,
                tax_p,
                net_p,
                special_ded,
            ) = _compute_employee_payslip_values(
                session,
                emp=emp,
                rule=resolved_rule,
                period=body.period,
                adjustment=Decimal("0"),
            )
            total_gross += gross
            total_tax += tax_p
            total_net += net_p
            snapshots.append(
                {
                    "employeeId": str(emp.id),
                    "baseSalary": str(emp.base_salary_amount),
                    "specialDeduction": str(special_ded),
                    "adjustment": "0",
                }
            )
            slip_rows.append(
                HrPayslip(
                    id=uuid4(),
                    payroll_run_id=run_id,
                    employee_id=emp.id,
                    employee_user_id=emp.user_id,
                    department_code=emp.department_code,
                    period=body.period,
                    currency=body.currency,
                    gross_amount=gross,
                    social_personal_amount=social_p,
                    housing_fund_personal_amount=housing_p,
                    taxable_cumulative_amount=taxable_p,
                    tax_amount=tax_p,
                    net_amount=net_p,
                    rule_version=resolved_rule.rule_version,
                    status="calculated",
                    adjustment_reason=None,
                    published_at=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                    provenance_json=_provenance(principal, "PayrollRun.calculate"),
                )
            )

        input_hash = _compute_run_input_hash(
            period=body.period,
            rule_id=resolved_rule.id,
            rule_version=resolved_rule.rule_version,
            snapshots=snapshots,
        )
        run_row = HrPayrollRun(
            id=run_id,
            period=body.period,
            rule_id=resolved_rule.id,
            rule_version=resolved_rule.rule_version,
            input_hash=input_hash,
            status="calculated",
            employee_count=len(slip_rows),
            currency=body.currency,
            gross_amount=total_gross,
            net_amount=total_net,
            tax_amount=total_tax,
            review_reason=None,
            reviewed_by=None,
            reviewed_at=None,
            submitted_by=None,
            submitted_at=None,
            approval_id=None,
            voucher_id=None,
            published_by=None,
            published_at=None,
            adjustments_json=[],
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "PayrollRun.calculate"),
        )
        session.add(run_row)
        session.flush()
        for slip in slip_rows:
            session.add(slip)
        session.flush()
        detail = _serialize_payroll_run(session, run_row, include_payslips=True)
        return {**detail, "applied": True, **action_audit(before=None, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="salary_slip:create",
            risk_tier=RiskTier.CRITICAL,
            action="PayrollRun.calculate",
            entity="PayrollRun",
            entity_id=run_id,
            payload=payload,
            idempotency_key=idempotency_key,
            source_rule_version=f"{resolved_rule.city}:v{resolved_rule.rule_version}",
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def review_payroll_run(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    run_id_raw: str,
    body: PayrollRunReviewBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """16. POST /hr/payroll-runs/{id}/review — HR 复核 (调整须填原因并重算)."""
    permission_service.require(principal, "salary_slip:review")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "PayrollRun", permission="salary_slip:review"
    )
    run_id = _parse_uuid(run_id_raw, message="薪资批次不存在")
    row = session.get(HrPayrollRun, run_id)
    if row is None or not _payroll_run_visible(session, scope, row):
        raise not_found(message="薪资批次不存在")

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="PayrollRun.review"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    projected = _projected_run_status(session, row)
    if projected not in {"calculated", "reviewed", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"薪资批次当前状态 {projected} 不允许复核",
            status_code=409,
        )

    reason_text = ""
    if body.review_reason is not None and body.review_reason.strip() != "":
        reason_text = body.review_reason.strip()
    elif body.reason is not None and body.reason.strip() != "":
        reason_text = body.reason.strip()
    if body.adjustments and reason_text == "":
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "存在薪资调整时必须填写复核原因",
            details={"field": "reviewReason"},
            status_code=422,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="PayrollRun",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    adjustment_map: dict[UUID, tuple[Decimal, str]] = {}
    for adj in body.adjustments:
        adj_dec, _ = _parse_money_decimal(
            adj.amount, currency=row.currency, field_label="调整金额", allow_negative=True
        )
        adjustment_map[adj.employee_id] = (adj_dec, adj.reason)

    rule = session.get(HrPayrollRule, row.rule_id)
    if rule is None:
        raise not_found(message="薪资批次关联规则不存在")
    resolved_rule = rule

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(HrPayrollRun).where(HrPayrollRun.id == row.id))
        )
        if locked is None:
            raise not_found(message="薪资批次不存在")
        before = _serialize_payroll_run(session, locked, include_payslips=True)
        now = datetime.now(UTC)

        slips = list(
            session.scalars(select(HrPayslip).where(HrPayslip.payroll_run_id == locked.id))
        )
        slip_emp_ids = {s.employee_id for s in slips}
        for target_emp_id in adjustment_map:
            if target_emp_id not in slip_emp_ids:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    f"员工 {target_emp_id} 不在该薪资批次中",
                    status_code=422,
                )

        total_gross = Decimal("0")
        total_tax = Decimal("0")
        total_net = Decimal("0")
        snapshots: list[dict[str, Any]] = []
        adj_records: list[dict[str, Any]] = []

        for slip in slips:
            emp = session.get(HrEmployee, slip.employee_id)
            if emp is None:
                raise not_found(message="员工不存在")
            if slip.employee_id in adjustment_map:
                adj_dec, adj_reason = adjustment_map[slip.employee_id]
                (
                    gross,
                    social_p,
                    housing_p,
                    taxable_p,
                    tax_p,
                    net_p,
                    special_ded,
                ) = _compute_employee_payslip_values(
                    session,
                    emp=emp,
                    rule=resolved_rule,
                    period=locked.period,
                    adjustment=adj_dec,
                )
                slip.gross_amount = gross
                slip.social_personal_amount = social_p
                slip.housing_fund_personal_amount = housing_p
                slip.taxable_cumulative_amount = taxable_p
                slip.tax_amount = tax_p
                slip.net_amount = net_p
                slip.adjustment_reason = adj_reason
                slip.status = "reviewed"
                slip.version += 1
                slip.updated_at = now
                adj_records.append(
                    {
                        "employeeId": str(emp.id),
                        "amountMinor": to_amount_minor(adj_dec),
                        "currency": locked.currency,
                        "reason": adj_reason,
                    }
                )
                adj_str = str(adj_dec)
            else:
                adj_str = "0"
                special_ded = Decimal("0")
                if slip.status == "calculated":
                    slip.status = "reviewed"
                    slip.version += 1
                    slip.updated_at = now
            total_gross += slip.gross_amount
            total_tax += slip.tax_amount
            total_net += slip.net_amount
            snapshots.append(
                {
                    "employeeId": str(emp.id),
                    "baseSalary": str(emp.base_salary_amount),
                    "specialDeduction": str(special_ded),
                    "adjustment": adj_str,
                }
            )

        locked.gross_amount = total_gross
        locked.tax_amount = total_tax
        locked.net_amount = total_net
        locked.input_hash = _compute_run_input_hash(
            period=locked.period,
            rule_id=locked.rule_id,
            rule_version=locked.rule_version,
            snapshots=snapshots,
        )
        if adj_records:
            locked.adjustments_json = adj_records
        locked.review_reason = reason_text if reason_text != "" else locked.review_reason
        locked.reviewed_by = principal.effective_user_id
        locked.reviewed_at = now
        locked.status = "reviewed"
        locked.version += 1
        locked.updated_at = now
        locked.provenance_json = _provenance(principal, "PayrollRun.review")
        session.flush()
        after = _serialize_payroll_run(session, locked, include_payslips=True)
        return {**after, "applied": True, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="salary_slip:review",
            risk_tier=RiskTier.CRITICAL,
            action="PayrollRun.review",
            entity="PayrollRun",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def payroll_run_version(session: Session, entity_id: str) -> int:
    """读取薪资批次当前版本号."""
    row = session.get(HrPayrollRun, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def _assert_payroll_sod(run: HrPayrollRun, approver_id_str: str | None) -> None:
    if approver_id_str is not None:
        restricted: set[str] = set()
        if run.created_by is not None:
            restricted.add(str(run.created_by))
        if run.reviewed_by is not None:
            restricted.add(str(run.reviewed_by))
        if run.submitted_by is not None:
            restricted.add(str(run.submitted_by))
        if approver_id_str in restricted:
            raise APIError(
                ErrorCode.SOD_VIOLATION,
                "算薪人、复核人或提交人不能审批本人经手的薪资批次",
                details={"approverId": approver_id_str},
                status_code=403,
            )


def apply_payroll_run_approve(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后推进薪资批次状态为 approved, 并强校验算薪人/复核人不得自审."""
    run_id = UUID(str(effect["entityId"]))
    locked = session.scalar(
        lock_for_update(session, select(HrPayrollRun).where(HrPayrollRun.id == run_id))
    )
    if locked is None:
        raise not_found(message="薪资批次不存在")
    if locked.approval_id is not None:
        approval_row = session.get(Approval, locked.approval_id)
        if approval_row is not None:
            _assert_payroll_sod(locked, approval_row.approver)
    if locked.status != "pending":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"薪资批次当前状态 {locked.status} 不能审批通过",
            status_code=409,
        )
    before = _serialize_payroll_run(session, locked, include_payslips=False)
    now = datetime.now(UTC)
    locked.status = "approved"
    locked.version += 1
    locked.updated_at = now
    for slip in session.scalars(select(HrPayslip).where(HrPayslip.payroll_run_id == locked.id)):
        slip.status = "approved"
        slip.version += 1
        slip.updated_at = now
    session.flush()
    after = _serialize_payroll_run(session, locked, include_payslips=False)
    return {**after, **action_audit(before=before, after=after)}


register_effect("PayrollRun.submit", apply_payroll_run_approve, payroll_run_version)
register_effect("PayrollRun.approve", apply_payroll_run_approve, payroll_run_version)


def submit_payroll_run(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    run_id_raw: str,
    body: PayrollRunActionBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """17. POST /hr/payroll-runs/{id}/submit — 提交薪资批次审批 (Critical, 禁自审)."""
    permission_service.require(principal, "salary_slip:submit")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "PayrollRun", permission="salary_slip:submit"
    )
    run_id = _parse_uuid(run_id_raw, message="薪资批次不存在")
    row = session.get(HrPayrollRun, run_id)
    if row is None or not _payroll_run_visible(session, scope, row):
        raise not_found(message="薪资批次不存在")

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session, principal, key=idempotency_key, payload=payload, action="PayrollRun.submit"
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    projected = _projected_run_status(session, row)
    if projected != "reviewed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"薪资批次需先完成 HR 复核 (当前状态 {projected})",
            status_code=409,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="PayrollRun",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(HrPayrollRun).where(HrPayrollRun.id == row.id))
        )
        if locked is None:
            raise not_found(message="薪资批次不存在")
        if locked.status != "reviewed":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"薪资批次当前状态 {locked.status} 不允许提交审批",
                status_code=409,
            )
        before = _serialize_payroll_run(session, locked, include_payslips=False)
        now = datetime.now(UTC)

        locked.status = "pending"
        locked.submitted_by = principal.effective_user_id
        locked.submitted_at = now
        locked.version += 1
        locked.updated_at = now
        locked.provenance_json = _provenance(principal, "PayrollRun.submit")
        session.flush()

        effect = build_effect(
            action="PayrollRun.submit",
            entity="PayrollRun",
            entity_id=str(locked.id),
            permission="salary_slip:submit",
            payload=payload,
            bound_version=locked.version,
            risk_tier="critical",
            principal=principal,
            request_id=request_id,
        )
        approval = ApprovalGatewayImpl(session).submit(
            principal=principal,
            entity="PayrollRun",
            action="PayrollRun.submit",
            payload=payload,
            risk_tier="critical",
            approval_type="payrollrun",
            target_id=str(locked.id),
            effect=effect,
            request_id=request_id,
        )
        approval_row = session.get(Approval, approval.approval_id)
        if approval_row is not None:
            restricted_ids = {
                str(uid)
                for uid in (locked.created_by, locked.reviewed_by, locked.submitted_by)
                if uid is not None
            }
            if approval_row.approver_ids is not None:
                filtered = [
                    str(uid) for uid in approval_row.approver_ids if str(uid) not in restricted_ids
                ]
                approval_row.approver_ids = filtered
            if (
                approval_row.state == "auto_effective"
                and approval_row.resolution is not None
                and approval_row.resolution["reason"] == "no_rule"
            ):
                approval_row.state = "pending"
                approval_row.approver_ids = []
            elif approval_row.state == "pending" and approval_row.approver_ids == []:
                # 若规则配置了审批步骤但剔除算薪/复核/提交人后无人可审，退回等待合法审批人.
                raise APIError(
                    ErrorCode.SOD_VIOLATION,
                    "当前审批规则下没有除算薪人/复核人之外的可用审批人",
                    status_code=403,
                )
            session.flush()

        locked.approval_id = approval.approval_id
        session.flush()
        after = _serialize_payroll_run(session, locked, include_payslips=False)
        return {**after, "applied": True, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="salary_slip:submit",
            risk_tier=RiskTier.CRITICAL,
            action="PayrollRun.submit",
            entity="PayrollRun",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def publish_payslips(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    run_id_raw: str,
    body: PayrollRunActionBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """18. POST /hr/payroll-runs/{id}/publish-payslips — 批准后发布工资条并生成工资凭证草稿."""
    permission_service.require(principal, "salary_slip:approve")
    _guard_critical_human(session, principal)
    scope = resolve_hr_scope(
        permission_service, principal, "PayrollRun", permission="salary_slip:approve"
    )
    run_id = _parse_uuid(run_id_raw, message="薪资批次不存在")
    row = session.get(HrPayrollRun, run_id)
    if row is None or not _payroll_run_visible(session, scope, row):
        raise not_found(message="薪资批次不存在")

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload,
            action="PayrollRun.publish_payslips",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.approval_id is None:
        raise APIError(
            ErrorCode.APPROVAL_REQUIRED,
            "薪资批次尚未提交审批，不能发布工资条",
            status_code=409,
        )
    approval_row = session.get(Approval, row.approval_id)
    if approval_row is None or approval_row.state != "approved":
        raise APIError(
            ErrorCode.APPROVAL_REQUIRED,
            "薪资批次审批未通过，不能发布工资条",
            details={"approvalId": str(row.approval_id)},
            status_code=409,
        )
    _assert_payroll_sod(row, approval_row.approver)
    if row.status != "approved" or row.voucher_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"薪资批次当前状态 {row.status} 不允许发布工资条",
            status_code=409,
        )
    if row.gross_amount <= Decimal("0"):
        raise APIError(
            ErrorCode.VALIDATION_ERROR, "薪资总额必须大于零才能生成工资凭证", status_code=422
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="PayrollRun",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(HrPayrollRun).where(HrPayrollRun.id == row.id))
        )
        if locked is None:
            raise not_found(message="薪资批次不存在")
        if locked.status != "approved" or locked.voucher_id is not None:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"薪资批次当前状态 {locked.status} 不允许发布工资条",
                status_code=409,
            )
        before = _serialize_payroll_run(session, locked, include_payslips=False)
        now = datetime.now(UTC)

        accounts = resolve_posting_accounts(allow_placeholder=body.allow_placeholder)
        debit_acct = accounts["admin_expense"]
        net_credit_acct = accounts["other_payable_employee"]
        withheld_credit_acct = accounts["ap"]

        voucher_lines: list[VoucherLineDraft] = [
            VoucherLineDraft(
                line_no=1,
                account_key=debit_acct.key,
                account_code=debit_acct.code,
                account_name=debit_acct.name,
                debit=locked.gross_amount,
                credit=Decimal("0"),
                summary=f"计提 {locked.period} 应付职工薪酬",
                source_ref=f"payroll_run:{locked.id}",
            ),
        ]
        line_no = 2
        if locked.net_amount > Decimal("0"):
            voucher_lines.append(
                VoucherLineDraft(
                    line_no=line_no,
                    account_key=net_credit_acct.key,
                    account_code=net_credit_acct.code,
                    account_name=net_credit_acct.name,
                    debit=Decimal("0"),
                    credit=locked.net_amount,
                    summary=f"应付员工实发工资 {locked.period}",
                    source_ref=f"payroll_run:{locked.id}",
                )
            )
            line_no += 1
        withheld_amount = locked.gross_amount - locked.net_amount
        if withheld_amount > Decimal("0"):
            voucher_lines.append(
                VoucherLineDraft(
                    line_no=line_no,
                    account_key=withheld_credit_acct.key,
                    account_code=withheld_credit_acct.code,
                    account_name=withheld_credit_acct.name,
                    debit=Decimal("0"),
                    credit=withheld_amount,
                    summary=f"代扣个人社保公积金及个税 {locked.period}",
                    source_ref=f"payroll_run:{locked.id}",
                )
            )

        voucher = create_balanced_voucher_draft(
            session,
            store_id=None,
            period=locked.period,
            source_type="payroll_run",
            source_id=str(locked.id),
            currency=locked.currency,
            origin="human",
            created_by=str(principal.effective_user_id),
            on_behalf_of=principal.on_behalf_of,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=tuple(voucher_lines),
            allow_closed_period=False,
            provenance_json={
                "action": "PayrollRun.publish_payslips",
                "payrollRunId": str(locked.id),
                "period": locked.period,
                "ruleVersion": locked.rule_version,
                "inputHash": locked.input_hash,
            },
        )

        for slip in session.scalars(select(HrPayslip).where(HrPayslip.payroll_run_id == locked.id)):
            slip.status = "published"
            slip.published_at = now
            slip.version += 1
            slip.updated_at = now

        locked.status = "published"
        locked.published_by = principal.effective_user_id
        locked.published_at = now
        locked.voucher_id = voucher.id
        locked.version += 1
        locked.updated_at = now
        locked.provenance_json = _provenance(principal, "PayrollRun.publish_payslips")
        session.flush()
        after = _serialize_payroll_run(session, locked, include_payslips=True)
        return {**after, "applied": True, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="salary_slip:approve",
            risk_tier=RiskTier.CRITICAL,
            action="PayrollRun.publish_payslips",
            entity="PayrollRun",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def list_my_payslips(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """24. GET /hr/payslips/mine — 查询本人已发布工资条 (严格本人过滤 + 敏感读审计)."""
    permission_service.require(principal, "salary_slip:read_own")
    effective_user_id = principal.effective_user_id
    if effective_user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    resolve_hr_scope(permission_service, principal, "Payslip", permission="salary_slip:read_own")
    ordering = _resolve_ordering(
        sort, _PAYSLIP_SORT_COLUMNS, [HrPayslip.period.desc(), HrPayslip.published_at.desc()]
    )
    stmt = select(HrPayslip).where(
        HrPayslip.employee_user_id == effective_user_id,
        HrPayslip.status == "published",
    )
    if q is not None and q.strip() != "":
        like = f"%{q.strip()}%"
        stmt = stmt.where(HrPayslip.period.ilike(like))
    rows, total = _paginate(stmt.order_by(*ordering), session, page=page, page_size=page_size)
    DefaultAuditRecorder(session).record(
        principal=principal,
        entity="Payslip",
        action="Payslip.read_mine",
        diff={"sensitiveRead": True, "userId": str(effective_user_id), "count": len(rows)},
        request_id=request_id,
        tool_call_id=tool_call_id,
    )
    return {
        "items": [_serialize_payslip(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


__all__ = [
    "AttendanceImportMetaBody",
    "DepartmentCreateBody",
    "DepartmentDeactivateBody",
    "EmployeeCreateBody",
    "EmployeeStatusBody",
    "EmployeeUpdateBody",
    "LeaveRequestCreateBody",
    "PayrollAdjustmentItem",
    "PayrollRuleCreateBody",
    "PayrollRuleVerifyBody",
    "PayrollRunActionBody",
    "PayrollRunCalculateBody",
    "PayrollRunReviewBody",
    "TaxDeductionCreateBody",
    "apply_leave_request_approve",
    "apply_payroll_run_approve",
    "calculate_payroll_run",
    "create_department",
    "create_employee",
    "create_leave_request",
    "create_payroll_rule",
    "create_tax_deduction",
    "deactivate_department",
    "get_employee",
    "get_payroll_run",
    "import_attendance_upload",
    "leave_request_version",
    "list_attendance_records",
    "list_departments",
    "list_employees",
    "list_leave_requests",
    "list_my_payslips",
    "list_payroll_rules",
    "list_payroll_runs",
    "list_tax_deductions",
    "payroll_run_version",
    "publish_payslips",
    "review_payroll_run",
    "submit_payroll_run",
    "transition_employee_status",
    "update_employee",
    "verify_payroll_rule",
]
