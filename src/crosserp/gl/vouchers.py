"""总账凭证生命周期、生单规则、导出与红字冲销业务服务."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID

from pydantic import Field, StrictBool, StrictInt
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, Money
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    Approval,
    AuditLog,
    EntityVersion,
    SalesOrder,
    SalesOrderLine,
    Settlement,
    SettlementLine,
    SkuCost,
    Store,
    Voucher,
    VoucherLine,
)
from crosserp.iam.scope import AllStores, StoreScope, apply_store_scope, store_contains
from crosserp.ledger.write_service import (
    ApprovalRequired,
    create_balanced_voucher_draft,
    create_reversal_voucher_draft,
    export_many,
    post_approved_voucher,
    resolve_posting_accounts,
    revise_voucher_draft,
)
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.accounts import AccountMapping, AccountsConfig, is_placeholder_code
from crosserp.vouchers.builder import build_month_voucher
from crosserp.vouchers.model import VoucherLineDraft
from crosserp.vouchers.service import voucher_payload

_MINOR_DIVISOR = Decimal(10000)
_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")
_POSTED_APPROVAL_STATES = ("approved", "auto_effective", "initiator_confirmed")

_VOUCHER_SORT_COLUMNS: dict[str, Any] = {
    "id": Voucher.id,
    "no": Voucher.voucher_no,
    "voucherNo": Voucher.voucher_no,
    "period": Voucher.period,
    "status": Voucher.state,
    "state": Voucher.state,
    "sourceType": Voucher.source_type,
    "totalDebit": Voucher.total_debit,
    "createdAt": Voucher.created_at,
    "updatedAt": Voucher.updated_at,
}

_RULE_SORT_FIELDS = frozenset({"code", "name", "sourceType"})

_VOUCHER_RULES_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "rule-per-order",
        "code": "per_order",
        "name": "逐单生成凭证",
        "description": "按单张销售订单金额与成本确定性生成借贷平衡凭证草稿。",
        "sourceType": "order",
        "debitAccounts": ["platform_receivable", "cogs"],
        "creditAccounts": ["sales_revenue", "inventory"],
        "enabled": True,
        "version": 1,
    },
    {
        "id": "rule-per-settlement",
        "code": "per_settlement",
        "name": "按结算单生成凭证",
        "description": "按平台结算单收入与费用汇总确定性生成凭证草稿。",
        "sourceType": "settlement",
        "debitAccounts": ["platform_receivable", "platform_fee"],
        "creditAccounts": ["sales_revenue", "platform_receivable"],
        "enabled": True,
        "version": 1,
    },
    {
        "id": "rule-period-summary",
        "code": "period_summary",
        "name": "按期汇总生成凭证",
        "description": "按店铺与自然月汇总销售订单与成本生成汇总凭证草稿。",
        "sourceType": "period_summary",
        "debitAccounts": ["platform_receivable", "cogs"],
        "creditAccounts": ["sales_revenue", "inventory"],
        "enabled": True,
        "version": 1,
    },
)


class VoucherLineInput(CamelModel):
    """凭证分录修改输入."""

    account_key: str = Field(alias="accountKey", min_length=1, max_length=64)
    account_code: str | None = Field(default=None, alias="accountCode", max_length=32)
    account_name: str | None = Field(default=None, alias="accountName", max_length=128)
    debit: Money
    credit: Money
    summary: str | None = Field(default=None, max_length=200)
    memo: str | None = Field(default=None, max_length=200)
    source_ref: str | None = Field(default=None, alias="sourceRef", max_length=128)


class VoucherUpdateBody(CamelModel):
    """修改凭证草稿/被驳回凭证请求体."""

    period: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    lines: list[VoucherLineInput] | None = Field(default=None, min_length=1)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    reason: str | None = Field(default=None, max_length=1000)


class VoucherSubmitBody(CamelModel):
    """提交凭证审批请求体 (兼容 ActionInput)."""

    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    payload_hash: str | None = Field(default=None, alias="payloadHash")


class VoucherFromProfitBody(CamelModel):
    """由利润快照生成凭证草稿请求体."""

    store_id: UUID = Field(alias="storeId")
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    allow_placeholder: StrictBool = Field(default=True, alias="allowPlaceholder")


class VoucherFromOrderBody(CamelModel):
    """按凭证规则由订单或结算单生成草稿请求体."""

    rule_code: Literal["per_order", "per_settlement", "period_summary"] = Field(
        default="per_order", alias="ruleCode"
    )
    order_id: UUID | None = Field(default=None, alias="orderId")
    settlement_id: UUID | None = Field(default=None, alias="settlementId")
    store_id: UUID | None = Field(default=None, alias="storeId")
    period: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    allow_placeholder: StrictBool = Field(default=True, alias="allowPlaceholder")


class VoucherExportBody(CamelModel):
    """凭证导出请求体."""

    target_id: str = Field(default="kingdee_xlsx", alias="targetId", min_length=1, max_length=64)
    approval_token: str | None = Field(default=None, alias="approvalToken")


class VoucherReverseBody(CamelModel):
    """红字冲销请求体."""

    target_period: str | None = Field(
        default=None, alias="targetPeriod", pattern=r"^\d{4}-(0[1-9]|1[0-2])$"
    )
    period: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    reason: str = Field(default="红字冲销", min_length=1, max_length=500)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _money_payload(amount: Decimal, currency: str) -> dict[str, Any]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _money_to_decimal(value: Money, expected_currency: str) -> Decimal:
    if value.currency.upper() != expected_currency.upper():
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"分录币种 {value.currency} 与凭证币种 {expected_currency} 不一致",
            status_code=422,
        )
    return Decimal(value.amount_minor) / _MINOR_DIVISOR


def _parse_uuid(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="凭证不存在") from exc


def _store_visible(scope: StoreScope, store_id: UUID | None) -> bool:
    if store_id is None:
        return isinstance(scope, AllStores)
    return store_contains(scope, store_id)


def _load_voucher_for_read(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    voucher_id_raw: str,
) -> Voucher:
    scope = permission_service.store_scope(principal, "Voucher")
    voucher_id = _parse_uuid(voucher_id_raw)
    row = session.get(Voucher, voucher_id)
    if row is None or not _store_visible(scope, row.store_id):
        raise not_found(message="凭证不存在")
    return row


def _load_voucher_for_write(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    voucher_id_raw: str,
) -> Voucher:
    scope = permission_service.store_scope(principal, "Voucher")
    voucher_id = _parse_uuid(voucher_id_raw)
    row = session.get(Voucher, voucher_id)
    if row is None:
        raise not_found(message="凭证不存在")
    if not _store_visible(scope, row.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    return row


def _voucher_lines(session: Session, voucher_id: UUID) -> list[VoucherLine]:
    return list(
        session.scalars(
            select(VoucherLine)
            .where(VoucherLine.voucher_id == voucher_id)
            .order_by(VoucherLine.line_no.asc())
        )
    )


def _lines_by_voucher(
    session: Session, voucher_ids: Sequence[UUID]
) -> dict[UUID, list[VoucherLine]]:
    grouped: dict[UUID, list[VoucherLine]] = {vid: [] for vid in voucher_ids}
    if not voucher_ids:
        return grouped
    rows = session.scalars(
        select(VoucherLine)
        .where(VoucherLine.voucher_id.in_(voucher_ids))
        .order_by(VoucherLine.voucher_id.asc(), VoucherLine.line_no.asc())
    )
    for line in rows:
        grouped[line.voucher_id].append(line)
    return grouped


def _voucher_versions(session: Session, voucher_ids: Sequence[UUID]) -> dict[str, int]:
    if not voucher_ids:
        return {}
    id_texts = [str(vid) for vid in voucher_ids]
    rows = session.execute(
        select(EntityVersion.entity_id, func.max(EntityVersion.version))
        .where(
            EntityVersion.entity_type == "Voucher",
            EntityVersion.entity_id.in_(id_texts),
        )
        .group_by(EntityVersion.entity_id)
    )
    versions: dict[str, int] = {id_text: 0 for id_text in id_texts}
    for entity_id, version in rows:
        if version is not None:
            versions[str(entity_id)] = int(version)
    return versions


def voucher_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与乐观锁校验的当前凭证版本号读取."""
    row = session.get(Voucher, UUID(entity_id))
    if row is None:
        raise not_found(message="凭证不存在")
    value = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == "Voucher",
            EntityVersion.entity_id == entity_id,
        )
    )
    if value is None:
        return 0
    return int(value)


def _is_voucher_submit_approval(row: Approval) -> bool:
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] == "Voucher.submit"
    return False


def _latest_update_after_reject(
    session: Session, voucher_id: UUID, rejected_approval: Approval
) -> bool:
    """判断凭证是否在审批驳回后经过 Voucher.update 修改重置为草稿."""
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
            EntityVersion.entity_type == "Voucher",
            EntityVersion.entity_id == str(voucher_id),
            EntityVersion.action_id == "Voucher.update",
        )
    )
    if update_seq is not None and reject_seq is not None:
        return int(update_seq) > int(reject_seq)
    return bool(update_seq is not None and reject_seq is None)


def _projected_status(session: Session, row: Voucher, submit_approvals: Sequence[Approval]) -> str:
    if row.state != "draft":
        return row.state
    if any(item.state in _PENDING_APPROVAL_STATES for item in submit_approvals):
        return "pending"
    if submit_approvals and submit_approvals[0].state == "rejected":
        if _latest_update_after_reject(session, row.id, submit_approvals[0]):
            return "draft"
        return "rejected"
    return row.state


def _projected_statuses_for_vouchers(session: Session, rows: Sequence[Voucher]) -> dict[UUID, str]:
    result: dict[UUID, str] = {row.id: row.state for row in rows}
    draft_ids = [row.id for row in rows if row.state == "draft"]
    if not draft_ids:
        return result
    grouped: dict[UUID, list[Approval]] = {vid: [] for vid in draft_ids}
    approvals = session.scalars(
        select(Approval)
        .where(
            Approval.target_type == "Voucher",
            Approval.target_id.in_([str(vid) for vid in draft_ids]),
        )
        .order_by(Approval.requested_at.desc(), Approval.id.desc())
    )
    for item in approvals:
        if _is_voucher_submit_approval(item):
            grouped[UUID(item.target_id)].append(item)
    for row in rows:
        if row.state == "draft":
            result[row.id] = _projected_status(session, row, grouped[row.id])
    return result


def _projected_status_for_voucher(session: Session, row: Voucher) -> str:
    return _projected_statuses_for_vouchers(session, [row])[row.id]


def _payload_hash_from_lines(row: Voucher, lines: Sequence[VoucherLine]) -> str:
    value = {
        "inputs_hash": row.inputs_hash,
        "accounts_hash": row.accounts_hash,
        "lines": [
            {
                "line_no": line.line_no,
                "account_key": line.account_key,
                "account_code": line.account_code,
                "debit": str(line.debit),
                "credit": str(line.credit),
                "source_ref": line.source_ref,
            }
            for line in lines
        ],
    }
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def serialize_voucher(
    row: Voucher,
    lines: Sequence[VoucherLine],
    *,
    projected_status: str,
    version: int,
) -> dict[str, Any]:
    """将 Voucher 及其分录序列化为 OpenAPI Voucher Schema."""
    return {
        "id": str(row.id),
        "no": row.voucher_no,
        "period": row.period,
        "status": projected_status,
        "docstatus": row.docstatus,
        "origin": row.origin,
        "sourceType": row.source_type,
        "sourceId": row.source_id,
        "payloadHash": _payload_hash_from_lines(row, lines),
        "storeId": None if row.store_id is None else str(row.store_id),
        "currency": row.currency,
        "totalDebit": _money_payload(row.total_debit, row.currency),
        "totalCredit": _money_payload(row.total_credit, row.currency),
        "lines": [
            {
                "lineNo": line.line_no,
                "accountKey": line.account_key,
                "accountCode": line.account_code,
                "accountName": line.account_name,
                "debit": _money_payload(line.debit, row.currency),
                "credit": _money_payload(line.credit, row.currency),
                "summary": line.summary,
                "memo": line.summary,
                "sourceRef": line.source_ref,
            }
            for line in lines
        ],
        "reversesVoucherId": (
            None if row.reverses_voucher_id is None else str(row.reverses_voucher_id)
        ),
        "reversedByVoucherId": (
            None if row.reversed_by_voucher_id is None else str(row.reversed_by_voucher_id)
        ),
        "createdBy": row.created_by,
        "onBehalfOf": None if row.on_behalf_of is None else str(row.on_behalf_of),
        "version": version,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
    }


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (Voucher.created_at.desc(), Voucher.id.desc())
    descending = sort.startswith("-")
    field = sort[1:] if descending else sort
    if field not in _VOUCHER_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_FAILED, "sort 字段不支持", status_code=422)
    col = _VOUCHER_SORT_COLUMNS[field]
    return (
        col.desc() if descending else col.asc(),
        Voucher.id.desc() if descending else Voucher.id.asc(),
    )


def _matches_voucher_query(row: Voucher, projected_status: str, q_raw: str) -> bool:
    needle = q_raw.strip().casefold()
    candidates = [
        str(row.id),
        row.id.hex,
        row.period,
        row.source_type,
        row.source_id,
        row.state,
        projected_status,
    ]
    if row.voucher_no is not None:
        candidates.append(row.voucher_no)
    if row.reverses_voucher_id is not None:
        candidates.append(str(row.reverses_voucher_id))
        candidates.append(row.reverses_voucher_id.hex)
    return any(needle in part.casefold() for part in candidates)


def _query_voucher_page(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    candidates_only: bool,
) -> dict[str, Any]:
    scope = permission_service.store_scope(principal, "Voucher")
    stmt = apply_store_scope(select(Voucher), Voucher.store_id, scope)
    if candidates_only:
        stmt = stmt.where(
            Voucher.state == "posted",
            Voucher.reversed_by_voucher_id.is_(None),
        )
    if q is not None and q.strip() != "":
        needle = q.strip()
        pattern = f"%{needle}%"
        q_lower = needle.casefold()
        text_cond = or_(
            uuid_text_match(Voucher.id, needle),
            uuid_text_match(Voucher.reverses_voucher_id, needle),
            Voucher.voucher_no.ilike(pattern),
            Voucher.period.ilike(pattern),
            Voucher.source_type.ilike(pattern),
            Voucher.source_id.ilike(pattern),
            Voucher.state.ilike(pattern),
        )
        if not candidates_only and (q_lower in "pending" or q_lower in "rejected"):
            stmt = stmt.where(or_(text_cond, Voucher.state == "draft"))
        else:
            stmt = stmt.where(text_cond)
    stmt = stmt.order_by(*_resolve_ordering(sort))
    rows = list(session.scalars(stmt))
    statuses = _projected_statuses_for_vouchers(session, rows)
    if q is not None and q.strip() != "":
        rows = [row for row in rows if _matches_voucher_query(row, statuses[row.id], q)]
    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    page_ids = [row.id for row in page_rows]
    lines_map = _lines_by_voucher(session, page_ids)
    versions_map = _voucher_versions(session, page_ids)
    items = [
        serialize_voucher(
            row,
            lines_map[row.id],
            projected_status=statuses[row.id],
            version=versions_map[str(row.id)],
        )
        for row in page_rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def list_vouchers(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询凭证列表 (应用店铺数据范围、投影审批状态及支持 uuid_text_match 搜索)."""
    permission_service.require(principal, "journal_entry:read")
    return _query_voucher_page(
        session,
        principal=principal,
        permission_service=permission_service,
        page=page,
        page_size=page_size,
        q=q,
        sort=sort,
        candidates_only=False,
    )


def get_voucher(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    voucher_id: str,
) -> dict[str, Any]:
    """查询单张凭证详情."""
    permission_service.require(principal, "journal_entry:read")
    row = _load_voucher_for_read(session, principal, permission_service, voucher_id)
    lines = _voucher_lines(session, row.id)
    status = _projected_status_for_voucher(session, row)
    version = voucher_version(session, str(row.id))
    return serialize_voucher(row, lines, projected_status=status, version=version)


def list_reversal_candidates(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询可红字冲销的已过账且未冲销凭证."""
    permission_service.require(principal, "journal_entry:write")
    return _query_voucher_page(
        session,
        principal=principal,
        permission_service=permission_service,
        page=page,
        page_size=page_size,
        q=q,
        sort=sort,
        candidates_only=True,
    )


def list_voucher_rules(
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询确定的凭证生单规则目录."""
    permission_service.require(principal, "journal_entry:read")
    permission_service.store_scope(principal, "Voucher")
    items = [dict(rule) for rule in _VOUCHER_RULES_CATALOG]
    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        items = [
            rule
            for rule in items
            if needle in str(rule["code"]).casefold()
            or needle in str(rule["name"]).casefold()
            or needle in str(rule["description"]).casefold()
            or needle in str(rule["sourceType"]).casefold()
        ]
    if sort is not None and sort != "":
        descending = sort.startswith("-")
        field = sort[1:] if descending else sort
        if field not in _RULE_SORT_FIELDS:
            raise APIError(ErrorCode.VALIDATION_FAILED, "sort 字段不支持", status_code=422)
        items.sort(key=lambda item: str(item[field]).casefold(), reverse=descending)
    total = len(items)
    start = (page - 1) * page_size
    return {
        "items": items[start : start + page_size],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _accounts_config(allow_placeholder: bool) -> AccountsConfig:
    accounts = resolve_posting_accounts(allow_placeholder=allow_placeholder)
    digest = hashlib.sha256(
        json.dumps(
            {
                key: {"code": val.code, "name": val.name, "direction": val.direction}
                for key, val in accounts.items()
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return AccountsConfig(accounts=accounts, content_hash=digest)


def _actor_label(principal: Principal) -> str:
    if principal.effective_user_id is not None:
        return str(principal.effective_user_id)
    if principal.user_id is not None:
        return str(principal.user_id)
    raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")


def _record_voucher_audit(
    session: Session,
    *,
    principal: Principal,
    action: str,
    entity_id: str,
    before: Any,
    after: Any,
    request_id: str | None,
) -> None:
    DefaultAuditRecorder(session).record(
        principal=principal,
        entity="Voucher",
        action=action,
        diff={"voucherId": entity_id, "before": before, "after": after},
        request_id=request_id,
    )


def create_voucher_from_profit(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: VoucherFromProfitBody,
    idempotency_key: str,
    request_id: str | None,
) -> dict[str, Any]:
    """由利润快照确定性生成平衡凭证草稿."""
    permission_service.require(principal, "journal_entry:create")
    scope = permission_service.store_scope(principal, "Voucher")
    if not store_contains(scope, body.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    payload = body.model_dump(by_alias=True, mode="json")
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )

    def business_action() -> dict[str, Any]:
        accounts_cfg = _accounts_config(body.allow_placeholder)
        try:
            draft = build_month_voucher(
                session,
                store_id=body.store_id,
                period=body.period,
                created_by=_actor_label(principal),
                accounts=accounts_cfg,
            )
        except LookupError as exc:
            raise not_found(message=str(exc)) from exc
        except ValueError as exc:
            raise APIError(ErrorCode.VALIDATION_FAILED, str(exc), status_code=422) from exc
        row = create_balanced_voucher_draft(
            session,
            store_id=draft.store_id,
            period=draft.period,
            source_type=draft.source_type,
            source_id=draft.source_id,
            currency=draft.currency,
            origin="agent" if principal.is_agent else "human",
            created_by=draft.created_by,
            on_behalf_of=principal.on_behalf_of,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=draft.lines,
            allow_closed_period=False,
            provenance_json={
                "action": "Voucher.from_profit",
                "storeId": str(body.store_id),
                "period": body.period,
            },
        )
        lines = _voucher_lines(session, row.id)
        detail = serialize_voucher(row, lines, projected_status=row.state, version=1)
        _record_voucher_audit(
            session,
            principal=principal,
            action="Voucher.from_profit",
            entity_id=str(row.id),
            before=None,
            after=detail,
            request_id=request_id,
        )
        return {**detail, "applied": True}

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="journal_entry:create",
            risk_tier=RiskTier.HIGH,
            action="Voucher.from_profit",
            entity="Voucher",
            entity_id=None,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=business_action,
        ),
    )


def _account_or_fail(accounts: dict[str, AccountMapping], key: str) -> AccountMapping:
    if key not in accounts:
        raise APIError(ErrorCode.VALIDATION_FAILED, f"缺少科目映射 {key}", status_code=422)
    return accounts[key]


def _order_lines_amount_and_cost(
    session: Session,
    order_id: UUID,
    period: str,
) -> tuple[Decimal, Decimal]:
    order_lines = list(
        session.scalars(
            select(SalesOrderLine)
            .where(SalesOrderLine.order_id == order_id)
            .order_by(SalesOrderLine.line_no.asc())
        )
    )
    revenue = Decimal("0")
    cost = Decimal("0")
    for line in order_lines:
        qty = Decimal(line.qty)
        if line.unit_price_amount is not None:
            revenue += line.unit_price_amount * qty
        sku_cost = session.scalar(
            select(SkuCost).where(
                SkuCost.internal_sku == line.internal_sku,
                SkuCost.period == period,
            )
        )
        if sku_cost is not None:
            cost += sku_cost.unit_cost * qty
    return revenue, cost


def _build_order_lines_draft(
    accounts: dict[str, AccountMapping],
    *,
    revenue: Decimal,
    cost: Decimal,
    summary_prefix: str,
    source_ref: str,
) -> tuple[VoucherLineDraft, ...]:
    lines: list[VoucherLineDraft] = []
    line_no = 1
    if revenue > Decimal("0"):
        receivable = _account_or_fail(accounts, "platform_receivable")
        sales_rev = _account_or_fail(accounts, "sales_revenue")
        lines.append(
            VoucherLineDraft(
                line_no,
                receivable.key,
                receivable.code,
                receivable.name,
                revenue,
                Decimal("0"),
                f"{summary_prefix}应收",
                source_ref,
            )
        )
        lines.append(
            VoucherLineDraft(
                line_no + 1,
                sales_rev.key,
                sales_rev.code,
                sales_rev.name,
                Decimal("0"),
                revenue,
                f"{summary_prefix}收入",
                source_ref,
            )
        )
        line_no += 2
    if cost > Decimal("0"):
        cogs_acc = _account_or_fail(accounts, "cogs")
        inv_acc = _account_or_fail(accounts, "inventory")
        lines.append(
            VoucherLineDraft(
                line_no,
                cogs_acc.key,
                cogs_acc.code,
                cogs_acc.name,
                cost,
                Decimal("0"),
                f"{summary_prefix}结转成本",
                source_ref,
            )
        )
        lines.append(
            VoucherLineDraft(
                line_no + 1,
                inv_acc.key,
                inv_acc.code,
                inv_acc.name,
                Decimal("0"),
                cost,
                f"{summary_prefix}出库",
                source_ref,
            )
        )
    return tuple(lines)


def _draft_from_order_rule(
    session: Session,
    *,
    scope: StoreScope,
    body: VoucherFromOrderBody,
    principal: Principal,
) -> Voucher:
    accounts = resolve_posting_accounts(allow_placeholder=body.allow_placeholder)
    created_by = _actor_label(principal)
    origin = "agent" if principal.is_agent else "human"

    if body.rule_code == "per_order":
        if body.order_id is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED, "per_order 规则必须提供 orderId", status_code=422
            )
        order = session.get(SalesOrder, body.order_id)
        if order is None:
            raise not_found(message="销售订单不存在")
        if not store_contains(scope, order.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        period = (
            body.period
            if body.period is not None
            else order.ordered_at.astimezone(UTC).strftime("%Y-%m")
        )
        revenue, cost = _order_lines_amount_and_cost(session, order.id, period)
        if revenue <= Decimal("0") and cost <= Decimal("0"):
            raise APIError(
                ErrorCode.VALIDATION_FAILED, "订单金额为零, 不能生成凭证", status_code=422
            )
        lines = _build_order_lines_draft(
            accounts,
            revenue=revenue,
            cost=cost,
            summary_prefix=f"订单 {order.order_no} ",
            source_ref=str(order.id),
        )
        return create_balanced_voucher_draft(
            session,
            store_id=order.store_id,
            period=period,
            source_type="order",
            source_id=str(order.id),
            currency=order.currency,
            origin=origin,
            created_by=created_by,
            on_behalf_of=principal.on_behalf_of,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json={
                "action": "Voucher.from_order",
                "ruleCode": "per_order",
                "orderId": str(order.id),
            },
        )

    if body.rule_code == "per_settlement":
        if body.settlement_id is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "per_settlement 规则必须提供 settlementId",
                status_code=422,
            )
        settlement = session.get(Settlement, body.settlement_id)
        if settlement is None:
            raise not_found(message="结算单不存在")
        if not store_contains(scope, settlement.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        period = (
            body.period
            if body.period is not None
            else settlement.period_end.astimezone(UTC).strftime("%Y-%m")
        )
        settle_lines = list(
            session.scalars(
                select(SettlementLine).where(SettlementLine.settlement_id == settlement.id)
            )
        )
        pos_amount = sum(
            (line.amount for line in settle_lines if line.amount > Decimal("0")),
            Decimal("0"),
        )
        fee_amount = sum(
            (abs(line.amount) for line in settle_lines if line.amount < Decimal("0")),
            Decimal("0"),
        )
        if (
            pos_amount == Decimal("0")
            and fee_amount == Decimal("0")
            and settlement.total > Decimal("0")
        ):
            pos_amount = settlement.total
        if pos_amount <= Decimal("0") and fee_amount <= Decimal("0"):
            raise APIError(
                ErrorCode.VALIDATION_FAILED, "结算金额为零, 不能生成凭证", status_code=422
            )
        receivable = _account_or_fail(accounts, "platform_receivable")
        sales_rev = _account_or_fail(accounts, "sales_revenue")
        fee_acc = _account_or_fail(accounts, "platform_fee")
        draft_lines: list[VoucherLineDraft] = []
        line_no = 1
        ref = str(settlement.id)
        if pos_amount > Decimal("0"):
            draft_lines.extend(
                [
                    VoucherLineDraft(
                        line_no,
                        receivable.key,
                        receivable.code,
                        receivable.name,
                        pos_amount,
                        Decimal("0"),
                        f"结算 {settlement.external_id} 应收",
                        ref,
                    ),
                    VoucherLineDraft(
                        line_no + 1,
                        sales_rev.key,
                        sales_rev.code,
                        sales_rev.name,
                        Decimal("0"),
                        pos_amount,
                        f"结算 {settlement.external_id} 收入",
                        ref,
                    ),
                ]
            )
            line_no += 2
        if fee_amount > Decimal("0"):
            draft_lines.extend(
                [
                    VoucherLineDraft(
                        line_no,
                        fee_acc.key,
                        fee_acc.code,
                        fee_acc.name,
                        fee_amount,
                        Decimal("0"),
                        f"结算 {settlement.external_id} 平台费用",
                        ref,
                    ),
                    VoucherLineDraft(
                        line_no + 1,
                        receivable.key,
                        receivable.code,
                        receivable.name,
                        Decimal("0"),
                        fee_amount,
                        f"结算 {settlement.external_id} 扣减应收",
                        ref,
                    ),
                ]
            )
        return create_balanced_voucher_draft(
            session,
            store_id=settlement.store_id,
            period=period,
            source_type="settlement",
            source_id=str(settlement.id),
            currency=settlement.currency,
            origin=origin,
            created_by=created_by,
            on_behalf_of=principal.on_behalf_of,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=tuple(draft_lines),
            allow_closed_period=False,
            provenance_json={
                "action": "Voucher.from_order",
                "ruleCode": "per_settlement",
                "settlementId": str(settlement.id),
            },
        )

    if body.store_id is None or body.period is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "period_summary 规则必须提供 storeId 与 period",
            status_code=422,
        )
    if not store_contains(scope, body.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    store = session.get(Store, body.store_id)
    if store is None:
        raise not_found(message="店铺不存在")
    orders = [
        order
        for order in session.scalars(select(SalesOrder).where(SalesOrder.store_id == body.store_id))
        if order.ordered_at.astimezone(UTC).strftime("%Y-%m") == body.period
    ]
    if not orders:
        raise not_found(message=f"店铺 {store.name} 在期间 {body.period} 没有销售订单")
    total_revenue = Decimal("0")
    total_cost = Decimal("0")
    for order in orders:
        rev, cst = _order_lines_amount_and_cost(session, order.id, body.period)
        total_revenue += rev
        total_cost += cst
    if total_revenue <= Decimal("0") and total_cost <= Decimal("0"):
        raise APIError(
            ErrorCode.VALIDATION_FAILED, "期间订单汇总金额为零, 不能生成凭证", status_code=422
        )
    summary_lines = _build_order_lines_draft(
        accounts,
        revenue=total_revenue,
        cost=total_cost,
        summary_prefix=f"期间汇总 {store.name}:{body.period} ",
        source_ref=f"{store.id}:{body.period}",
    )
    return create_balanced_voucher_draft(
        session,
        store_id=store.id,
        period=body.period,
        source_type="period_summary",
        source_id=f"{store.id}:{body.period}",
        currency=store.currency,
        origin=origin,
        created_by=created_by,
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=summary_lines,
        allow_closed_period=False,
        provenance_json={
            "action": "Voucher.from_order",
            "ruleCode": "period_summary",
            "storeId": str(store.id),
            "period": body.period,
        },
    )


def create_voucher_from_order(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: VoucherFromOrderBody,
    idempotency_key: str,
    request_id: str | None,
) -> dict[str, Any]:
    """按凭证规则由订单或结算单确定性生成平衡凭证草稿."""
    permission_service.require(principal, "journal_entry:create")
    scope = permission_service.store_scope(principal, "Voucher")
    if body.rule_code == "per_order" and body.order_id is not None:
        order = session.get(SalesOrder, body.order_id)
        if order is None:
            raise not_found(message="销售订单不存在")
        if not store_contains(scope, order.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    elif body.rule_code == "per_settlement" and body.settlement_id is not None:
        settlement = session.get(Settlement, body.settlement_id)
        if settlement is None:
            raise not_found(message="结算单不存在")
        if not store_contains(scope, settlement.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    elif body.rule_code == "period_summary" and body.store_id is not None:
        if not store_contains(scope, body.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    payload = body.model_dump(by_alias=True, mode="json")
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )

    def business_action() -> dict[str, Any]:
        row = _draft_from_order_rule(session, scope=scope, body=body, principal=principal)
        lines = _voucher_lines(session, row.id)
        detail = serialize_voucher(row, lines, projected_status=row.state, version=1)
        _record_voucher_audit(
            session,
            principal=principal,
            action="Voucher.from_order",
            entity_id=str(row.id),
            before=None,
            after=detail,
            request_id=request_id,
        )
        return {**detail, "applied": True}

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="journal_entry:create",
            risk_tier=RiskTier.HIGH,
            action="Voucher.from_order",
            entity="Voucher",
            entity_id=None,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=business_action,
        ),
    )


def _build_line_drafts_for_update(
    row: Voucher,
    body: VoucherUpdateBody,
    existing_lines: Sequence[VoucherLine],
) -> tuple[VoucherLineDraft, ...]:
    if body.lines is None:
        return tuple(
            VoucherLineDraft(
                line_no=line.line_no,
                account_key=line.account_key,
                account_code=line.account_code,
                account_name=line.account_name,
                debit=line.debit,
                credit=line.credit,
                summary=line.summary,
                source_ref=line.source_ref,
            )
            for line in existing_lines
        )
    accounts = resolve_posting_accounts(allow_placeholder=True)
    drafts: list[VoucherLineDraft] = []
    for index, item in enumerate(body.lines, start=1):
        account = accounts.get(item.account_key)
        if item.account_code is not None and item.account_code.strip() != "":
            code = item.account_code.strip()
        elif account is not None:
            code = account.code
        else:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"未知科目 {item.account_key} 且未提供 accountCode",
                status_code=422,
            )
        if item.account_name is not None and item.account_name.strip() != "":
            name = item.account_name.strip()
        elif account is not None:
            name = account.name
        else:
            name = item.account_key
        summary = (
            item.summary
            if item.summary is not None and item.summary.strip() != ""
            else (
                item.memo if item.memo is not None and item.memo.strip() != "" else "手工调整分录"
            )
        )
        source_ref = (
            item.source_ref
            if item.source_ref is not None and item.source_ref.strip() != ""
            else row.source_id
        )
        debit_val = _money_to_decimal(item.debit, row.currency)
        credit_val = _money_to_decimal(item.credit, row.currency)
        try:
            drafts.append(
                VoucherLineDraft(
                    line_no=index,
                    account_key=item.account_key,
                    account_code=code,
                    account_name=name,
                    debit=debit_val,
                    credit=credit_val,
                    summary=summary,
                    source_ref=source_ref,
                )
            )
        except ValueError as exc:
            raise APIError(ErrorCode.LEDGER_UNBALANCED, str(exc), status_code=422) from exc
    return tuple(drafts)


def update_voucher_draft(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    voucher_id: str,
    body: VoucherUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """修改 draft 或被驳回的凭证草稿并验证借贷平衡."""
    permission_service.require(principal, "journal_entry:write")
    row = _load_voucher_for_write(session, principal, permission_service, voucher_id)
    if body.period is None and body.lines is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "至少需要提供 period 或 lines", status_code=422)

    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload,
            action="Voucher.update",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    projected = _projected_status_for_voucher(session, row)
    if projected == "pending":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "凭证正在审批中, 不允许修改", status_code=409)
    if row.state not in {"draft", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"凭证当前状态 {row.state} 不允许修改",
            status_code=409,
        )

    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )

    def business_action() -> dict[str, Any]:
        existing_lines = _voucher_lines(session, row.id)
        target_period = body.period if body.period is not None else row.period
        line_drafts = _build_line_drafts_for_update(row, body, existing_lines)
        before_dict, updated = revise_voucher_draft(
            session,
            voucher_id=row.id,
            period=target_period,
            lines=line_drafts,
            updated_by=_actor_label(principal),
        )
        new_lines = _voucher_lines(session, updated.id)
        new_version = voucher_version(session, str(updated.id)) + 1
        detail = serialize_voucher(
            updated, new_lines, projected_status=updated.state, version=new_version
        )
        return {**detail, **action_audit(before=before_dict, after=detail)}

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="journal_entry:write",
            risk_tier=RiskTier.HIGH,
            action="Voucher.update",
            entity="Voucher",
            entity_id=row.id,
            payload=payload,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=business_action,
        ),
    )


def _execute_voucher_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    voucher_id: UUID,
    *,
    expected_version: int | None,
) -> dict[str, Any]:
    permission_service.require(principal, "journal_entry:submit")
    row = _load_voucher_for_write(session, principal, permission_service, str(voucher_id))
    actual_version = voucher_version(session, str(row.id))
    if expected_version is not None and actual_version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": actual_version},
        )
    approval = session.scalar(
        select(Approval)
        .where(
            Approval.target_type == "Voucher",
            Approval.target_id == str(row.id),
            Approval.state.in_(_POSTED_APPROVAL_STATES),
        )
        .order_by(Approval.decided_at.desc(), Approval.requested_at.desc(), Approval.id.desc())
    )
    before_lines = _voucher_lines(session, row.id)
    before = serialize_voucher(
        row,
        before_lines,
        projected_status=_projected_status_for_voucher(session, row),
        version=actual_version,
    )
    posted = post_approved_voucher(
        session,
        voucher_id=row.id,
        approval=approval,
        allow_closed_period=False,
    )
    after_lines = _voucher_lines(session, posted.id)
    after = serialize_voucher(
        posted,
        after_lines,
        projected_status=posted.state,
        version=actual_version + 1,
    )
    return {**after, **action_audit(before=before, after=after)}


def submit_voucher(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    voucher_id: str,
    body: VoucherSubmitBody,
    idempotency_key: str,
    request_id: str | None,
) -> dict[str, Any]:
    """提交凭证审批; 审批通过后经 post_approved_voucher 过账."""
    permission_service.require(principal, "journal_entry:submit")
    row = _load_voucher_for_write(session, principal, permission_service, voucher_id)
    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    payload["voucherPayloadHash"] = voucher_payload(row, session)

    replay = find_action_replay(
        session,
        principal,
        key=idempotency_key,
        payload=payload,
        action="Voucher.submit",
    )
    if replay is not None:
        return cast(dict[str, Any], replay)

    projected = _projected_status_for_voucher(session, row)
    if projected not in {"draft", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"凭证当前状态 {projected} 不允许提交审批",
            status_code=409,
        )
    if body.payload_hash is not None and body.payload_hash != payload["voucherPayloadHash"]:
        raise APIError(
            ErrorCode.PAYLOAD_HASH_MISMATCH,
            "凭证内容哈希不一致",
            status_code=409,
        )

    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="journal_entry:submit",
            risk_tier=RiskTier.HIGH,
            action="Voucher.submit",
            entity="Voucher",
            entity_id=row.id,
            payload=payload,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=lambda: _execute_voucher_submit(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=body.expected_version,
            ),
        ),
    )


def apply_voucher_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Voucher.submit 过账."""
    return _execute_voucher_submit(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
    )


register_effect("Voucher.submit", apply_voucher_submit, voucher_version)


def export_voucher(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    voucher_id: str,
    body: VoucherExportBody,
    idempotency_key: str,
    request_id: str | None,
) -> dict[str, Any]:
    """经 ledger 唯一出口导出已批准凭证 (critical 风险, 仅真人)."""
    permission_service.require(principal, "journal_entry:export")
    row = _load_voucher_for_write(session, principal, permission_service, voucher_id)
    payload = body.model_dump(by_alias=True, mode="json")
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )

    def business_action() -> dict[str, Any]:
        lines = _voucher_lines(session, row.id)
        for line in lines:
            if is_placeholder_code(line.account_code):
                raise APIError(
                    ErrorCode.PLACEHOLDER_ACCOUNT_CODE,
                    f"分录 {line.line_no} 使用占位编码 {line.account_code}, 不能导出",
                    details={"lineNo": line.line_no, "accountCode": line.account_code},
                    status_code=422,
                )
        batch_id = f"voucher:{row.id}"
        token_to_use: str | None = body.approval_token
        if row.state not in {"approved", "posted"}:
            token_to_use = None
        try:
            artifacts = export_many(
                session,
                batch_id,
                token_to_use,
                target_ids=[body.target_id],
            )
        except ApprovalRequired as exc:
            raise APIError(
                ErrorCode.FORBIDDEN,
                str(exc),
                details={"reasonCode": exc.reason_code},
                status_code=403,
            ) from exc
        except LookupError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                str(exc),
                status_code=422,
            ) from exc
        artifact = artifacts[0]
        export_pkg = {
            "exportId": str(artifact.id),
            "target": artifact.target_id,
            "targetId": artifact.target_id,
            "fileName": Path(artifact.file_path).name if artifact.file_path is not None else None,
            "filePath": artifact.file_path,
            "sha256": artifact.sha256,
            "approvalId": str(artifact.approval_id),
            "createdAt": artifact.created_at.astimezone(UTC).isoformat(),
        }
        before = serialize_voucher(
            row,
            lines,
            projected_status=row.state,
            version=voucher_version(session, str(row.id)),
        )
        after = {**before, "exportPackage": export_pkg}
        return {
            "id": str(row.id),
            "status": row.state,
            "applied": True,
            "exportPackage": export_pkg,
            **export_pkg,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="journal_entry:export",
            risk_tier=RiskTier.CRITICAL,
            action="Voucher.exports",
            entity="Voucher",
            entity_id=row.id,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=business_action,
        ),
    )


def reverse_voucher(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    voucher_id: str,
    body: VoucherReverseBody,
    idempotency_key: str,
    request_id: str | None,
) -> dict[str, Any]:
    """为已过账且未冲销凭证生成全额红字冲销草稿."""
    permission_service.require(principal, "journal_entry:write")
    orig = _load_voucher_for_write(session, principal, permission_service, voucher_id)
    target_period = (
        body.target_period
        if body.target_period is not None
        else (body.period if body.period is not None else orig.period)
    )
    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    payload["voucherId"] = str(orig.id)
    payload["resolvedPeriod"] = target_period
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )

    def check_orig_version(**_context: Any) -> None:
        if body.expected_version is not None:
            actual = voucher_version(session, str(orig.id))
            if actual != body.expected_version:
                raise APIError(
                    ErrorCode.CONFLICT_VERSION,
                    "实体版本已变化",
                    details={"expectedVersion": body.expected_version, "actualVersion": actual},
                )

    def business_action() -> dict[str, Any]:
        rev_draft = create_reversal_voucher_draft(
            session,
            voucher_id=orig.id,
            target_period=target_period,
            origin="agent" if principal.is_agent else "human",
            created_by=_actor_label(principal),
            on_behalf_of=principal.on_behalf_of,
            reason=body.reason,
            allow_closed_period=False,
        )
        rev_lines = _voucher_lines(session, rev_draft.id)
        detail = serialize_voucher(
            rev_draft,
            rev_lines,
            projected_status=rev_draft.state,
            version=1,
        )
        _record_voucher_audit(
            session,
            principal=principal,
            action="Voucher.reverse",
            entity_id=str(rev_draft.id),
            before={"origVoucherId": str(orig.id), "origState": orig.state},
            after=detail,
            request_id=request_id,
        )
        return detail

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="journal_entry:write",
            risk_tier=RiskTier.HIGH,
            action="Voucher.reverse",
            entity="Voucher",
            entity_id=None,
            payload=payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            hooks={"idempotency_and_version": check_orig_version},
            business_action=business_action,
        ),
    )


__all__ = [
    "VoucherExportBody",
    "VoucherFromOrderBody",
    "VoucherFromProfitBody",
    "VoucherLineInput",
    "VoucherReverseBody",
    "VoucherSubmitBody",
    "VoucherUpdateBody",
    "apply_voucher_submit",
    "create_voucher_from_order",
    "create_voucher_from_profit",
    "export_voucher",
    "get_voucher",
    "list_reversal_candidates",
    "list_voucher_rules",
    "list_vouchers",
    "reverse_voucher",
    "serialize_voucher",
    "submit_voucher",
    "update_voucher_draft",
    "voucher_version",
]
