"""供应商对账单领域服务及请求模型."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import String, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    Approval,
    EntityVersion,
    PurchaseReceipt,
    PurchaseReturn,
    Supplier,
    SupplierStatement,
)
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.proc.suppliers import SUPPLIER_ACTIVE_STATUSES

_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")
_BEIJING_TZ = timezone(timedelta(hours=8))
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_BASE_CURRENCY = "CNY"

_STATEMENT_SORT_COLUMNS: dict[str, Any] = {
    "id": SupplierStatement.id,
    "supplierId": SupplierStatement.supplier_id,
    "period": SupplierStatement.period,
    "balance": SupplierStatement.balance_amount,
    "balanceAmount": SupplierStatement.balance_amount,
    "currency": SupplierStatement.currency,
    "status": SupplierStatement.status,
    "version": SupplierStatement.version,
    "createdAt": SupplierStatement.created_at,
    "updatedAt": SupplierStatement.updated_at,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


class SupplierStatementCreateInput(CamelModel):
    """生成供应商对账单请求模型 (对应 OpenAPI SupplierStatementCreateInput, 禁止传入余额)."""

    supplier_id: StrictStr = Field(alias="supplierId", min_length=1, max_length=64)
    period: StrictStr = Field(min_length=1, max_length=7)

    @field_validator("supplier_id")
    @classmethod
    def validate_supplier_id(cls, value: str) -> str:
        return _strip_non_empty(value, "supplierId")

    @field_validator("period")
    @classmethod
    def validate_period(cls, value: str) -> str:
        if _PERIOD_RE.fullmatch(value) is None:
            raise ValueError("period 必须是合法的北京时间自然月 YYYY-MM")
        return value


class SupplierStatementSubmitInput(CamelModel):
    """供应商对账单提交审批请求模型 (对应 OpenAPI ActionInput, 强制提供 expectedVersion)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)


class SupplierStatementDisputeInput(CamelModel):
    """供应商对账单提出异议请求模型 (对应 OpenAPI SupplierStatementDisputeInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    reason: StrictStr = Field(min_length=5, max_length=2000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < 5:
            raise ValueError("reason 至少需要 5 个有效字符")
        return stripped


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_proc_scopes(
    principal: Principal, permission_service: PermissionService, entity: str
) -> None:
    """触发店铺与仓库范围校验, 确保未实现维度立即拒绝 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    permission_service.store_scope(principal, entity)
    permission_service.warehouse_scope(principal, entity)


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _parse_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _beijing_month_utc_bounds(period: str) -> tuple[datetime, datetime]:
    """将 YYYY-MM 北京时间自然月转换为左闭右开 UTC 区间 [start_utc, end_utc)."""
    if _PERIOD_RE.fullmatch(period) is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "period 必须是合法的北京时间自然月 YYYY-MM",
            status_code=422,
        )
    year_str, month_str = period.split("-", 1)
    year = int(year_str)
    month = int(month_str)
    start_bj = datetime(year, month, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    if month == 12:
        end_bj = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    else:
        end_bj = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    return start_bj.astimezone(UTC), end_bj.astimezone(UTC)


def supplier_statement_detail_dict(row: SupplierStatement) -> dict[str, Any]:
    """序列化供应商对账单详情."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "version": int(row.version),
        "supplierId": str(row.supplier_id),
        "period": row.period,
        "balance": {
            "amountMinor": to_amount_minor(row.balance_amount),
            "currency": row.currency,
        },
        "status": row.status,
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.dispute_reason is not None and row.dispute_reason != "":
        record["disputeReason"] = row.dispute_reason
    return record


def _ensure_baseline_entity_version(
    session: Session,
    *,
    entity_id: UUID,
    version: int,
    changed_at: datetime,
    after_json: dict[str, Any],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "SupplierStatement",
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="SupplierStatement",
                entity_id=str(entity_id),
                version=int(version),
                changed_at=changed_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="SupplierStatement.create",
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _is_statement_high_risk_approval(row: Approval) -> bool:
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] in (
            "SupplierStatement.submit",
            "SupplierStatement.dispute",
        )
    return False


def has_pending_statement_approval(session: Session, statement_id: UUID) -> bool:
    """判断供应商对账单是否存在未决的 submit 或 dispute 高风险审批."""
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "SupplierStatement",
            Approval.target_id == str(statement_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    return any(_is_statement_high_risk_approval(item) for item in approvals)


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (SupplierStatement.updated_at.desc(), SupplierStatement.id.asc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _STATEMENT_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _STATEMENT_SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        SupplierStatement.id.desc() if descending else SupplierStatement.id.asc(),
    )


def _load_statement(session: Session, statement_id: UUID, *, lock: bool) -> SupplierStatement:
    stmt = select(SupplierStatement).where(SupplierStatement.id == statement_id)
    if lock and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="供应商对账单不存在")
    return row


def _calculate_statement_balance(
    session: Session,
    *,
    supplier: Supplier,
    start_utc: datetime,
    end_utc: datetime,
) -> tuple[int, str]:
    """按北京时间自然月 UTC 区间统计已确认收货减已确认退货净额."""
    receipt_rows = list(
        session.scalars(
            select(PurchaseReceipt).where(
                PurchaseReceipt.supplier_id == supplier.id,
                PurchaseReceipt.status == "confirmed",
            )
        )
    )
    matched_receipts = [
        row for row in receipt_rows if start_utc <= row.occurred_at.astimezone(UTC) < end_utc
    ]

    return_rows = list(
        session.scalars(
            select(PurchaseReturn).where(
                PurchaseReturn.supplier_id == supplier.id,
                PurchaseReturn.status == "confirmed",
                PurchaseReturn.confirmed_at.is_not(None),
            )
        )
    )
    matched_returns = [
        row
        for row in return_rows
        if row.confirmed_at is not None and start_utc <= row.confirmed_at.astimezone(UTC) < end_utc
    ]

    if not matched_receipts and not matched_returns:
        return 0, supplier.currency

    currencies = {row.currency for row in matched_receipts} | {
        row.currency for row in matched_returns
    }
    if currencies == {supplier.currency}:
        receipt_minor = sum(to_amount_minor(row.total_amount) for row in matched_receipts)
        return_minor = sum(to_amount_minor(row.total_amount) for row in matched_returns)
        return receipt_minor - return_minor, supplier.currency

    receipt_base_minor = sum(to_amount_minor(row.base_total_amount) for row in matched_receipts)
    return_base_minor = sum(to_amount_minor(row.base_total_amount) for row in matched_returns)
    return receipt_base_minor - return_base_minor, _BASE_CURRENCY


def list_supplier_statements(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询供应商对账单列表."""
    permission_service.require(principal, "supplier:read")
    _check_proc_scopes(principal, permission_service, "SupplierStatement")

    stmt = select(SupplierStatement)
    if q:
        needle = f"%{q.casefold()}%"
        hex_q = q.strip().replace("-", "").casefold()
        conditions: list[ColumnElement[bool]] = [
            func.lower(SupplierStatement.period).like(needle),
            func.lower(SupplierStatement.status).like(needle),
            func.lower(SupplierStatement.currency).like(needle),
            func.lower(func.coalesce(SupplierStatement.dispute_reason, "")).like(needle),
            func.lower(sa_cast(SupplierStatement.__table__.c.supplier_id, String(36))).like(needle),
            func.lower(sa_cast(SupplierStatement.__table__.c.id, String(36))).like(needle),
        ]
        if len(hex_q) == 32 and all(ch in "0123456789abcdef" for ch in hex_q):
            target_uuid = UUID(hex_q)
            conditions.append(SupplierStatement.id == target_uuid)
            conditions.append(SupplierStatement.supplier_id == target_uuid)
        stmt = stmt.where(or_(*conditions))

    ordering = _resolve_ordering(sort)
    total_scalar = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [supplier_statement_detail_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_supplier_statement(
    session: Session,
    principal: Principal,
    payload: SupplierStatementCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """生成供应商对账单草稿 (medium 风险, 24h 可撤销删除草稿)."""
    permission_service.require(principal, "supplier:create")
    _check_proc_scopes(principal, permission_service, "SupplierStatement")

    supplier_id = _parse_uuid(payload.supplier_id, message="供应商不存在")
    supplier_row = session.get(Supplier, supplier_id)
    if supplier_row is None or supplier_row.status not in SUPPLIER_ACTIVE_STATUSES:
        raise not_found(message="供应商不存在")
    start_utc, end_utc = _beijing_month_utc_bounds(payload.period)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SupplierStatement.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    existing_id = session.scalar(
        select(SupplierStatement.id).where(
            SupplierStatement.supplier_id == supplier_id,
            SupplierStatement.period == payload.period,
        )
    )
    if existing_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该供应商在该账期已存在对账单",
            status_code=409,
        )

    balance_minor, balance_currency = _calculate_statement_balance(
        session,
        supplier=supplier_row,
        start_utc=start_utc,
        end_utc=end_utc,
    )
    statement_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = SupplierStatement(
            id=statement_id,
            supplier_id=supplier_id,
            period=payload.period,
            balance_amount=Decimal(balance_minor).scaleb(-4),
            currency=balance_currency,
            status="draft",
            dispute_reason=None,
            provenance_json=_provenance(principal, "SupplierStatement.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        detail = supplier_statement_detail_dict(row)
        return {
            **detail,
            **action_audit(before={}, after=detail),
            "undo": {
                "action": "SupplierStatement.cancel_draft",
                "payload": {"permission": "supplier:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="supplier:create",
            risk_tier=RiskTier.MEDIUM,
            action="SupplierStatement.create",
            entity="SupplierStatement",
            entity_id=statement_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_supplier_statement_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    statement_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    permission_service.require(principal, "supplier:write")
    _check_proc_scopes(principal, permission_service, "SupplierStatement")

    row = _load_statement(session, statement_id, lock=True)
    if int(row.version) != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(row.version)},
        )
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的供应商对账单可提交确认",
            status_code=409,
        )

    before = supplier_statement_detail_dict(row)
    row.status = "confirmed"
    row.version = int(row.version) + 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    after = supplier_statement_detail_dict(row)
    return {**after, **action_audit(before=before, after=after)}


def submit_supplier_statement(
    session: Session,
    principal: Principal,
    statement_id_raw: str,
    payload: SupplierStatementSubmitInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交供应商对账单审批 (high 风险: 审批生效前保持 draft 与原版本不变, P2 不生成应付)."""
    permission_service.require(principal, "supplier:write")
    _check_proc_scopes(principal, permission_service, "SupplierStatement")

    statement_id = _parse_uuid(statement_id_raw, message="供应商对账单不存在")
    row = _load_statement(session, statement_id, lock=True)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SupplierStatement.submit",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "draft" or has_pending_statement_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前供应商对账单状态不可提交确认",
            status_code=409,
        )
    if int(row.version) != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={
                "expectedVersion": payload.expected_version,
                "actualVersion": int(row.version),
            },
        )
    _ensure_baseline_entity_version(
        session,
        entity_id=row.id,
        version=int(row.version),
        changed_at=row.created_at,
        after_json=supplier_statement_detail_dict(row),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="supplier:write",
            risk_tier=RiskTier.HIGH,
            action="SupplierStatement.submit",
            entity="SupplierStatement",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_supplier_statement_submit(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
            ),
        ),
    )


def _execute_supplier_statement_dispute(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    statement_id: UUID,
    *,
    expected_version: int,
    reason: str,
) -> dict[str, Any]:
    permission_service.require(principal, "supplier:write")
    _check_proc_scopes(principal, permission_service, "SupplierStatement")

    row = _load_statement(session, statement_id, lock=True)
    if int(row.version) != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(row.version)},
        )
    if row.status != "confirmed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 confirmed 状态的供应商对账单可提出异议",
            status_code=409,
        )

    before = supplier_statement_detail_dict(row)
    row.status = "disputed"
    row.dispute_reason = reason
    row.version = int(row.version) + 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    after = supplier_statement_detail_dict(row)
    return {**after, **action_audit(before=before, after=after)}


def dispute_supplier_statement(
    session: Session,
    principal: Principal,
    statement_id_raw: str,
    payload: SupplierStatementDisputeInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """对已确认的供应商对账单提出异议 (high 风险: 仅 confirmed -> disputed, P2 不生成应付)."""
    permission_service.require(principal, "supplier:write")
    _check_proc_scopes(principal, permission_service, "SupplierStatement")

    statement_id = _parse_uuid(statement_id_raw, message="供应商对账单不存在")
    row = _load_statement(session, statement_id, lock=True)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SupplierStatement.dispute",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "confirmed" or has_pending_statement_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 confirmed 且无未决审批的供应商对账单可提出异议",
            status_code=409,
        )
    if int(row.version) != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={
                "expectedVersion": payload.expected_version,
                "actualVersion": int(row.version),
            },
        )
    _ensure_baseline_entity_version(
        session,
        entity_id=row.id,
        version=int(row.version),
        changed_at=row.created_at,
        after_json=supplier_statement_detail_dict(row),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="supplier:write",
            risk_tier=RiskTier.HIGH,
            action="SupplierStatement.dispute",
            entity="SupplierStatement",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_supplier_statement_dispute(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
                reason=payload.reason,
            ),
        ),
    )


def supplier_statement_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定与执行时的供应商对账单版本号读取."""
    row = session.get(SupplierStatement, UUID(entity_id))
    if row is None:
        raise not_found(message="供应商对账单不存在")
    return int(row.version)


def apply_supplier_statement_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 SupplierStatement.submit."""
    return _execute_supplier_statement_submit(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
    )


def apply_supplier_statement_dispute(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 SupplierStatement.dispute."""
    validated = SupplierStatementDisputeInput.model_validate(effect["payload"])
    return _execute_supplier_statement_dispute(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
        reason=validated.reason,
    )


register_effect(
    "SupplierStatement.submit",
    apply_supplier_statement_submit,
    supplier_statement_version,
)
register_effect(
    "SupplierStatement.dispute",
    apply_supplier_statement_dispute,
    supplier_statement_version,
)

__all__ = [
    "SupplierStatementCreateInput",
    "SupplierStatementDisputeInput",
    "SupplierStatementSubmitInput",
    "apply_supplier_statement_dispute",
    "apply_supplier_statement_submit",
    "create_supplier_statement",
    "dispute_supplier_statement",
    "has_pending_statement_approval",
    "list_supplier_statements",
    "submit_supplier_statement",
    "supplier_statement_detail_dict",
    "supplier_statement_version",
]
