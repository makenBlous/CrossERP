"""税务跟踪与出口退税单证业务服务。"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt
from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    Approval,
    EntityVersion,
    ExportRebateCase,
    FileObject,
    FxRate,
    TaxSiteConfig,
    VatMemoLine,
    VatReturn,
)
from crosserp.iam.scope import AllStores, StoreScope, apply_store_scope, store_contains
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    resolve_posting_accounts,
)
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

_CN_TZ = timezone(timedelta(hours=8))
_MONEY_QUANTUM = Decimal("0.0001")
_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")
_REQUIRED_REBATE_DOC_TYPES = ("customs_declaration", "invoice")
_DOC_TYPE_ALIASES: dict[str, str] = {
    "customs_declaration": "customs_declaration",
    "customs": "customs_declaration",
    "报关单": "customs_declaration",
    "invoice": "invoice",
    "vat_invoice": "invoice",
    "commercial_invoice": "invoice",
    "发票": "invoice",
}

_VAT_SORT_COLUMNS: dict[str, Any] = {
    "id": VatReturn.id,
    "country": VatReturn.country,
    "period": VatReturn.period,
    "amount": VatReturn.amount,
    "status": VatReturn.status,
    "createdAt": VatReturn.created_at,
    "updatedAt": VatReturn.updated_at,
}

_REBATE_SORT_COLUMNS: dict[str, Any] = {
    "id": ExportRebateCase.id,
    "caseNo": ExportRebateCase.case_no,
    "period": ExportRebateCase.period,
    "status": ExportRebateCase.status,
    "completeness": ExportRebateCase.completeness,
    "rebateAmount": ExportRebateCase.rebate_amount,
    "createdAt": ExportRebateCase.created_at,
    "updatedAt": ExportRebateCase.updated_at,
}


class VatReturnSubmitBody(CamelModel):
    """VAT 申报记录提交审核请求体 (兼容 ActionInput)。"""

    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class ExportRebateValidateBody(CamelModel):
    """出口退税单证齐套校验请求体。"""

    note: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class ExportRebateFileBody(CamelModel):
    """出口退税申报登记请求体。"""

    filing_ref: str | None = Field(default=None, alias="filingRef", min_length=1, max_length=128)
    comment: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _money_payload(amount: Decimal, currency: str) -> dict[str, Any]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _parse_uuid(raw_id: str, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _store_visible(scope: StoreScope, store_id: UUID | None) -> bool:
    if store_id is None:
        return isinstance(scope, AllStores)
    return store_contains(scope, store_id)


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    default_order: list[Any],
) -> list[Any]:
    if sort is None or sort.strip() == "":
        return default_order
    clauses: list[Any] = []
    for raw_part in sort.split(","):
        part = raw_part.strip()
        if not part:
            continue
        desc = part.startswith("-")
        field = part[1:] if desc else part
        if field not in columns:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        col = columns[field]
        clauses.append(col.desc() if desc else col.asc())
    if not clauses:
        return default_order
    return clauses


def _load_vat_return_for_write(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    vat_return_id_raw: str,
) -> VatReturn:
    scope = permission_service.store_scope(principal, "VatReturn")
    vat_id = _parse_uuid(vat_return_id_raw, "VAT 申报记录不存在")
    row = session.get(VatReturn, vat_id)
    if row is None:
        raise not_found(message="VAT 申报记录不存在")
    if not _store_visible(scope, row.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    return row


def _load_rebate_for_write(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    case_id_raw: str,
) -> ExportRebateCase:
    scope = permission_service.store_scope(principal, "ExportRebateCase")
    case_id = _parse_uuid(case_id_raw, "出口退税案卷不存在")
    row = session.get(ExportRebateCase, case_id)
    if row is None:
        raise not_found(message="出口退税案卷不存在")
    if not _store_visible(scope, row.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    return row


def _ensure_baseline_entity_version(
    session: Session,
    *,
    entity: str,
    entity_id: str,
    version: int,
    changed_at: datetime,
    action_id: str,
    snapshot: dict[str, Any],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == entity,
            EntityVersion.entity_id == entity_id,
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type=entity,
                entity_id=entity_id,
                version=version,
                changed_at=changed_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id=action_id,
                before_json=None,
                after_json=snapshot,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _is_vat_submit_approval(row: Approval) -> bool:
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] == "VatReturn.submit"
    return False


def _projected_vat_statuses(session: Session, rows: Sequence[VatReturn]) -> dict[UUID, str]:
    result: dict[UUID, str] = {row.id: row.status for row in rows}
    draft_ids = [row.id for row in rows if row.status == "draft"]
    if not draft_ids:
        return result
    grouped: dict[UUID, list[Approval]] = {vid: [] for vid in draft_ids}
    approvals = session.scalars(
        select(Approval)
        .where(
            Approval.target_type == "VatReturn",
            Approval.target_id.in_([str(vid) for vid in draft_ids]),
        )
        .order_by(Approval.requested_at.desc(), Approval.id.desc())
    )
    for item in approvals:
        if _is_vat_submit_approval(item):
            grouped[UUID(item.target_id)].append(item)
    for row in rows:
        if row.status == "draft":
            submits = grouped[row.id]
            if any(item.state in _PENDING_APPROVAL_STATES for item in submits):
                result[row.id] = "pending"
            elif submits and submits[0].state == "rejected":
                result[row.id] = "rejected"
    return result


def _vat_snapshot(row: VatReturn, *, projected_status: str) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "storeId": None if row.store_id is None else str(row.store_id),
        "country": row.country,
        "period": row.period,
        "amount": _money_payload(row.amount, row.currency),
        "platformCollected": bool(row.platform_collected),
        "accrualOnly": bool(row.accrual_only),
        "status": projected_status,
        "voucherId": None if row.voucher_id is None else str(row.voucher_id),
        "submittedBy": None if row.submitted_by is None else str(row.submitted_by),
        "submittedAt": None if row.submitted_at is None else row.submitted_at.isoformat(),
        "details": copy.deepcopy(dict(row.details_json)),
        "version": int(row.version),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _rebate_snapshot(row: ExportRebateCase) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "caseNo": row.case_no,
        "storeId": None if row.store_id is None else str(row.store_id),
        "purchaseOrderId": None if row.purchase_order_id is None else str(row.purchase_order_id),
        "salesOrderId": None if row.sales_order_id is None else str(row.sales_order_id),
        "period": row.period,
        "rebateAmount": _money_payload(row.rebate_amount, row.currency),
        "docs": copy.deepcopy(list(row.docs_json)),
        "completeness": row.completeness,
        "status": row.status,
        "validationSummary": copy.deepcopy(dict(row.validation_summary_json)),
        "filedBy": None if row.filed_by is None else str(row.filed_by),
        "filedAt": None if row.filed_at is None else row.filed_at.isoformat(),
        "filingRef": row.filing_ref,
        "version": int(row.version),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _rebate_audit_state(row: ExportRebateCase) -> dict[str, Any]:
    """生成与 undo_restore._export_rebate_case_restore 完全对齐的前/后像快照."""
    return {
        "id": str(row.id),
        "storeId": None if row.store_id is None else str(row.store_id),
        "docs_json": copy.deepcopy(list(row.docs_json)),
        "completeness": str(row.completeness),
        "status": str(row.status),
        "validation_summary_json": copy.deepcopy(dict(row.validation_summary_json)),
        "filedBy": None if row.filed_by is None else str(row.filed_by),
        "filedAt": None if row.filed_at is None else row.filed_at.isoformat(),
        "filingRef": row.filing_ref,
        "version": int(row.version),
    }


def list_vat_returns(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询 VAT 申报跟踪单列表."""
    permission_service.require(principal, "vat_return:read")
    scope = permission_service.store_scope(principal, "VatReturn")
    stmt = apply_store_scope(select(VatReturn), VatReturn.store_id, scope)
    if q is not None and q.strip() != "":
        needle = q.strip()
        pattern = f"%{needle}%"
        q_lower = needle.casefold()
        text_cond = or_(
            uuid_text_match(VatReturn.id, needle),
            VatReturn.country.ilike(pattern),
            VatReturn.period.ilike(pattern),
            VatReturn.currency.ilike(pattern),
            VatReturn.status.ilike(pattern),
        )
        if q_lower in "pending" or q_lower in "rejected":
            stmt = stmt.where(or_(text_cond, VatReturn.status == "draft"))
        else:
            stmt = stmt.where(text_cond)
    stmt = stmt.order_by(
        *_resolve_ordering(
            sort,
            _VAT_SORT_COLUMNS,
            [VatReturn.period.desc(), VatReturn.created_at.desc(), VatReturn.id.desc()],
        )
    )
    rows = list(session.scalars(stmt))
    statuses = _projected_vat_statuses(session, rows)
    if q is not None and q.strip() != "":
        needle_lower = q.strip().casefold()
        rows = [
            row
            for row in rows
            if needle_lower in str(row.id).casefold()
            or needle_lower in row.country.casefold()
            or needle_lower in row.period.casefold()
            or needle_lower in row.currency.casefold()
            or needle_lower in statuses[row.id].casefold()
        ]
    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    items = [
        permission_service.serialize(
            principal,
            _vat_snapshot(row, projected_status=statuses[row.id]),
            {},
        )
        for row in page_rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def _resolve_tax_site_config(session: Session, row: VatReturn) -> TaxSiteConfig | None:
    if row.store_id is not None:
        today_cn = datetime.now(_CN_TZ).date()
        return session.scalar(
            select(TaxSiteConfig)
            .where(
                TaxSiteConfig.store_id == row.store_id,
                TaxSiteConfig.site == row.country,
                TaxSiteConfig.status == "active",
                TaxSiteConfig.effective_from <= today_cn,
            )
            .order_by(TaxSiteConfig.effective_from.desc(), TaxSiteConfig.created_at.desc())
        )
    return None


def _resolve_amount_cny(session: Session, row: VatReturn) -> Decimal:
    if row.currency.upper() == "CNY":
        return Decimal(row.amount)
    if isinstance(row.details_json, Mapping) and "amountCny" in row.details_json:
        return Decimal(str(row.details_json["amountCny"])).quantize(
            _MONEY_QUANTUM, rounding=ROUND_HALF_UP
        )
    fx_row = session.scalar(
        select(FxRate)
        .where(
            FxRate.from_ccy == row.currency.upper(),
            FxRate.to_ccy == "CNY",
        )
        .order_by(FxRate.period.desc(), FxRate.id.desc())
    )
    if fx_row is not None:
        converted = Decimal(row.amount) * Decimal(fx_row.rate)
        return converted.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    return Decimal(row.amount)


def _resolve_gross_amount(row: VatReturn) -> Decimal:
    if isinstance(row.details_json, Mapping) and "grossAmount" in row.details_json:
        gross = Decimal(str(row.details_json["grossAmount"]))
        if gross > Decimal("0"):
            return gross
    return row.amount


def vat_return_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与乐观锁校验的当前 VAT 申报单版本号读取."""
    row = session.get(VatReturn, UUID(entity_id))
    if row is None:
        raise not_found(message="VAT 申报记录不存在")
    return int(row.version)


def _execute_vat_return_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    vat_return_id: UUID,
    *,
    payload: Mapping[str, Any],
    expected_version: int | None,
) -> dict[str, Any]:
    row = session.get(VatReturn, vat_return_id)
    if row is None:
        raise not_found(message="VAT 申报记录不存在")
    scope = permission_service.store_scope(principal, "VatReturn")
    if not _store_visible(scope, row.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"VAT 申报记录当前状态 {row.status} 不允许提交",
            details={"status": row.status},
            status_code=409,
        )
    if expected_version is not None and int(row.version) != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(row.version)},
            status_code=409,
        )

    before = _vat_snapshot(row, projected_status=row.status)
    config = _resolve_tax_site_config(session, row)
    is_marketplace = bool(row.platform_collected) or (
        config is not None and config.liability == "marketplace_collects"
    )
    now = datetime.now(UTC)
    actor_user_id = principal.effective_user_id or principal.user_id
    memo_line_id = cast(UUID | None, None)
    voucher_id = cast(UUID | None, None)
    liability_kind: str

    details: dict[str, Any] = {}
    if isinstance(row.details_json, Mapping):
        details = dict(row.details_json)
    if "comment" in payload and payload["comment"] is not None:
        details["submitComment"] = payload["comment"]
    if "reason" in payload and payload["reason"] is not None:
        details["submitReason"] = payload["reason"]

    if is_marketplace:
        liability_kind = "marketplace_collects"
        if row.store_id is not None:
            amount_cny = _resolve_amount_cny(session, row)
            memo = VatMemoLine(
                id=uuid4(),
                settlement_id=None,
                store_id=row.store_id,
                site=row.country,
                period=row.period,
                currency=row.currency,
                amount_fc=row.amount,
                amount_cny=amount_cny,
                source_row_id=None,
                note="平台代扣VAT备查(不生成凭证)",
                created_at=now,
                provenance_json={
                    "vatReturnId": str(row.id),
                    "actorType": "agent" if principal.is_agent else "human",
                    "actorId": None if actor_user_id is None else str(actor_user_id),
                },
            )
            session.add(memo)
            session.flush()
            memo_line_id = memo.id
            details["memoLineId"] = str(memo.id)
        else:
            details["memoSkippedReason"] = "no_store_id"
        details["liability"] = "marketplace_collects"
    elif config is not None and config.liability == "not_applicable":
        liability_kind = "not_applicable"
        details["liability"] = "not_applicable"
    else:
        if config is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "卖家自负站点必须先配置站点税务责任及税率(tax_site_config)",
                details={
                    "storeId": None if row.store_id is None else str(row.store_id),
                    "site": row.country,
                },
                status_code=422,
            )
        liability_kind = "seller_self"
        r_num = int(config.vat_rate_num)
        r_den = int(config.vat_rate_den)
        gross = _resolve_gross_amount(row)
        if gross <= Decimal("0"):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "卖家自负计提金额必须大于 0",
                status_code=422,
            )
        vat_output_amount = (gross * Decimal(r_num) / Decimal(r_den + r_num)).quantize(
            _MONEY_QUANTUM, rounding=ROUND_HALF_UP
        )
        net_revenue = gross - vat_output_amount
        accounts = resolve_posting_accounts(allow_placeholder=True)
        ar_acc = accounts["platform_receivable"]
        rev_acc = accounts["sales_revenue"]
        vat_acc = accounts["vat_output"]
        summary = f"VAT 销项计提 {row.country} {row.period}"
        source_ref = str(row.id)
        lines: list[VoucherLineDraft] = [
            VoucherLineDraft(
                line_no=1,
                account_key=ar_acc.key,
                account_code=ar_acc.code,
                account_name=ar_acc.name,
                debit=gross,
                credit=Decimal("0"),
                summary=summary,
                source_ref=source_ref,
            ),
            VoucherLineDraft(
                line_no=2,
                account_key=rev_acc.key,
                account_code=rev_acc.code,
                account_name=rev_acc.name,
                debit=Decimal("0"),
                credit=net_revenue,
                summary=summary,
                source_ref=source_ref,
            ),
        ]
        if vat_output_amount > Decimal("0"):
            lines.append(
                VoucherLineDraft(
                    line_no=3,
                    account_key=vat_acc.key,
                    account_code=vat_acc.code,
                    account_name=vat_acc.name,
                    debit=Decimal("0"),
                    credit=vat_output_amount,
                    summary=summary,
                    source_ref=source_ref,
                )
            )
        voucher = create_balanced_voucher_draft(
            session,
            store_id=row.store_id,
            period=row.period,
            source_type="vat_return",
            source_id=source_ref,
            currency=row.currency,
            origin="agent" if principal.is_agent else "human",
            created_by=str(actor_user_id) if actor_user_id is not None else "system",
            on_behalf_of=principal.on_behalf_of,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=lines,
            allow_closed_period=False,
            provenance_json={
                "vatReturnId": source_ref,
                "country": row.country,
                "liability": "seller_self",
                "vatRateNum": r_num,
                "vatRateDen": r_den,
            },
        )
        voucher_id = voucher.id
        row.voucher_id = voucher.id
        details["liability"] = "seller_self"
        details["grossAmount"] = str(gross)
        details["netRevenueAmount"] = str(net_revenue)
        details["vatOutputAmount"] = str(vat_output_amount)
        details["vatRateNum"] = r_num
        details["vatRateDen"] = r_den
        details["voucherId"] = str(voucher.id)

    row.accrual_only = True
    row.status = "filed"
    row.submitted_by = actor_user_id
    row.submitted_at = now
    row.updated_at = now
    row.details_json = details
    flag_modified(row, "details_json")
    row.version = int(row.version) + 1
    session.flush()

    after = _vat_snapshot(row, projected_status=row.status)
    return {
        "id": str(row.id),
        "status": row.status,
        "version": int(row.version),
        "applied": True,
        "liability": liability_kind,
        "accrualOnly": bool(row.accrual_only),
        "voucherId": None if voucher_id is None else str(voucher_id),
        "memoLineId": None if memo_line_id is None else str(memo_line_id),
        "vatReturn": after,
        **action_audit(before=before, after=after),
    }


def submit_vat_return(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    vat_return_id: str,
    body: VatReturnSubmitBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """提交 VAT 申报记录审核 (高风险, 走 ApprovalGateway + register_effect)."""
    permission_service.require(principal, "vat_return:write")
    row = _load_vat_return_for_write(session, principal, permission_service, vat_return_id)
    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)

    replay = find_action_replay(
        session,
        principal,
        key=idempotency_key,
        payload=payload,
        action="VatReturn.submit",
    )
    if replay is not None:
        return dict(replay)

    projected = _projected_vat_statuses(session, [row])[row.id]
    if projected not in {"draft", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"VAT 申报记录当前状态 {projected} 不允许提交审核",
            details={"status": projected},
            status_code=409,
        )

    _ensure_baseline_entity_version(
        session,
        entity="VatReturn",
        entity_id=str(row.id),
        version=int(row.version),
        changed_at=row.created_at,
        action_id="VatReturn.create",
        snapshot=_vat_snapshot(row, projected_status=row.status),
    )

    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    result = dispatcher.dispatch(
        principal=principal,
        permission="vat_return:write",
        risk_tier=RiskTier.HIGH,
        action="VatReturn.submit",
        entity="VatReturn",
        entity_id=row.id,
        payload=payload,
        expected_version=body.expected_version,
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=lambda: _execute_vat_return_submit(
            session,
            principal,
            permission_service,
            row.id,
            payload=payload,
            expected_version=body.expected_version,
        ),
    )
    output = dict(result)
    if "id" not in output:
        output["id"] = str(row.id)
    if "status" not in output:
        output["status"] = _projected_vat_statuses(session, [row])[row.id]
    if "version" not in output:
        output["version"] = int(row.version)
    return output


def apply_vat_return_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 VatReturn.submit 生效."""
    return _execute_vat_return_submit(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        payload=effect["payload"],
        expected_version=int(effect["boundVersion"]),
    )


register_effect("VatReturn.submit", apply_vat_return_submit, vat_return_version)


def list_export_rebates(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询出口退税/免税案卷列表."""
    permission_service.require(principal, "export_tax_rebate:read")
    scope = permission_service.store_scope(principal, "ExportRebateCase")
    stmt = apply_store_scope(select(ExportRebateCase), ExportRebateCase.store_id, scope)
    if q is not None and q.strip() != "":
        needle = q.strip()
        pattern = f"%{needle}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(ExportRebateCase.id, needle),
                ExportRebateCase.case_no.ilike(pattern),
                ExportRebateCase.period.ilike(pattern),
                ExportRebateCase.status.ilike(pattern),
                ExportRebateCase.completeness.ilike(pattern),
                ExportRebateCase.filing_ref.ilike(pattern),
            )
        )
    stmt = stmt.order_by(
        *_resolve_ordering(
            sort,
            _REBATE_SORT_COLUMNS,
            [ExportRebateCase.created_at.desc(), ExportRebateCase.id.desc()],
        )
    )
    rows = list(session.scalars(stmt))
    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    items = [
        permission_service.serialize(principal, _rebate_snapshot(row), {}) for row in page_rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def _parse_rebate_document_meta(meta_raw: str | None) -> tuple[str, str | None, int | None]:
    if meta_raw is None or meta_raw.strip() == "":
        return "other", None, None
    try:
        parsed = json.loads(meta_raw)
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "meta 必须是合法 JSON 对象",
            status_code=422,
        ) from exc
    if isinstance(parsed, Mapping):
        doc_type = "other"
        if "docType" in parsed and parsed["docType"] is not None:
            doc_type = str(parsed["docType"]).strip()
        elif "documentType" in parsed and parsed["documentType"] is not None:
            doc_type = str(parsed["documentType"]).strip()
        if doc_type == "":
            raise APIError(ErrorCode.VALIDATION_ERROR, "docType 不能为空", status_code=422)

        note = cast(str | None, None)
        if "note" in parsed and parsed["note"] is not None:
            note = str(parsed["note"])
        elif "description" in parsed and parsed["description"] is not None:
            note = str(parsed["description"])

        expected_version = cast(int | None, None)
        if "expectedVersion" in parsed and parsed["expectedVersion"] is not None:
            raw_ver = parsed["expectedVersion"]
            if type(raw_ver) is not int or raw_ver < 0:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    "expectedVersion 必须是非负整数",
                    status_code=422,
                )
            expected_version = raw_ver
        return doc_type, note, expected_version
    raise APIError(
        ErrorCode.VALIDATION_ERROR,
        "meta 必须是 JSON 对象",
        status_code=422,
    )


def upload_rebate_document(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    case_id: str,
    filename: str,
    content_type: str | None,
    content: bytes,
    meta_raw: str | None,
    file_storage: FileStorage,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """上传出口退税单证并落盘 FileObject (中风险, 支持 24h 撤销)."""
    permission_service.require(principal, "export_tax_rebate:write")
    row = _load_rebate_for_write(session, principal, permission_service, case_id)
    cleaned_name = filename.strip()
    if cleaned_name == "":
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件名不能为空", status_code=422)
    if len(content) == 0:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件不能为空", status_code=422)
    if len(content) > _MAX_UPLOAD_BYTES:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件超过 50MB 限制", status_code=422)

    doc_type, note, expected_version = _parse_rebate_document_meta(meta_raw)
    file_sha256 = hashlib.sha256(content).hexdigest()
    payload: dict[str, Any] = {
        "caseId": str(row.id),
        "fileName": cleaned_name,
        "fileSha256": file_sha256,
        "fileSize": len(content),
        "docType": doc_type,
        "note": note,
        "expectedVersion": expected_version,
    }

    replay = find_action_replay(
        session,
        principal,
        key=idempotency_key,
        payload=payload,
        action="ExportRebateCase.documents",
    )
    if replay is not None:
        return dict(replay)

    if row.status == "filed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已申报登记的出口退税案卷不允许继续上传单证",
            details={"status": row.status},
            status_code=409,
        )

    _ensure_baseline_entity_version(
        session,
        entity="ExportRebateCase",
        entity_id=str(row.id),
        version=int(row.version),
        changed_at=row.created_at,
        action_id="ExportRebateCase.create",
        snapshot=_rebate_audit_state(row),
    )

    owner_id = principal.effective_user_id or principal.user_id

    def _work() -> dict[str, Any]:
        file_obj = session.scalar(select(FileObject).where(FileObject.sha256 == file_sha256))
        if file_obj is None:
            stored_path = file_storage.write(file_sha256, content)
            file_obj = FileObject(
                id=uuid4(),
                sha256=file_sha256,
                filename=cleaned_name[:512],
                content_type=content_type,
                size=len(content),
                storage_path=str(stored_path),
                uploaded_by=owner_id,
                created_at=datetime.now(UTC),
            )
            session.add(file_obj)
            session.flush()

        before = _rebate_audit_state(row)
        now = datetime.now(UTC)
        docs_list = copy.deepcopy(list(row.docs_json))
        doc_entry = {
            "fileId": str(file_obj.id),
            "fileName": cleaned_name,
            "sha256": file_sha256,
            "size": len(content),
            "contentType": content_type,
            "docType": doc_type,
            "note": note,
            "uploadedBy": None if owner_id is None else str(owner_id),
            "uploadedAt": now.isoformat(),
        }
        docs_list.append(doc_entry)
        row.docs_json = docs_list
        flag_modified(row, "docs_json")
        row.version = int(row.version) + 1
        row.updated_at = now
        session.flush()

        after = _rebate_audit_state(row)
        return {
            "id": str(row.id),
            "status": row.status,
            "version": int(row.version),
            "fileId": str(file_obj.id),
            "sha256": file_sha256,
            "document": doc_entry,
            "docs": copy.deepcopy(docs_list),
            "completeness": row.completeness,
            **action_audit(before=before, after=after),
        }

    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    result = dispatcher.dispatch(
        principal=principal,
        permission="export_tax_rebate:write",
        risk_tier=RiskTier.MEDIUM,
        action="ExportRebateCase.documents",
        entity="ExportRebateCase",
        entity_id=row.id,
        payload=payload,
        expected_version=expected_version,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def validate_export_rebate(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    case_id: str,
    body: ExportRebateValidateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """出口退税单证齐套校验 (低风险)."""
    permission_service.require(principal, "export_tax_rebate:write")
    row = _load_rebate_for_write(session, principal, permission_service, case_id)
    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)

    replay = find_action_replay(
        session,
        principal,
        key=idempotency_key,
        payload=payload,
        action="ExportRebateCase.validate",
    )
    if replay is not None:
        return dict(replay)

    if row.status == "filed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已申报登记的出口退税案卷不允许重复校验",
            details={"status": row.status},
            status_code=409,
        )

    _ensure_baseline_entity_version(
        session,
        entity="ExportRebateCase",
        entity_id=str(row.id),
        version=int(row.version),
        changed_at=row.created_at,
        action_id="ExportRebateCase.create",
        snapshot=_rebate_audit_state(row),
    )

    def _work() -> dict[str, Any]:
        before = _rebate_audit_state(row)
        now = datetime.now(UTC)
        present_types: set[str] = set()
        for doc in row.docs_json:
            if isinstance(doc, Mapping) and "docType" in doc and doc["docType"] is not None:
                raw_type = str(doc["docType"]).strip()
                folded = raw_type.casefold()
                canonical = raw_type
                if folded in _DOC_TYPE_ALIASES:
                    canonical = _DOC_TYPE_ALIASES[folded]
                present_types.add(canonical)

        missing_types = [item for item in _REQUIRED_REBATE_DOC_TYPES if item not in present_types]
        is_complete = len(missing_types) == 0
        row.completeness = "complete" if is_complete else "incomplete"
        row.status = "complete" if is_complete else "collecting"
        summary_data: dict[str, Any] = {
            "complete": is_complete,
            "requiredTypes": list(_REQUIRED_REBATE_DOC_TYPES),
            "presentTypes": sorted(present_types),
            "missingTypes": missing_types,
            "docCount": len(row.docs_json),
            "checkedAt": now.isoformat(),
        }
        if body.note is not None:
            summary_data["note"] = body.note
        row.validation_summary_json = summary_data
        flag_modified(row, "validation_summary_json")
        row.version = int(row.version) + 1
        row.updated_at = now
        session.flush()

        after = _rebate_audit_state(row)
        return {
            "id": str(row.id),
            "status": row.status,
            "completeness": row.completeness,
            "version": int(row.version),
            "validationSummary": copy.deepcopy(summary_data),
            **action_audit(before=before, after=after),
        }

    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    result = dispatcher.dispatch(
        principal=principal,
        permission="export_tax_rebate:write",
        risk_tier=RiskTier.LOW,
        action="ExportRebateCase.validate",
        entity="ExportRebateCase",
        entity_id=row.id,
        payload=payload,
        expected_version=body.expected_version,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def file_export_rebate(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    case_id: str,
    body: ExportRebateFileBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """登记出口退税已向税务申报 (critical 危动作, 仅真人)."""
    permission_service.require(principal, "export_tax_rebate:submit")
    row = _load_rebate_for_write(session, principal, permission_service, case_id)
    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)

    replay = find_action_replay(
        session,
        principal,
        key=idempotency_key,
        payload=payload,
        action="ExportRebateCase.file",
    )
    if replay is not None:
        return dict(replay)

    _ensure_baseline_entity_version(
        session,
        entity="ExportRebateCase",
        entity_id=str(row.id),
        version=int(row.version),
        changed_at=row.created_at,
        action_id="ExportRebateCase.create",
        snapshot=_rebate_audit_state(row),
    )

    def _work() -> dict[str, Any]:
        if row.status != "complete":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅已完成单证齐套校验(complete)的出口退税案卷可登记申报",
                details={"status": row.status},
                status_code=409,
            )
        before = _rebate_audit_state(row)
        now = datetime.now(UTC)
        actor_user_id = principal.effective_user_id or principal.user_id
        filing_ref = (
            body.filing_ref.strip()
            if body.filing_ref is not None
            else f"TAX-{row.id.hex[:8].upper()}"
        )
        row.status = "filed"
        row.filed_by = actor_user_id
        row.filed_at = now
        row.filing_ref = filing_ref
        row.version = int(row.version) + 1
        row.updated_at = now
        session.flush()

        after = _rebate_audit_state(row)
        return {
            "id": str(row.id),
            "status": row.status,
            "version": int(row.version),
            "filingRef": row.filing_ref,
            "filedBy": None if row.filed_by is None else str(row.filed_by),
            "filedAt": now.isoformat(),
            **action_audit(before=before, after=after),
        }

    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    result = dispatcher.dispatch(
        principal=principal,
        permission="export_tax_rebate:submit",
        risk_tier=RiskTier.CRITICAL,
        action="ExportRebateCase.file",
        entity="ExportRebateCase",
        entity_id=row.id,
        payload=payload,
        expected_version=body.expected_version,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


__all__ = [
    "ExportRebateFileBody",
    "ExportRebateValidateBody",
    "VatReturnSubmitBody",
    "apply_vat_return_submit",
    "file_export_rebate",
    "list_export_rebates",
    "list_vat_returns",
    "submit_vat_return",
    "upload_rebate_document",
    "validate_export_rebate",
    "vat_return_version",
]
