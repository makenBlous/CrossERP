"""费用报销单与费用标准核心业务服务 (P3-01-claims-policies).

覆盖报销单列表/创建/详情/修改/提交审批/出纳打款(生成凭证草稿)与费用标准查询/新建/修改:
- 数据范围严格复用 ``crosserp.exp.scope`` (失败关闭, 不调用 warehouse_scope/store_scope);
- 写入统一经 ``make_action_dispatcher``; ``ExpenseClaim.submit`` 注册 ``register_effect``
  (单级审批不设金额门槛, 保留职责分离); ``ExpenseClaim.pay`` 经
  ``write_service.create_balanced_voucher_draft`` 生成借管理费用/贷银行存款的平衡凭证草稿;
- 金额统一使用 ``Money`` 万分位整数/``Decimal``, 禁止 float.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictBool, StrictInt, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, Money
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import lock_for_update, uuid_text_match
from crosserp.db.schema import (
    Approval,
    AppUser,
    AuditLog,
    Budget,
    EntityVersion,
    ExpenseClaim,
    ExpensePolicy,
    TravelRequest,
)
from crosserp.exp.scope import (
    DEFAULT_DEPARTMENT,
    apply_exp_scope,
    ensure_claim_pay_scope,
    ensure_exp_record_visible,
    ensure_exp_record_writable,
    resolve_exp_scope,
)
from crosserp.ledger.write_service import create_balanced_voucher_draft, resolve_posting_accounts
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

_SHANGHAI_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
_MINOR_DIVISOR = Decimal(10000)
_PENDING_APPROVAL_STATES = frozenset({"pending", "awaiting_initiator", "initiator_confirmed"})

_CLAIM_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": ExpenseClaim.created_at,
    "updatedAt": ExpenseClaim.updated_at,
    "claimNo": ExpenseClaim.claim_no,
    "department": ExpenseClaim.department,
    "status": ExpenseClaim.status,
    "total": ExpenseClaim.total,
    "version": ExpenseClaim.version,
}

_POLICY_SORT_COLUMNS: dict[str, Any] = {
    "code": ExpensePolicy.code,
    "name": ExpensePolicy.name,
    "category": ExpensePolicy.category,
    "createdAt": ExpensePolicy.created_at,
    "updatedAt": ExpensePolicy.updated_at,
    "version": ExpensePolicy.version,
}


class ExpenseClaimLineInput(CamelModel):
    """报销单明细行入参."""

    category: str = Field(default="general", min_length=1, max_length=64)
    description: str = Field(default="", max_length=512)
    amount: Money
    policy_id: UUID | None = Field(default=None, alias="policyId")
    occurred_on: str | None = Field(default=None, alias="occurredOn", max_length=32)

    @field_validator("category")
    @classmethod
    def _validate_category(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned == "":
            raise ValueError("费用类别不能为空")
        return cleaned

    @field_validator("amount")
    @classmethod
    def _validate_amount(cls, value: Money) -> Money:
        if value.amount_minor <= 0:
            raise ValueError("报销明细金额必须大于 0")
        return Money(amountMinor=value.amount_minor, currency=value.currency.upper())


class ExpenseClaimAttachmentInput(CamelModel):
    """报销单附件引用."""

    file_id: str = Field(alias="fileId", min_length=1, max_length=128)
    name: str | None = Field(default=None, max_length=255)
    size: int | None = Field(default=None, ge=0)
    sha256: str | None = Field(default=None, max_length=128)
    content_type: str | None = Field(default=None, alias="contentType", max_length=128)


class ExpenseClaimCreateBody(CamelModel):
    """新建报销单入参."""

    employee_id: UUID | None = Field(default=None, alias="employeeId")
    department: str = Field(default=DEFAULT_DEPARTMENT, min_length=1, max_length=64)
    claim_no: str | None = Field(default=None, alias="claimNo", max_length=64)
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    lines: list[ExpenseClaimLineInput] = Field(min_length=1)
    attachments: list[ExpenseClaimAttachmentInput] = Field(default_factory=list)
    total: Money | None = Field(default=None)
    budget_id: UUID | None = Field(default=None, alias="budgetId")
    travel_request_id: UUID | None = Field(default=None, alias="travelRequestId")
    policy_id: UUID | None = Field(default=None, alias="policyId")
    over_cap_reason: str | None = Field(default=None, alias="overCapReason", max_length=500)

    @field_validator("department")
    @classmethod
    def _validate_department(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned == "":
            raise ValueError("部门不能为空")
        return cleaned

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if len(cleaned) != 3 or not cleaned.isalpha():
            raise ValueError("currency 必须是 3 位大写 ISO 代码")
        return cleaned


class ExpenseClaimUpdateBody(CamelModel):
    """修改草稿/驳回态报销单入参."""

    department: str | None = Field(default=None, min_length=1, max_length=64)
    claim_no: str | None = Field(default=None, alias="claimNo", max_length=64)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    lines: list[ExpenseClaimLineInput] | None = Field(default=None, min_length=1)
    attachments: list[ExpenseClaimAttachmentInput] | None = Field(default=None)
    total: Money | None = Field(default=None)
    budget_id: UUID | None = Field(default=None, alias="budgetId")
    travel_request_id: UUID | None = Field(default=None, alias="travelRequestId")
    policy_id: UUID | None = Field(default=None, alias="policyId")
    over_cap_reason: str | None = Field(default=None, alias="overCapReason", max_length=500)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("department")
    @classmethod
    def _validate_department(cls, value: str | None) -> str | None:
        if value is not None:
            cleaned = value.strip()
            if cleaned == "":
                raise ValueError("部门不能为空")
            return cleaned
        return value

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str | None) -> str | None:
        if value is not None:
            cleaned = value.strip().upper()
            if len(cleaned) != 3 or not cleaned.isalpha():
                raise ValueError("currency 必须是 3 位大写 ISO 代码")
            return cleaned
        return value


class ExpenseClaimActionBody(CamelModel):
    """提交审批与确认打款入参."""

    comment: str | None = Field(default=None, max_length=500)
    reason: str | None = Field(default=None, max_length=500)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    payment_account: str | None = Field(
        default=None, alias="paymentAccount", min_length=1, max_length=64
    )
    period: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    allow_placeholder: StrictBool = Field(default=False, alias="allowPlaceholder")


class ExpensePolicyCreateBody(CamelModel):
    """新建费用标准入参."""

    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    category: str = Field(default="general", min_length=1, max_length=64)
    currency: str = Field(default="CNY", min_length=3, max_length=3)
    cap_amount: Money | None = Field(default=None, alias="capAmount")
    rules: dict[str, Any] = Field(default_factory=dict)
    active: StrictBool = Field(default=True)

    @field_validator("code", "name", "category")
    @classmethod
    def _validate_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned == "":
            raise ValueError("字段不能为空白")
        return cleaned

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if len(cleaned) != 3 or not cleaned.isalpha():
            raise ValueError("currency 必须是 3 位大写 ISO 代码")
        return cleaned


class ExpensePolicyUpdateBody(CamelModel):
    """修改费用标准入参."""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    category: str | None = Field(default=None, min_length=1, max_length=64)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    cap_amount: Money | None = Field(default=None, alias="capAmount")
    rules: dict[str, Any] | None = Field(default=None)
    active: StrictBool | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("name", "category")
    @classmethod
    def _validate_non_blank(cls, value: str | None) -> str | None:
        if value is not None:
            cleaned = value.strip()
            if cleaned == "":
                raise ValueError("字段不能为空白")
            return cleaned
        return value

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str | None) -> str | None:
        if value is not None:
            cleaned = value.strip().upper()
            if len(cleaned) != 3 or not cleaned.isalpha():
                raise ValueError("currency 必须是 3 位大写 ISO 代码")
            return cleaned
        return value


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _money_payload(amount: Decimal, currency: str) -> dict[str, Any]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _minor_to_decimal(amount_minor: int) -> Decimal:
    return Decimal(amount_minor) / _MINOR_DIVISOR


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
    """校验乐观锁并返回传给 ActionDispatcher 的版本号 (未同步基线时放行内部比对)."""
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


def _build_provenance(
    principal: Principal,
    *,
    action: str,
    over_cap_reason: str | None,
    extra: dict[str, Any] | None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "actionId": action,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }
    if over_cap_reason is not None and over_cap_reason.strip() != "":
        data["overCapReason"] = over_cap_reason.strip()
    if extra is not None:
        for key, value in extra.items():
            data[key] = value
    return data


def _is_claim_submit_approval(row: Approval) -> bool:
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] == "ExpenseClaim.submit"
    return False


def _latest_claim_update_after_reject(
    session: Session, claim_id: UUID, rejected_approval: Approval
) -> bool:
    reject_seq = session.scalar(
        select(func.max(AuditLog.seq)).where(
            AuditLog.approval_id == rejected_approval.id,
            AuditLog.action == "approval.reject",
        )
    )
    update_seq = session.scalar(
        select(func.max(AuditLog.seq))
        .select_from(EntityVersion)
        .join(AuditLog, AuditLog.id == EntityVersion.audit_log_id)
        .where(
            EntityVersion.entity_type == "ExpenseClaim",
            EntityVersion.entity_id == str(claim_id),
            EntityVersion.action_id == "ExpenseClaim.update",
        )
    )
    if update_seq is not None and reject_seq is not None:
        return int(update_seq) > int(reject_seq)
    return bool(update_seq is not None and reject_seq is None)


def _projected_claim_status(
    session: Session, row: ExpenseClaim, submit_approvals: Sequence[Approval]
) -> str:
    if row.status != "draft":
        return row.status
    if any(item.state in _PENDING_APPROVAL_STATES for item in submit_approvals):
        return "pending"
    if submit_approvals and submit_approvals[0].state == "rejected":
        if _latest_claim_update_after_reject(session, row.id, submit_approvals[0]):
            return "draft"
        return "rejected"
    return row.status


def _projected_statuses_for_claims(
    session: Session, rows: Sequence[ExpenseClaim]
) -> dict[UUID, str]:
    result: dict[UUID, str] = {row.id: row.status for row in rows}
    draft_ids = [row.id for row in rows if row.status == "draft"]
    if not draft_ids:
        return result
    grouped: dict[UUID, list[Approval]] = {cid: [] for cid in draft_ids}
    approvals = session.scalars(
        select(Approval)
        .where(
            Approval.target_type == "ExpenseClaim",
            Approval.target_id.in_([str(cid) for cid in draft_ids]),
        )
        .order_by(Approval.requested_at.desc(), Approval.id.desc())
    )
    for item in approvals:
        if _is_claim_submit_approval(item):
            grouped[UUID(item.target_id)].append(item)
    for row in rows:
        if row.status == "draft":
            result[row.id] = _projected_claim_status(session, row, grouped[row.id])
    return result


def _projected_status_for_claim(session: Session, row: ExpenseClaim) -> str:
    return _projected_statuses_for_claims(session, [row])[row.id]


def serialize_claim(
    row: ExpenseClaim,
    *,
    projected_status: str,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """将报销单 ORM 对象序列化为 OpenAPI ExpenseClaim 响应字典."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "claimNo": row.claim_no,
        "employeeId": str(row.employee_id),
        "department": row.department,
        "status": projected_status,
        "total": _money_payload(row.total, row.currency),
        "currency": row.currency,
        "lines": row.lines_json,
        "attachments": row.attachments_json,
        "budgetId": None if row.budget_id is None else str(row.budget_id),
        "travelRequestId": None if row.travel_request_id is None else str(row.travel_request_id),
        "policyId": None if row.policy_id is None else str(row.policy_id),
        "voucherId": None if row.voucher_id is None else str(row.voucher_id),
        "origin": row.origin,
        "paidBy": None if row.paid_by is None else str(row.paid_by),
        "paidAt": None if row.paid_at is None else row.paid_at.astimezone(UTC).isoformat(),
        "paymentAccount": row.payment_account,
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }
    return permission_service.serialize(principal, record, {})


def serialize_policy(
    row: ExpensePolicy,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """将费用标准 ORM 对象序列化为响应字典."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "code": row.code,
        "name": row.name,
        "category": row.category,
        "currency": row.currency,
        "capAmount": None
        if row.cap_amount is None
        else _money_payload(row.cap_amount, row.currency),
        "rules": row.rules_json,
        "active": row.active,
        "status": "active" if row.active else "inactive",
        "version": row.version,
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
        "provenance": row.provenance_json,
    }
    return permission_service.serialize(principal, record, {})


def _resolve_claim_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (ExpenseClaim.created_at.desc(), ExpenseClaim.id.desc())
    descending = sort.startswith("-")
    field = sort[1:] if descending else sort
    if field not in _CLAIM_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_FAILED, "sort 字段不支持", status_code=422)
    col = _CLAIM_SORT_COLUMNS[field]
    return (
        col.desc() if descending else col.asc(),
        ExpenseClaim.id.desc() if descending else ExpenseClaim.id.asc(),
    )


def _resolve_policy_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (ExpensePolicy.code.asc(), ExpensePolicy.id.asc())
    descending = sort.startswith("-")
    field = sort[1:] if descending else sort
    if field not in _POLICY_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_FAILED, "sort 字段不支持", status_code=422)
    col = _POLICY_SORT_COLUMNS[field]
    return (
        col.desc() if descending else col.asc(),
        ExpensePolicy.id.desc() if descending else ExpensePolicy.id.asc(),
    )


def _matches_claim_query(row: ExpenseClaim, projected_status: str, q_raw: str) -> bool:
    needle = q_raw.strip().casefold()
    candidates = [
        str(row.id),
        row.id.hex,
        str(row.employee_id),
        row.employee_id.hex,
        row.department,
        row.status,
        projected_status,
        row.currency,
        row.origin,
    ]
    if row.claim_no is not None:
        candidates.append(row.claim_no)
    return any(needle in part.casefold() for part in candidates)


def list_expense_claims(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """按个人/部门/全部数据范围分页查询报销单列表."""
    permission_service.require(principal, "expense_claim:read")
    scope = resolve_exp_scope(permission_service, principal, "ExpenseClaim")
    stmt = apply_exp_scope(
        select(ExpenseClaim),
        scope,
        employee_col=ExpenseClaim.employee_id,
        department_col=ExpenseClaim.department,
    )
    if q is not None and q.strip() != "":
        needle = q.strip()
        pattern = f"%{needle}%"
        q_lower = needle.casefold()
        text_cond = or_(
            uuid_text_match(ExpenseClaim.id, needle),
            uuid_text_match(ExpenseClaim.employee_id, needle),
            ExpenseClaim.claim_no.ilike(pattern),
            ExpenseClaim.department.ilike(pattern),
            ExpenseClaim.status.ilike(pattern),
            ExpenseClaim.currency.ilike(pattern),
            ExpenseClaim.origin.ilike(pattern),
        )
        if q_lower in "pending" or q_lower in "rejected":
            stmt = stmt.where(or_(text_cond, ExpenseClaim.status == "draft"))
        else:
            stmt = stmt.where(text_cond)
    stmt = stmt.order_by(*_resolve_claim_ordering(sort))
    rows = list(session.scalars(stmt))
    statuses = _projected_statuses_for_claims(session, rows)
    if q is not None and q.strip() != "":
        rows = [row for row in rows if _matches_claim_query(row, statuses[row.id], q)]
    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    items = [
        serialize_claim(
            row,
            projected_status=statuses[row.id],
            principal=principal,
            permission_service=permission_service,
        )
        for row in page_rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def get_expense_claim(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    claim_id_raw: str,
) -> dict[str, Any]:
    """查询单条报销单详情; 越权或不存在均返回 404."""
    permission_service.require(principal, "expense_claim:read")
    scope = resolve_exp_scope(permission_service, principal, "ExpenseClaim")
    claim_id = _parse_uuid(claim_id_raw, message="报销单不存在")
    row = session.get(ExpenseClaim, claim_id)
    if row is None:
        raise not_found(message="报销单不存在")
    ensure_exp_record_visible(scope, employee_id=row.employee_id, department=row.department)
    projected = _projected_status_for_claim(session, row)
    return serialize_claim(
        row,
        projected_status=projected,
        principal=principal,
        permission_service=permission_service,
    )


def _normalize_lines_and_total(
    lines: Sequence[ExpenseClaimLineInput],
    *,
    currency: str,
    explicit_total: Money | None,
) -> tuple[list[dict[str, Any]], Decimal]:
    total_minor = 0
    serialized_lines: list[dict[str, Any]] = []
    for idx, line in enumerate(lines, start=1):
        if line.amount.currency != currency:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"第 {idx} 行明细币种 {line.amount.currency} 与报销币种 {currency} 不一致",
                status_code=422,
            )
        total_minor += line.amount.amount_minor
        line_dict: dict[str, Any] = {
            "lineNo": idx,
            "category": line.category,
            "description": line.description,
            "amount": {"amountMinor": line.amount.amount_minor, "currency": currency},
        }
        if line.policy_id is not None:
            line_dict["policyId"] = str(line.policy_id)
        if line.occurred_on is not None:
            line_dict["occurredOn"] = line.occurred_on
        serialized_lines.append(line_dict)
    if explicit_total is not None:
        if explicit_total.currency.upper() != currency:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "报销总额币种与报销单币种不一致",
                status_code=422,
            )
        if explicit_total.amount_minor != total_minor:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "报销总额必须等于各明细行金额之和",
                details={"expectedMinor": total_minor, "actualMinor": explicit_total.amount_minor},
                status_code=422,
            )
    return serialized_lines, _minor_to_decimal(total_minor)


def _normalize_attachments(
    attachments: Sequence[ExpenseClaimAttachmentInput],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in attachments:
        entry: dict[str, Any] = {"fileId": item.file_id}
        if item.name is not None:
            entry["name"] = item.name
        if item.size is not None:
            entry["size"] = item.size
        if item.sha256 is not None:
            entry["sha256"] = item.sha256
        if item.content_type is not None:
            entry["contentType"] = item.content_type
        result.append(entry)
    return result


def _validate_policy_for_amount(
    policy: ExpensePolicy,
    *,
    amount: Decimal,
    currency: str,
    over_cap_reason: str | None,
) -> None:
    if not policy.active:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"费用标准 {policy.code} 未激活",
            details={"policyId": str(policy.id)},
            status_code=422,
        )
    if policy.cap_amount is not None:
        if policy.currency.upper() != currency.upper():
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"费用标准 {policy.code} 币种 {policy.currency} 与报销币种 {currency} 不一致",
                status_code=422,
            )
        if amount > policy.cap_amount and (
            over_cap_reason is None or over_cap_reason.strip() == ""
        ):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"报销金额超出费用标准 {policy.code} 上限, 必须填写超标准原因",
                details={
                    "rule": "EXPENSE_POLICY_CAP_EXCEEDED",
                    "policyId": str(policy.id),
                    "policyCode": policy.code,
                    "capAmountMinor": to_amount_minor(policy.cap_amount),
                    "claimAmountMinor": to_amount_minor(amount),
                },
                status_code=422,
            )


def _validate_claim_policies(
    session: Session,
    *,
    claim_policy_id: UUID | None,
    lines_data: Sequence[dict[str, Any]],
    total_amount: Decimal,
    currency: str,
    over_cap_reason: str | None,
) -> None:
    if claim_policy_id is not None:
        policy = session.get(ExpensePolicy, claim_policy_id)
        if policy is None:
            raise not_found(message="费用标准不存在")
        _validate_policy_for_amount(
            policy, amount=total_amount, currency=currency, over_cap_reason=over_cap_reason
        )

    category_totals: dict[str, Decimal] = {}
    for line in lines_data:
        line_amount = _minor_to_decimal(int(line["amount"]["amountMinor"]))
        cat = str(line["category"])
        category_totals[cat] = (
            category_totals[cat] + line_amount if cat in category_totals else line_amount
        )
        if "policyId" in line and line["policyId"] is not None:
            line_policy = session.get(ExpensePolicy, UUID(str(line["policyId"])))
            if line_policy is None:
                raise not_found(message="明细关联费用标准不存在")
            _validate_policy_for_amount(
                line_policy, amount=line_amount, currency=currency, over_cap_reason=over_cap_reason
            )

    if category_totals:
        active_policies = list(
            session.scalars(
                select(ExpensePolicy).where(
                    ExpensePolicy.active.is_(True),
                    ExpensePolicy.category.in_(tuple(category_totals)),
                    ExpensePolicy.currency == currency,
                )
            )
        )
        for policy in active_policies:
            _validate_policy_for_amount(
                policy,
                amount=category_totals[policy.category],
                currency=currency,
                over_cap_reason=over_cap_reason,
            )


def _validate_budget_link(
    session: Session,
    *,
    budget_id: UUID | None,
    department: str,
    currency: str,
    total_amount: Decimal,
    check_capacity: bool,
) -> None:
    if budget_id is not None:
        budget = session.get(Budget, budget_id)
        if budget is None:
            raise not_found(message="预算不存在")
        if budget.status != "active":
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"预算状态 {budget.status} 不允许报销占用",
                details={"budgetId": str(budget.id), "status": budget.status},
                status_code=422,
            )
        if budget.department != department:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"报销部门 {department} 与预算部门 {budget.department} 不一致",
                status_code=422,
            )
        if budget.currency.upper() != currency.upper():
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"报销币种 {currency} 与预算币种 {budget.currency} 不一致",
                status_code=422,
            )
        if check_capacity and budget.used + total_amount > budget.amount:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "超出部门预算可用额度",
                details={
                    "rule": "BUDGET_EXCEEDED",
                    "budgetId": str(budget.id),
                    "availableMinor": to_amount_minor(budget.amount - budget.used),
                    "claimTotalMinor": to_amount_minor(total_amount),
                },
                status_code=422,
            )


def _validate_travel_request_link(session: Session, travel_request_id: UUID | None) -> None:
    if travel_request_id is not None:
        row = session.get(TravelRequest, travel_request_id)
        if row is None:
            raise not_found(message="出差申请不存在")


def create_expense_claim(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: ExpenseClaimCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建报销单草稿 (high 风险, AI 起草待确认, 真人直接建草稿)."""
    permission_service.require(principal, "expense_claim:create")
    scope = resolve_exp_scope(permission_service, principal, "ExpenseClaim")
    target_employee_id = (
        principal.effective_user_id if body.employee_id is None else body.employee_id
    )
    if target_employee_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    ensure_exp_record_writable(scope, employee_id=target_employee_id, department=body.department)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload,
            action="ExpenseClaim.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    employee = session.get(AppUser, target_employee_id)
    if employee is None:
        raise not_found(message="报销员工不存在")

    serialized_lines, total_amount = _normalize_lines_and_total(
        body.lines, currency=body.currency, explicit_total=body.total
    )
    serialized_attachments = _normalize_attachments(body.attachments)
    _validate_claim_policies(
        session,
        claim_policy_id=body.policy_id,
        lines_data=serialized_lines,
        total_amount=total_amount,
        currency=body.currency,
        over_cap_reason=body.over_cap_reason,
    )
    _validate_budget_link(
        session,
        budget_id=body.budget_id,
        department=body.department,
        currency=body.currency,
        total_amount=total_amount,
        check_capacity=False,
    )
    _validate_travel_request_link(session, body.travel_request_id)

    claim_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        period_prefix = now.astimezone(_SHANGHAI_TZ).strftime("%Y%m")
        claim_no = (
            f"CLM-{period_prefix}-{claim_id.hex[:8].upper()}"
            if body.claim_no is None or body.claim_no.strip() == ""
            else body.claim_no.strip()
        )
        row = ExpenseClaim(
            id=claim_id,
            claim_no=claim_no,
            employee_id=target_employee_id,
            department=body.department,
            status="draft",
            currency=body.currency,
            total=total_amount,
            lines_json=serialized_lines,
            attachments_json=serialized_attachments,
            budget_id=body.budget_id,
            travel_request_id=body.travel_request_id,
            policy_id=body.policy_id,
            voucher_id=None,
            origin="agent" if principal.is_agent else "human",
            paid_by=None,
            paid_at=None,
            payment_account=None,
            version=1,
            created_by=principal.user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_build_provenance(
                principal,
                action="ExpenseClaim.create",
                over_cap_reason=body.over_cap_reason,
                extra=None,
            ),
        )
        session.add(row)
        session.flush()
        detail = serialize_claim(
            row,
            projected_status=row.status,
            principal=principal,
            permission_service=permission_service,
        )
        return {**detail, **action_audit(before=None, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="expense_claim:create",
            risk_tier=RiskTier.HIGH,
            action="ExpenseClaim.create",
            entity="ExpenseClaim",
            entity_id=claim_id,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def update_expense_claim(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    claim_id_raw: str,
    body: ExpenseClaimUpdateBody,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """修改草稿或被驳回的报销单 (high 风险, http 幂等, 乐观锁)."""
    permission_service.require(principal, "expense_claim:write")
    scope = resolve_exp_scope(permission_service, principal, "ExpenseClaim")
    claim_id = _parse_uuid(claim_id_raw, message="报销单不存在")
    row = session.get(ExpenseClaim, claim_id)
    if row is None:
        raise not_found(message="报销单不存在")
    ensure_exp_record_writable(scope, employee_id=row.employee_id, department=row.department)

    updatable_fields = body.model_fields_set - {"expected_version"}
    if not updatable_fields:
        raise APIError(ErrorCode.VALIDATION_FAILED, "至少需要提供一个更新字段", status_code=422)

    projected = _projected_status_for_claim(session, row)
    if projected not in {"draft", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"报销单当前状态 {projected} 不允许修改",
            status_code=409,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="ExpenseClaim",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    target_department = body.department if body.department is not None else row.department
    ensure_exp_record_writable(scope, employee_id=row.employee_id, department=target_department)
    target_currency = body.currency if body.currency is not None else row.currency

    if body.lines is not None:
        next_lines, next_total = _normalize_lines_and_total(
            body.lines, currency=target_currency, explicit_total=body.total
        )
    else:
        if body.currency is not None and body.currency != row.currency:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "修改报销币种时必须同时更新明细行",
                status_code=422,
            )
        next_lines = list(row.lines_json)
        if body.total is not None:
            if body.total.currency.upper() != target_currency:
                raise APIError(ErrorCode.VALIDATION_FAILED, "总额币种不一致", status_code=422)
            if body.total.amount_minor != to_amount_minor(row.total):
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "未更新明细时总额必须与当前明细合计一致",
                    status_code=422,
                )
        next_total = row.total

    next_attachments = (
        _normalize_attachments(body.attachments)
        if body.attachments is not None
        else list(row.attachments_json)
    )
    next_budget_id = body.budget_id if "budget_id" in body.model_fields_set else row.budget_id
    next_travel_id = (
        body.travel_request_id
        if "travel_request_id" in body.model_fields_set
        else row.travel_request_id
    )
    next_policy_id = body.policy_id if "policy_id" in body.model_fields_set else row.policy_id
    existing_over_cap = (
        str(row.provenance_json["overCapReason"])
        if type(row.provenance_json) is dict
        and "overCapReason" in row.provenance_json
        and row.provenance_json["overCapReason"] is not None
        else None
    )
    next_over_cap = (
        body.over_cap_reason if "over_cap_reason" in body.model_fields_set else existing_over_cap
    )

    _validate_claim_policies(
        session,
        claim_policy_id=next_policy_id,
        lines_data=next_lines,
        total_amount=next_total,
        currency=target_currency,
        over_cap_reason=next_over_cap,
    )
    _validate_budget_link(
        session,
        budget_id=next_budget_id,
        department=target_department,
        currency=target_currency,
        total_amount=next_total,
        check_capacity=False,
    )
    _validate_travel_request_link(session, next_travel_id)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(ExpenseClaim).where(ExpenseClaim.id == row.id))
        )
        if locked is None:
            raise not_found(message="报销单不存在")
        before = serialize_claim(
            locked,
            projected_status=projected,
            principal=principal,
            permission_service=permission_service,
        )
        now = datetime.now(UTC)
        if body.claim_no is not None:
            cleaned_no = body.claim_no.strip()
            if cleaned_no == "":
                raise APIError(ErrorCode.VALIDATION_FAILED, "报销单号不能为空", status_code=422)
            locked.claim_no = cleaned_no
        locked.department = target_department
        locked.currency = target_currency
        locked.lines_json = next_lines
        locked.total = next_total
        locked.attachments_json = next_attachments
        locked.budget_id = next_budget_id
        locked.travel_request_id = next_travel_id
        locked.policy_id = next_policy_id
        locked.status = "draft"
        locked.version += 1
        locked.updated_at = now
        locked.provenance_json = _build_provenance(
            principal,
            action="ExpenseClaim.update",
            over_cap_reason=next_over_cap,
            extra=None,
        )
        session.flush()
        after = serialize_claim(
            locked,
            projected_status="draft",
            principal=principal,
            permission_service=permission_service,
        )
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="expense_claim:write",
            risk_tier=RiskTier.HIGH,
            action="ExpenseClaim.update",
            entity="ExpenseClaim",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=None,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def expense_claim_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与乐观锁校验的当前报销单版本号读取."""
    row = session.get(ExpenseClaim, UUID(entity_id))
    if row is None:
        raise not_found(message="报销单不存在")
    return int(row.version)


def _execute_expense_claim_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    claim_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    permission_service.require(principal, "expense_claim:submit")
    scope = resolve_exp_scope(permission_service, principal, "ExpenseClaim")
    row = session.scalar(
        lock_for_update(session, select(ExpenseClaim).where(ExpenseClaim.id == claim_id))
    )
    if row is None:
        raise not_found(message="报销单不存在")
    ensure_exp_record_writable(scope, employee_id=row.employee_id, department=row.department)

    if int(row.version) != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(row.version)},
        )
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"报销单当前状态 {row.status} 不允许审批生效",
            status_code=409,
        )

    over_cap_reason = (
        str(row.provenance_json["overCapReason"])
        if type(row.provenance_json) is dict
        and "overCapReason" in row.provenance_json
        and row.provenance_json["overCapReason"] is not None
        else None
    )
    _validate_claim_policies(
        session,
        claim_policy_id=row.policy_id,
        lines_data=row.lines_json,
        total_amount=row.total,
        currency=row.currency,
        over_cap_reason=over_cap_reason,
    )

    now = datetime.now(UTC)
    if row.budget_id is not None:
        budget = session.scalar(
            lock_for_update(session, select(Budget).where(Budget.id == row.budget_id))
        )
        if budget is None:
            raise not_found(message="预算不存在")
        if budget.status != "active":
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"预算状态 {budget.status} 不允许报销占用",
                status_code=422,
            )
        if budget.department != row.department:
            raise APIError(ErrorCode.VALIDATION_FAILED, "报销部门与预算部门不一致", status_code=422)
        if budget.currency.upper() != row.currency.upper():
            raise APIError(ErrorCode.VALIDATION_FAILED, "报销币种与预算币种不一致", status_code=422)
        if budget.used + row.total > budget.amount:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "超出部门预算可用额度",
                details={
                    "rule": "BUDGET_EXCEEDED",
                    "budgetId": str(budget.id),
                    "availableMinor": to_amount_minor(budget.amount - budget.used),
                    "claimTotalMinor": to_amount_minor(row.total),
                },
                status_code=422,
            )
        budget.used = budget.used + row.total
        budget.version += 1
        budget.updated_at = now

    before = serialize_claim(
        row,
        projected_status="pending",
        principal=principal,
        permission_service=permission_service,
    )
    row.status = "approved"
    row.version += 1
    row.updated_at = now
    session.flush()
    after = serialize_claim(
        row,
        projected_status="approved",
        principal=principal,
        permission_service=permission_service,
    )
    return {**after, **action_audit(before=before, after=after)}


def submit_expense_claim(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    claim_id_raw: str,
    body: ExpenseClaimActionBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """报销单提交单级审批 (不设金额门槛, 保留职责分离; 批准后置 approved 并累加 Budget.used)."""
    permission_service.require(principal, "expense_claim:submit")
    scope = resolve_exp_scope(permission_service, principal, "ExpenseClaim")
    claim_id = _parse_uuid(claim_id_raw, message="报销单不存在")
    row = session.get(ExpenseClaim, claim_id)
    if row is None:
        raise not_found(message="报销单不存在")
    ensure_exp_record_writable(scope, employee_id=row.employee_id, department=row.department)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload,
            action="ExpenseClaim.submit",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    projected = _projected_status_for_claim(session, row)
    if projected not in {"draft", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"报销单当前状态 {projected} 不允许提交审批",
            status_code=409,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="ExpenseClaim",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    over_cap_reason = (
        str(row.provenance_json["overCapReason"])
        if type(row.provenance_json) is dict
        and "overCapReason" in row.provenance_json
        and row.provenance_json["overCapReason"] is not None
        else None
    )
    _validate_claim_policies(
        session,
        claim_policy_id=row.policy_id,
        lines_data=row.lines_json,
        total_amount=row.total,
        currency=row.currency,
        over_cap_reason=over_cap_reason,
    )
    _validate_budget_link(
        session,
        budget_id=row.budget_id,
        department=row.department,
        currency=row.currency,
        total_amount=row.total,
        check_capacity=True,
    )

    bound_version = row.version
    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="expense_claim:submit",
            risk_tier=RiskTier.HIGH,
            action="ExpenseClaim.submit",
            entity="ExpenseClaim",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_expense_claim_submit(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=bound_version,
            ),
        ),
    )


def apply_expense_claim_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后由执行器回调完成报销批准与预算累加."""
    return _execute_expense_claim_submit(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
    )


register_effect("ExpenseClaim.submit", apply_expense_claim_submit, expense_claim_version)


def pay_expense_claim(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    claim_id_raw: str,
    body: ExpenseClaimActionBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """出纳确认打款 (critical 风险, AI 禁用, 仅 approved 态可打款并生成平衡凭证草稿)."""
    permission_service.require(principal, "payment_entry:submit")
    if principal.is_agent:
        raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行高危动作")
    scope = resolve_exp_scope(
        permission_service, principal, "ExpenseClaim", permission="payment_entry:submit"
    )
    payment_account = (
        "bank_deposit_default"
        if body.payment_account is None or body.payment_account.strip() == ""
        else body.payment_account.strip()
    )

    claim_id = _parse_uuid(claim_id_raw, message="报销单不存在")
    row = session.get(ExpenseClaim, claim_id)
    if row is None:
        raise not_found(message="报销单不存在")
    ensure_claim_pay_scope(scope, payment_account=payment_account)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload,
            action="ExpenseClaim.pay",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    projected = _projected_status_for_claim(session, row)
    if projected != "approved" or row.voucher_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"报销单当前状态 {projected} 不允许打款 (仅已批准报销单可打款)",
            status_code=409,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="ExpenseClaim",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(ExpenseClaim).where(ExpenseClaim.id == row.id))
        )
        if locked is None:
            raise not_found(message="报销单不存在")
        if locked.status != "approved" or locked.voucher_id is not None:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"报销单当前状态 {locked.status} 不允许打款",
                status_code=409,
            )
        now = datetime.now(UTC)
        period = (
            now.astimezone(_SHANGHAI_TZ).strftime("%Y-%m") if body.period is None else body.period
        )
        accounts = resolve_posting_accounts(allow_placeholder=body.allow_placeholder)
        debit_acct = accounts["admin_expense"]
        credit_acct = accounts["bank_deposit"]
        claim_label = str(locked.id) if locked.claim_no is None else locked.claim_no
        voucher_lines = (
            VoucherLineDraft(
                line_no=1,
                account_key=debit_acct.key,
                account_code=debit_acct.code,
                account_name=debit_acct.name,
                debit=locked.total,
                credit=Decimal("0"),
                summary=f"费用报销打款 {claim_label}",
                source_ref=f"expense_claim:{locked.id}",
            ),
            VoucherLineDraft(
                line_no=2,
                account_key=credit_acct.key,
                account_code=credit_acct.code,
                account_name=credit_acct.name,
                debit=Decimal("0"),
                credit=locked.total,
                summary=f"银行付款 {payment_account} ({claim_label})",
                source_ref=f"expense_claim:{locked.id}",
            ),
        )
        voucher = create_balanced_voucher_draft(
            session,
            store_id=None,
            period=period,
            source_type="expense_claim_pay",
            source_id=str(locked.id),
            currency=locked.currency,
            origin="human",
            created_by=str(principal.user_id),
            on_behalf_of=principal.on_behalf_of,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=voucher_lines,
            allow_closed_period=False,
            provenance_json={
                "action": "ExpenseClaim.pay",
                "claimId": str(locked.id),
                "claimNo": locked.claim_no,
                "employeeId": str(locked.employee_id),
                "department": locked.department,
                "paymentAccount": payment_account,
            },
        )
        before = serialize_claim(
            locked,
            projected_status=locked.status,
            principal=principal,
            permission_service=permission_service,
        )
        locked.voucher_id = voucher.id
        locked.status = "paid"
        locked.paid_by = principal.user_id
        locked.paid_at = now
        locked.payment_account = payment_account
        locked.version += 1
        locked.updated_at = now
        locked.provenance_json = _build_provenance(
            principal,
            action="ExpenseClaim.pay",
            over_cap_reason=None,
            extra={"voucherId": str(voucher.id), "paymentAccount": payment_account},
        )
        session.flush()
        after = serialize_claim(
            locked,
            projected_status="paid",
            principal=principal,
            permission_service=permission_service,
        )
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="payment_entry:submit",
            risk_tier=RiskTier.CRITICAL,
            action="ExpenseClaim.pay",
            entity="ExpenseClaim",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def list_expense_policies(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询费用标准列表."""
    permission_service.require(principal, "expense_claim_type:read")
    stmt = select(ExpensePolicy)
    if q is not None and q.strip() != "":
        needle = q.strip()
        pattern = f"%{needle}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(ExpensePolicy.id, needle),
                ExpensePolicy.code.ilike(pattern),
                ExpensePolicy.name.ilike(pattern),
                ExpensePolicy.category.ilike(pattern),
                ExpensePolicy.currency.ilike(pattern),
            )
        )
    stmt = stmt.order_by(*_resolve_policy_ordering(sort))
    rows = list(session.scalars(stmt))
    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    items = [
        serialize_policy(row, principal=principal, permission_service=permission_service)
        for row in page_rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def _parse_policy_cap(cap_amount: Money, currency: str) -> Decimal:
    if cap_amount.currency.upper() != currency.upper():
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"费用标准上限币种 {cap_amount.currency} 与标准币种 {currency} 不一致",
            status_code=422,
        )
    if cap_amount.amount_minor < 0:
        raise APIError(ErrorCode.VALIDATION_FAILED, "费用标准上限金额不能为负数", status_code=422)
    return _minor_to_decimal(cap_amount.amount_minor)


def _validate_policy_cap(cap_amount: Money | None, currency: str) -> Decimal | None:
    return None if cap_amount is None else _parse_policy_cap(cap_amount, currency)


def create_expense_policy(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: ExpensePolicyCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建费用标准 (critical 风险, 仅真人)."""
    permission_service.require(principal, "expense_claim_type:write")
    if principal.is_agent:
        raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行高危动作")

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload,
            action="ExpensePolicy.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    existing = session.scalar(select(ExpensePolicy).where(ExpensePolicy.code == body.code))
    if existing is not None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"费用标准编码 {body.code} 已存在",
            details={"code": body.code},
            status_code=422,
        )
    cap_decimal = _validate_policy_cap(body.cap_amount, body.currency)
    policy_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = ExpensePolicy(
            id=policy_id,
            code=body.code,
            name=body.name,
            category=body.category,
            currency=body.currency,
            cap_amount=cap_decimal,
            rules_json=body.rules,
            active=body.active,
            version=1,
            created_by=principal.user_id,
            created_at=now,
            updated_at=now,
            provenance_json=_build_provenance(
                principal,
                action="ExpensePolicy.create",
                over_cap_reason=None,
                extra=None,
            ),
        )
        session.add(row)
        session.flush()
        detail = serialize_policy(row, principal=principal, permission_service=permission_service)
        return {**detail, **action_audit(before=None, after=detail)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="expense_claim_type:write",
            risk_tier=RiskTier.CRITICAL,
            action="ExpensePolicy.create",
            entity="ExpensePolicy",
            entity_id=policy_id,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def update_expense_policy(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    policy_id_raw: str,
    body: ExpensePolicyUpdateBody,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """修改费用标准 (critical 风险, 仅真人, http 幂等, 乐观锁)."""
    permission_service.require(principal, "expense_claim_type:write")
    if principal.is_agent:
        raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行高危动作")

    policy_id = _parse_uuid(policy_id_raw, message="费用标准不存在")
    row = session.get(ExpensePolicy, policy_id)
    if row is None:
        raise not_found(message="费用标准不存在")

    updatable_fields = body.model_fields_set - {"expected_version"}
    if not updatable_fields:
        raise APIError(ErrorCode.VALIDATION_FAILED, "至少需要提供一个更新字段", status_code=422)

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="ExpensePolicy",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    next_currency = body.currency if body.currency is not None else row.currency
    if "cap_amount" in body.model_fields_set:
        next_cap = _validate_policy_cap(body.cap_amount, next_currency)
    else:
        if row.cap_amount is not None and next_currency != row.currency:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "修改标准币种时必须同步更新上限金额",
                status_code=422,
            )
        next_cap = row.cap_amount

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)

    def business_action() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(ExpensePolicy).where(ExpensePolicy.id == row.id))
        )
        if locked is None:
            raise not_found(message="费用标准不存在")
        before = serialize_policy(
            locked, principal=principal, permission_service=permission_service
        )
        now = datetime.now(UTC)
        if body.name is not None:
            locked.name = body.name
        if body.category is not None:
            locked.category = body.category
        locked.currency = next_currency
        locked.cap_amount = next_cap
        if body.rules is not None:
            locked.rules_json = body.rules
        if body.active is not None:
            locked.active = body.active
        locked.version += 1
        locked.updated_at = now
        locked.provenance_json = _build_provenance(
            principal,
            action="ExpensePolicy.update",
            over_cap_reason=None,
            extra=None,
        )
        session.flush()
        after = serialize_policy(locked, principal=principal, permission_service=permission_service)
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="expense_claim_type:write",
            risk_tier=RiskTier.CRITICAL,
            action="ExpensePolicy.update",
            entity="ExpensePolicy",
            entity_id=row.id,
            payload=payload,
            expected_version=dispatcher_expected_version,
            idempotency_key=None,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


__all__ = [
    "ExpenseClaimActionBody",
    "ExpenseClaimAttachmentInput",
    "ExpenseClaimCreateBody",
    "ExpenseClaimLineInput",
    "ExpenseClaimUpdateBody",
    "ExpensePolicyCreateBody",
    "ExpensePolicyUpdateBody",
    "apply_expense_claim_submit",
    "create_expense_claim",
    "create_expense_policy",
    "expense_claim_version",
    "get_expense_claim",
    "list_expense_claims",
    "list_expense_policies",
    "pay_expense_claim",
    "serialize_claim",
    "serialize_policy",
    "submit_expense_claim",
    "update_expense_claim",
    "update_expense_policy",
]
