"""P3-01-funds 领域服务: 结算清分生单, 异常打标, AR/AP 账龄, 核销匹配提交与资金流水."""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr
from sqlalchemy import delete, false, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import lock_for_update, uuid_text_match
from crosserp.db.schema import (
    Approval,
    CashTransaction,
    Clearing,
    EntityVersion,
    FxRate,
    FxRateDaily,
    Issue,
    MappingRule,
    OrderLine,
    PurchaseReceipt,
    ReconRun,
    Settlement,
    SettlementLine,
    SettlementSplitLine,
    Store,
    Supplier,
    SupplierStatement,
    VoucherLine,
)
from crosserp.iam.scope import (
    AllStores,
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_store_scope,
    apply_warehouse_scope,
    store_contains,
)
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
)
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

_MINOR_QUANTUM = Decimal("0.0001")
_BASE_CURRENCY = "CNY"
_CLEARING_WINDOW_DAYS = 15
_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")
_POSTED_APPROVAL_STATES = ("approved", "auto_effective", "initiator_confirmed")

_VALID_SPLIT_BUCKETS = (
    "sales_revenue",
    "platform_fee",
    "fba_fee",
    "ad_cost",
    "refund_revenue",
    "refund_fee",
    "platform_reserve",
)
_ALL_SPLIT_BUCKETS = (*_VALID_SPLIT_BUCKETS, "unmapped")

ALLOWED_ISSUE_TAGS = frozenset(
    {
        "fee_spike",
        "fx_gap",
        "refund_delay",
        "missing_order",
        "timing_diff",
        "tax_memo",
    }
)

_AGING_BUCKETS = ("0-30", "31-60", "61-90", "90+")

_AMOUNT_FIELDS: dict[str, str] = {
    "amount": "sku.cost:read",
    "amountFc": "sku.cost:read",
    "amountCny": "sku.cost:read",
    "baseAmount": "sku.cost:read",
    "netPayout": "sku.cost:read",
    "payoutAmount": "sku.cost:read",
    "payoutAmountCny": "sku.cost:read",
    "expectedReceivableCny": "sku.cost:read",
    "differenceCny": "sku.cost:read",
    "remainingAmount": "sku.cost:read",
    "clearedAmount": "sku.cost:read",
    "total": "sku.cost:read",
    "totalDebit": "sku.cost:read",
    "balance": "sku.cost:read",
    "bankCharge": "sku.cost:read",
    "fxDiff": "sku.cost:read",
    "payoutTotal": "sku.cost:read",
    "arAmount": "sku.cost:read",
    "difference": "sku.cost:read",
}


class SettlementSplitDraftInput(CamelModel):
    """结算清分生成凭证草稿请求体(兼容 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class IssueTagInput(CamelModel):
    """对账异常打标签请求体(兼容 OpenAPI ActionInput)."""

    tags: list[StrictStr] | None = Field(default=None)
    tag: StrictStr | None = Field(default=None, max_length=64)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class ClearingSubmitInput(CamelModel):
    """收付款核销提交审批请求体(兼容 OpenAPI ActionInput)."""

    clearing_id: UUID | None = Field(default=None, alias="clearingId")
    settlement_id: UUID | None = Field(default=None, alias="settlementId")
    cash_txn_id: UUID | None = Field(default=None, alias="cashTxnId")
    cash_txn_ids: list[UUID] | None = Field(default=None, alias="cashTxnIds")
    bank_charge_minor: StrictInt | None = Field(default=None, alias="bankChargeMinor", ge=0)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _round_half_up_4(value: Decimal) -> Decimal:
    return value.quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)


def _money(amount: Decimal, currency: str) -> dict[str, int | str]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _parse_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _serialize_amount_item(
    permission_service: PermissionService,
    principal: Principal,
    record: dict[str, Any],
) -> dict[str, Any]:
    return permission_service.serialize(principal, record, _AMOUNT_FIELDS)


def _aging_bucket(days: int) -> str:
    if days <= 30:
        return "0-30"
    if days <= 60:
        return "31-60"
    if days <= 90:
        return "61-90"
    return "90+"


def _resolve_fx_rate(
    session: Session,
    *,
    currency: str,
    rate_date: date,
) -> tuple[Decimal, str, str] | None:
    """优先取已审批日汇率, 降级取月汇率, CNY 恒为 1."""
    if currency == _BASE_CURRENCY:
        return Decimal("1"), "CNY=1", "1"
    daily = session.scalar(
        select(FxRateDaily).where(
            FxRateDaily.rate_date == rate_date,
            FxRateDaily.from_ccy == currency,
            FxRateDaily.to_ccy == _BASE_CURRENCY,
            FxRateDaily.status == "approved",
        )
    )
    if daily is not None:
        rate = Decimal(daily.rate_num) / Decimal(daily.rate_den)
        rate_text = format(rate.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP), "f")
        trimmed = rate_text.rstrip("0").rstrip(".")
        return rate, "fx_rate_daily", trimmed if trimmed else "0"
    period = rate_date.strftime("%Y-%m")
    monthly = session.scalar(
        select(FxRate).where(
            FxRate.period == period,
            FxRate.from_ccy == currency,
            FxRate.to_ccy == _BASE_CURRENCY,
        )
    )
    if monthly is not None:
        return monthly.rate, "fx_rate", format(monthly.rate, "f")
    return None


def _mapping_str(body: Mapping[str, Any], key: str) -> str | None:
    if key not in body:
        return None
    val = body[key]
    if val is not None:
        if type(val) is str:
            stripped = val.strip()
            return stripped if stripped else None
        return str(val)
    return None


def _is_rule_confirmed(rule: MappingRule) -> bool:
    return bool(rule.verified) or rule.status == "confirmed"


def _match_fee_rule(
    rules: Sequence[MappingRule],
    *,
    store_id: UUID,
    line: SettlementLine,
) -> MappingRule | None:
    """按店铺优先级匹配 (amountType, amountDescription) 或 transactionType."""
    store_text = str(store_id)
    best_score = -1
    best_rule: MappingRule | None
    best_rule = None
    for rule in rules:
        if rule.status in {"superseded", "rejected", "inactive"}:
            continue
        raw_body = rule.body_json
        if isinstance(raw_body, Mapping):
            rule_store = _mapping_str(raw_body, "storeId")
        else:
            continue
        if rule_store is not None and rule_store != store_text:
            continue
        store_bonus = 10 if rule_store == store_text else 0
        amt_type = _mapping_str(raw_body, "amountType")
        amt_desc = _mapping_str(raw_body, "amountDescription")
        txn_type = _mapping_str(raw_body, "transactionType")

        score = -1
        if amt_type is not None:
            if line.amount_type != amt_type:
                continue
            if amt_desc is not None:
                if line.amount_description != amt_desc:
                    continue
                score = store_bonus + 4
            else:
                score = store_bonus + 2
        elif txn_type is not None:
            if line.transaction_type != txn_type:
                continue
            score = store_bonus + 1
        else:
            continue

        if score > best_score:
            best_score = score
            best_rule = rule
    return best_rule


def _bucket_from_rule(rule: MappingRule, line: SettlementLine) -> str:
    raw_body = rule.body_json
    if isinstance(raw_body, Mapping):
        explicit = _mapping_str(raw_body, "bucket")
    else:
        return "unmapped"
    if explicit is None:
        explicit = _mapping_str(raw_body, "accountKey")
    if explicit is not None and explicit in _VALID_SPLIT_BUCKETS:
        return explicit

    category = _mapping_str(raw_body, "feeCategory")
    if category is None:
        return "unmapped"
    norm = category.casefold()
    if norm in _VALID_SPLIT_BUCKETS:
        return norm
    is_refund = line.transaction_type.casefold() == "refund"
    if norm in {"principal", "shipping_charge"}:
        return "refund_revenue" if (is_refund or line.amount < 0) else "sales_revenue"
    if norm in {"commission", "shipping", "promotion", "other"}:
        return "refund_fee" if (is_refund and line.amount > 0) else "platform_fee"
    if norm == "fba":
        return "refund_fee" if (is_refund and line.amount > 0) else "fba_fee"
    if norm == "ads":
        return "ad_cost"
    if norm == "refund":
        if line.amount_type == "ItemPrice" or line.amount < 0:
            return "refund_revenue"
        return "refund_fee"
    if norm in {"reserve", "platform_reserve"}:
        return "platform_reserve"
    return "unmapped"


def _compute_settlement_split(
    session: Session,
    settlement: Settlement,
) -> dict[str, Any]:
    """按 07 B-5.4 确定性汇总清分桶, 汇率与未确认映射."""
    lines = list(
        session.scalars(
            select(SettlementLine)
            .where(SettlementLine.settlement_id == settlement.id)
            .order_by(SettlementLine.posted_at.asc(), SettlementLine.id.asc())
        )
    )
    rules = list(
        session.scalars(
            select(MappingRule)
            .where(MappingRule.kind == "fee")
            .order_by(MappingRule.created_at.asc(), MappingRule.id.asc())
        )
    )
    rate_date = settlement.period_end.astimezone(UTC).date()
    rate_info = _resolve_fx_rate(session, currency=settlement.currency, rate_date=rate_date)
    rate = None if rate_info is None else rate_info[0]
    fx_source = None if rate_info is None else rate_info[1]
    rate_text = None if rate_info is None else rate_info[2]

    bucket_fc: dict[str, Decimal] = {}
    bucket_line_cny_sum: dict[str, Decimal] = {}
    bucket_count: dict[str, int] = {}
    bucket_rule_ids: dict[str, list[str]] = {}
    bucket_raw_ids: dict[str, list[int]] = {}
    bucket_confirmed: dict[str, bool] = {}

    unconfirmed_rule_ids: list[str] = []
    unmapped_count = 0
    line_records: list[dict[str, Any]] = []

    for line in lines:
        matched = _match_fee_rule(rules, store_id=settlement.store_id, line=line)
        confirmed = False
        fee_map_id: UUID | None
        fee_map_id = None
        if matched is None:
            bucket = "unmapped"
            unmapped_count += 1
        elif not _is_rule_confirmed(matched):
            bucket = "unmapped"
            fee_map_id = matched.id
            unmapped_count += 1
            rule_str = str(matched.id)
            if rule_str not in unconfirmed_rule_ids:
                unconfirmed_rule_ids.append(rule_str)
        else:
            fee_map_id = matched.id
            bucket = _bucket_from_rule(matched, line)
            if bucket == "unmapped":
                unmapped_count += 1
            else:
                confirmed = True

        line_cny = None if rate is None else _round_half_up_4(line.amount * rate)
        line_records.append(
            {
                "line": line,
                "bucket": bucket,
                "feeMapId": fee_map_id,
                "confirmed": confirmed,
                "amountFc": line.amount,
                "amountCny": line_cny,
            }
        )

        if bucket not in bucket_fc:
            bucket_fc[bucket] = Decimal("0")
            bucket_line_cny_sum[bucket] = Decimal("0")
            bucket_count[bucket] = 0
            bucket_rule_ids[bucket] = []
            bucket_raw_ids[bucket] = []
            bucket_confirmed[bucket] = confirmed

        bucket_fc[bucket] += line.amount
        if line_cny is not None:
            bucket_line_cny_sum[bucket] += line_cny
        bucket_count[bucket] += 1
        if not confirmed:
            bucket_confirmed[bucket] = False
        if fee_map_id is not None and str(fee_map_id) not in bucket_rule_ids[bucket]:
            bucket_rule_ids[bucket].append(str(fee_map_id))
        if line.raw_row_id is not None and line.raw_row_id not in bucket_raw_ids[bucket]:
            bucket_raw_ids[bucket].append(line.raw_row_id)

    bucket_rows: list[dict[str, Any]] = []
    sum_bucket_cny = Decimal("0")
    sum_line_cny = Decimal("0")
    for bucket_name in _ALL_SPLIT_BUCKETS:
        if bucket_name not in bucket_fc:
            continue
        amt_fc = bucket_fc[bucket_name]
        amt_cny = None if rate is None else _round_half_up_4(amt_fc * rate)
        if amt_cny is not None:
            sum_bucket_cny += amt_cny
            sum_line_cny += bucket_line_cny_sum[bucket_name]
        bucket_rows.append(
            {
                "id": f"{settlement.id}:{bucket_name}",
                "bucket": bucket_name,
                "accountKey": None if bucket_name == "unmapped" else bucket_name,
                "currency": settlement.currency,
                "amountFc": _money(amt_fc, settlement.currency),
                "amountCny": None if amt_cny is None else _money(amt_cny, _BASE_CURRENCY),
                "lineCount": bucket_count[bucket_name],
                "status": "confirmed" if bucket_confirmed[bucket_name] else "suspended",
                "feeMapIds": bucket_rule_ids[bucket_name],
                "rawRowIds": bucket_raw_ids[bucket_name],
            }
        )

    expected_receivable_cny = None if rate is None else _round_half_up_4(settlement.total * rate)
    lines_fc_total = sum((line.amount for line in lines), Decimal("0"))
    fc_matches_total = lines_fc_total == settlement.total
    cny_matches_total = (
        expected_receivable_cny is not None
        and sum_bucket_cny == expected_receivable_cny
        and sum_line_cny == expected_receivable_cny
    )
    difference_cny = (
        None if expected_receivable_cny is None else sum_bucket_cny - expected_receivable_cny
    )
    can_draft = (
        len(lines) > 0
        and unmapped_count == 0
        and len(unconfirmed_rule_ids) == 0
        and rate is not None
        and fc_matches_total
        and cny_matches_total
    )

    return {
        "lines": lines,
        "lineRecords": line_records,
        "bucketRows": bucket_rows,
        "rate": rate,
        "rateText": rate_text,
        "rateDate": rate_date.isoformat(),
        "fxSource": fx_source,
        "unmappedCount": unmapped_count,
        "unconfirmedRuleIds": unconfirmed_rule_ids,
        "expectedReceivableCny": expected_receivable_cny,
        "sumBucketCny": sum_bucket_cny,
        "sumLineCny": sum_line_cny,
        "differenceCny": difference_cny,
        "fcMatchesTotal": fc_matches_total,
        "cnyMatchesTotal": cny_matches_total,
        "canDraftVoucher": can_draft,
    }


def read_settlement_split(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    settlement_id_raw: str,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """GET /finance/settlements/{id}/split 结算清分计算."""
    permission_service.require(principal, "payment_reconciliation:read")
    scope = permission_service.store_scope(principal, "Settlement")
    settlement_id = _parse_uuid(settlement_id_raw, message="结算单不存在")
    settlement = session.get(Settlement, settlement_id)
    if settlement is None or not store_contains(scope, settlement.store_id):
        raise not_found(message="结算单不存在")

    computed = _compute_settlement_split(session, settlement)
    bucket_rows = list(computed["bucketRows"])

    if q is not None and q.strip():
        needle = q.strip().casefold()
        compact_needle = needle.replace("-", "")
        filtered: list[dict[str, Any]] = []
        for row in bucket_rows:
            matches_bucket = needle in str(row["bucket"]).casefold()
            matches_status = needle in str(row["status"]).casefold()
            matches_rule = any(
                compact_needle in rid.replace("-", "").casefold() for rid in row["feeMapIds"]
            )
            matches_settle = compact_needle in str(settlement.id).replace("-", "").casefold()
            if matches_bucket or matches_status or matches_rule or matches_settle:
                filtered.append(row)
        bucket_rows = filtered

    selected_sort = "bucket" if sort is None or sort == "" else sort
    descending = selected_sort.startswith("-")
    sort_field = selected_sort[1:] if descending else selected_sort
    if sort_field not in {"bucket", "amountFc", "amountCny", "lineCount"}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "sort 只支持 bucket, amountFc, amountCny, lineCount",
            status_code=422,
        )

    def _split_sort_key(item: dict[str, Any]) -> tuple[Any, str]:
        if sort_field == "amountFc":
            return (int(item["amountFc"]["amountMinor"]), str(item["bucket"]))
        if sort_field == "amountCny":
            cny = item["amountCny"]
            return (0 if cny is None else int(cny["amountMinor"]), str(item["bucket"]))
        if sort_field == "lineCount":
            return (int(item["lineCount"]), str(item["bucket"]))
        return (str(item["bucket"]), str(item["id"]))

    bucket_rows.sort(key=_split_sort_key, reverse=descending)
    total = len(bucket_rows)
    start = (page - 1) * page_size
    page_rows = [
        _serialize_amount_item(permission_service, principal, row)
        for row in bucket_rows[start : start + page_size]
    ]

    expected_cny = computed["expectedReceivableCny"]
    diff_cny = computed["differenceCny"]
    summary: dict[str, Any] = {
        "settlementId": str(settlement.id),
        "storeId": str(settlement.store_id),
        "externalId": settlement.external_id,
        "currency": settlement.currency,
        "status": settlement.status,
        "voucherId": None if settlement.voucher_id is None else str(settlement.voucher_id),
        "fxRate": computed["rateText"],
        "fxSource": computed["fxSource"],
        "rateDate": computed["rateDate"],
        "payoutAmount": _money(settlement.total, settlement.currency),
        "payoutAmountCny": (None if expected_cny is None else _money(expected_cny, _BASE_CURRENCY)),
        "differenceCny": (None if diff_cny is None else _money(diff_cny, _BASE_CURRENCY)),
        "unmappedCount": computed["unmappedCount"],
        "unconfirmedRuleIds": computed["unconfirmedRuleIds"],
        "canDraftVoucher": computed["canDraftVoucher"],
    }
    serialized_summary = _serialize_amount_item(permission_service, principal, summary)
    return {
        **serialized_summary,
        "items": page_rows,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _has_pending_settlement_split_approval(session: Session, settlement_id: UUID) -> bool:
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "Settlement",
            Approval.target_id == str(settlement_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    for item in approvals:
        res = item.resolution
        if isinstance(res, Mapping) and "effect" in res:
            eff = res["effect"]
            if isinstance(eff, Mapping) and eff["action"] == "Settlement.split_draft_voucher":
                return True
    return False


def _validate_split_ready(
    session: Session,
    settlement: Settlement,
) -> dict[str, Any]:
    if settlement.status == "vouchered" or settlement.voucher_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该结算单已生成清分凭证",
            status_code=409,
        )
    if _has_pending_settlement_split_approval(session, settlement.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该结算单存在待审批的清分生单请求",
            status_code=409,
        )
    computed = _compute_settlement_split(session, settlement)
    if not computed["lines"]:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "结算单无明细行, 不能生成清分凭证",
            status_code=422,
        )
    if computed["unmappedCount"] > 0 or computed["unconfirmedRuleIds"]:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "存在未映射或未确认的费用映射, 不能生成清分凭证",
            details={
                "unmappedCount": computed["unmappedCount"],
                "unconfirmedRuleIds": computed["unconfirmedRuleIds"],
            },
            status_code=422,
        )
    if computed["rate"] is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "缺少结算单结束日有效汇率或月汇率",
            details={"currency": settlement.currency, "rateDate": computed["rateDate"]},
            status_code=422,
        )
    if not computed["fcMatchesTotal"] or not computed["cnyMatchesTotal"]:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "platform_receivable 本位币净额与结算净额折算不一致",
            details={
                "fcMatchesTotal": computed["fcMatchesTotal"],
                "cnyMatchesTotal": computed["cnyMatchesTotal"],
                "expectedCny": str(computed["expectedReceivableCny"]),
                "sumBucketCny": str(computed["sumBucketCny"]),
                "sumLineCny": str(computed["sumLineCny"]),
            },
            status_code=422,
        )
    return computed


def _execute_settlement_split_draft(
    session: Session,
    settlement: Settlement,
    principal: Principal,
) -> dict[str, Any]:
    computed = _validate_split_ready(session, settlement)
    accounts = resolve_posting_accounts(allow_placeholder=True)
    rate_text = cast(str, computed["rateText"])
    fx_source = cast(str, computed["fxSource"])
    expected_receivable_cny = cast(Decimal, computed["expectedReceivableCny"])

    before = {
        "id": str(settlement.id),
        "status": settlement.status,
        "voucherId": None if settlement.voucher_id is None else str(settlement.voucher_id),
    }

    voucher_lines: list[VoucherLineDraft] = []
    line_no = 1
    source_ref = str(settlement.id)
    for row in computed["bucketRows"]:
        bucket_name = str(row["bucket"])
        cny_minor = int(row["amountCny"]["amountMinor"])
        amt_cny = Decimal(cny_minor).scaleb(-4)
        if amt_cny == Decimal("0"):
            continue
        mapping = accounts[bucket_name]
        debit = abs(amt_cny) if amt_cny < 0 else Decimal("0")
        credit = amt_cny if amt_cny > 0 else Decimal("0")
        voucher_lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=mapping.key,
                account_code=mapping.code,
                account_name=mapping.name,
                debit=debit,
                credit=credit,
                summary=f"结算清分 {settlement.external_id} {bucket_name}",
                source_ref=source_ref,
            )
        )
        line_no += 1

    if expected_receivable_cny != Decimal("0"):
        recv_acc = accounts["platform_receivable"]
        recv_debit = expected_receivable_cny if expected_receivable_cny > 0 else Decimal("0")
        recv_credit = abs(expected_receivable_cny) if expected_receivable_cny < 0 else Decimal("0")
        voucher_lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=recv_acc.key,
                account_code=recv_acc.code,
                account_name=recv_acc.name,
                debit=recv_debit,
                credit=recv_credit,
                summary=f"结算清分 {settlement.external_id} platform_receivable",
                source_ref=source_ref,
            )
        )

    period = settlement.period_end.astimezone(UTC).strftime("%Y-%m")
    if principal.user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    voucher = create_balanced_voucher_draft(
        session,
        store_id=settlement.store_id,
        period=period,
        source_type="settlement_split",
        source_id=str(settlement.id),
        currency=_BASE_CURRENCY,
        origin="agent" if principal.is_agent else "human",
        created_by=str(principal.user_id),
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=voucher_lines,
        allow_closed_period=False,
        provenance_json={
            "settlementId": str(settlement.id),
            "externalId": settlement.external_id,
            "rate": rate_text,
            "fxSource": fx_source,
        },
    )

    session.execute(
        delete(SettlementSplitLine).where(SettlementSplitLine.settlement_id == settlement.id)
    )
    now = datetime.now(UTC)
    for rec in computed["lineRecords"]:
        line_obj = cast(SettlementLine, rec["line"])
        session.add(
            SettlementSplitLine(
                id=uuid4(),
                settlement_id=settlement.id,
                bucket=str(rec["bucket"]),
                currency=settlement.currency,
                amount_fc=cast(Decimal, rec["amountFc"]),
                amount_cny=cast(Decimal, rec["amountCny"]),
                rate_text=rate_text,
                fee_map_id=cast(UUID | None, rec["feeMapId"]),
                raw_row_id=line_obj.raw_row_id,
                created_at=now,
            )
        )

    settlement.voucher_id = voucher.id
    settlement.status = "vouchered"
    session.flush()

    after = {
        "id": str(settlement.id),
        "status": settlement.status,
        "voucherId": str(voucher.id),
    }
    return {
        "id": str(settlement.id),
        "settlementId": str(settlement.id),
        "voucherId": str(voucher.id),
        "voucherNo": voucher.voucher_no,
        "status": settlement.status,
        "voucherState": voucher.state,
        "totalDebit": _money(voucher.total_debit, voucher.currency),
        "applied": True,
        **action_audit(before=before, after=after),
    }


def settlement_split_version(session: Session, entity_id: str) -> int:
    value = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == "Settlement",
            EntityVersion.entity_id == entity_id,
        )
    )
    if value is None:
        return 0
    return int(value)


def apply_settlement_split_draft_voucher(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    settlement_id = UUID(effect["entityId"])
    settlement = session.scalar(
        lock_for_update(session, select(Settlement).where(Settlement.id == settlement_id))
    )
    if settlement is None:
        raise not_found(message="结算单不存在")
    scope = permission_service.store_scope(principal, "Settlement")
    if not store_contains(scope, settlement.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    return _execute_settlement_split_draft(session, settlement, principal)


def draft_settlement_split_voucher(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    settlement_id_raw: str,
    payload: SettlementSplitDraftInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """POST /finance/settlements/{id}/split/draft-voucher 清分生成凭证草稿."""
    permission_service.require(principal, "journal_entry:create")
    settlement_id = _parse_uuid(settlement_id_raw, message="结算单不存在")
    settlement = session.scalar(
        lock_for_update(session, select(Settlement).where(Settlement.id == settlement_id))
    )
    if settlement is None:
        raise not_found(message="结算单不存在")
    scope = permission_service.store_scope(principal, "Settlement")
    if not store_contains(scope, settlement.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None and not principal.is_agent:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Settlement.split_draft_voucher",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    _validate_split_ready(session, settlement)

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="journal_entry:create",
        risk_tier=RiskTier.HIGH,
        action="Settlement.split_draft_voucher",
        entity="Settlement",
        entity_id=settlement.id,
        payload=payload_data,
        expected_version=payload.expected_version,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=lambda: _execute_settlement_split_draft(session, settlement, principal),
    )
    return cast(dict[str, Any], result)


register_effect(
    "Settlement.split_draft_voucher",
    apply_settlement_split_draft_voucher,
    settlement_split_version,
)


def _issue_store_id(session: Session, issue: Issue) -> UUID | None:
    detail = issue.detail_json
    if isinstance(detail, Mapping) and "store_id" in detail:
        raw = detail["store_id"]
        if type(raw) is str and raw.strip():
            return UUID(raw.strip())
    if issue.recon_run_id is not None:
        run = session.get(ReconRun, issue.recon_run_id)
        if run is not None:
            return run.store_id
    if issue.order_line_id is not None:
        order = session.get(OrderLine, issue.order_line_id)
        if order is not None:
            return order.store_id
    if issue.settlement_line_id is not None:
        sline = session.get(SettlementLine, issue.settlement_line_id)
        if sline is not None:
            settle = session.get(Settlement, sline.settlement_id)
            if settle is not None:
                return settle.store_id
    return None


def _issue_existing_tags(issue: Issue) -> list[str]:
    raw = issue.tags_json
    if type(raw) is list:
        return [str(item) for item in raw]
    return []


def _extract_issue_tags(payload: IssueTagInput) -> list[str]:
    raw_tags: list[str] = []
    if payload.tags is not None:
        raw_tags.extend(payload.tags)
    if payload.tag is not None:
        raw_tags.append(payload.tag)
    if not raw_tags:
        for candidate in (payload.comment, payload.reason):
            if candidate is not None and candidate.strip() in ALLOWED_ISSUE_TAGS:
                raw_tags.append(candidate.strip())
                break
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        stripped = item.strip()
        if not stripped:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "标签不能为空白",
                details={"field": "tags"},
                status_code=422,
            )
        if stripped not in seen:
            seen.add(stripped)
            cleaned.append(stripped)
    if not cleaned:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "必须提供至少一个白名单标签",
            details={"allowedTags": sorted(ALLOWED_ISSUE_TAGS)},
            status_code=422,
        )
    invalid = [tag for tag in cleaned if tag not in ALLOWED_ISSUE_TAGS]
    if invalid:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "存在非白名单异常标签",
            details={"invalidTags": invalid, "allowedTags": sorted(ALLOWED_ISSUE_TAGS)},
            status_code=422,
        )
    return cleaned


def tag_recon_issue(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    issue_id_raw: str,
    payload: IssueTagInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """POST /finance/issues/{id}/tag 异常白名单打标(low 风险)."""
    permission_service.require(principal, "integration:write")
    issue_id = _parse_uuid(issue_id_raw, message="异常不存在")
    issue = session.scalar(lock_for_update(session, select(Issue).where(Issue.id == issue_id)))
    if issue is None:
        raise not_found(message="异常不存在")

    scope = permission_service.store_scope(principal, "ReconIssue")
    store_id = _issue_store_id(session, issue)
    if store_id is None:
        if not isinstance(scope, AllStores):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    elif not store_contains(scope, store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None and not principal.is_agent:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="ReconIssue.tag",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if issue.status in {"resolved", "explained", "ignored"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"当前状态 {issue.status} 的异常不允许打标签",
            details={"status": issue.status},
            status_code=409,
        )

    tags = _extract_issue_tags(payload)

    def business_action() -> dict[str, Any]:
        locked = session.scalar(lock_for_update(session, select(Issue).where(Issue.id == issue_id)))
        if locked is None:
            raise not_found(message="异常不存在")
        if locked.status in {"resolved", "explained", "ignored"}:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"当前状态 {locked.status} 的异常不允许打标签",
                details={"status": locked.status},
                status_code=409,
            )
        existing_tags = _issue_existing_tags(locked)
        before = {
            "id": str(locked.id),
            "status": locked.status,
            "tags": existing_tags,
            "resolutionNote": locked.resolution_note,
        }
        merged = list(existing_tags)
        for tag in tags:
            if tag not in merged:
                merged.append(tag)
        locked.tags_json = merged
        flag_modified(locked, "tags_json")
        locked.status = "tagged"
        session.flush()
        after = {
            "id": str(locked.id),
            "status": locked.status,
            "tags": merged,
            "resolutionNote": locked.resolution_note,
        }
        return {
            "id": str(locked.id),
            "status": locked.status,
            "tags": merged,
            "resolutionNote": locked.resolution_note,
            **action_audit(before=before, after=after),
        }

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="integration:write",
        risk_tier=RiskTier.LOW,
        action="ReconIssue.tag",
        entity="ReconIssue",
        entity_id=issue.id,
        payload=payload_data,
        expected_version=payload.expected_version,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=business_action,
    )
    return cast(dict[str, Any], result)


def _posted_cleared_by_settlement(session: Session) -> dict[UUID, Decimal]:
    rows = session.execute(
        select(Clearing.settlement_id, func.sum(Clearing.amount))
        .where(Clearing.status == "posted", Clearing.settlement_id.is_not(None))
        .group_by(Clearing.settlement_id)
    ).all()
    cleared: dict[UUID, Decimal] = {}
    for sid, total_amt in rows:
        if sid is not None and total_amt is not None:
            cleared[sid] = Decimal(str(total_amt))
    return cleared


def _open_ar_items(
    session: Session,
    *,
    scope: StoreScope,
    as_of: date,
    q: str | None,
) -> list[dict[str, Any]]:
    stmt = apply_store_scope(
        select(Settlement, Store.name).join(Store, Store.id == Settlement.store_id),
        Settlement.store_id,
        scope,
    )
    if q is not None and q.strip():
        needle = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Settlement.external_id.ilike(needle),
                Settlement.platform.ilike(needle),
                Settlement.currency.ilike(needle),
                Store.name.ilike(needle),
                uuid_text_match(Settlement.id, q),
                uuid_text_match(Settlement.store_id, q),
            )
        )
    rows = session.execute(stmt.order_by(Settlement.period_end.desc(), Settlement.id.asc())).all()
    cleared_map = _posted_cleared_by_settlement(session)
    items: list[dict[str, Any]] = []
    for settle, store_name in rows:
        cleared = cleared_map[settle.id] if settle.id in cleared_map else Decimal("0")
        remaining = settle.total - cleared
        if remaining == Decimal("0"):
            continue
        if settle.total > Decimal("0") and remaining <= Decimal("0"):
            continue
        period_end_date = settle.period_end.astimezone(UTC).date()
        days = max(0, (as_of - period_end_date).days)
        bucket = _aging_bucket(days)
        items.append(
            {
                "id": str(settle.id),
                "settlementId": str(settle.id),
                "storeId": str(settle.store_id),
                "storeName": store_name,
                "platform": settle.platform,
                "externalId": settle.external_id,
                "currency": settle.currency,
                "periodEnd": settle.period_end.isoformat(),
                "dueAt": period_end_date.isoformat(),
                "days": days,
                "bucket": bucket,
                "amount": _money(remaining, settle.currency),
                "clearedAmount": _money(cleared, settle.currency),
                "status": "partial" if cleared != Decimal("0") else "open",
                "voucherId": None if settle.voucher_id is None else str(settle.voucher_id),
            }
        )
    return items


def list_ar(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """GET /finance/ar 未核销平台应收列表."""
    permission_service.require(principal, "report:read")
    scope = permission_service.store_scope(principal, "ReceivableView")
    as_of = datetime.now(UTC).date()
    items = _open_ar_items(session, scope=scope, as_of=as_of, q=q)

    selected_sort = "-periodEnd" if sort is None or sort == "" else sort
    descending = selected_sort.startswith("-")
    field = selected_sort[1:] if descending else selected_sort
    if field not in {"periodEnd", "amount", "days", "externalId"}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "sort 只支持 periodEnd, amount, days, externalId",
            status_code=422,
        )

    def _ar_sort_key(item: dict[str, Any]) -> tuple[Any, str]:
        if field == "amount":
            return (int(item["amount"]["amountMinor"]), str(item["id"]))
        if field == "days":
            return (int(item["days"]), str(item["id"]))
        if field == "externalId":
            return (str(item["externalId"]), str(item["id"]))
        return (str(item["periodEnd"]), str(item["id"]))

    items.sort(key=_ar_sort_key, reverse=descending)
    total = len(items)
    start = (page - 1) * page_size
    page_rows = [
        _serialize_amount_item(permission_service, principal, row)
        for row in items[start : start + page_size]
    ]
    return {"items": page_rows, "page": page, "pageSize": page_size, "total": total}


def _summarize_aging(
    rows: Sequence[dict[str, Any]],
    *,
    permission_service: PermissionService,
    principal: Principal,
    sort: str | None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    by_bucket: dict[str, dict[str, Any]] = {
        key: {"count": 0, "byCcy": {}} for key in _AGING_BUCKETS
    }
    for row in rows:
        bucket = str(row["bucket"])
        amt_obj = row["amount"]
        ccy = str(amt_obj["currency"])
        minor = int(amt_obj["amountMinor"])
        entry = by_bucket[bucket]
        entry["count"] += 1
        by_ccy = cast(dict[str, int], entry["byCcy"])
        by_ccy[ccy] = by_ccy[ccy] + minor if ccy in by_ccy else minor

    buckets_list: list[dict[str, Any]] = []
    for bucket_key in _AGING_BUCKETS:
        entry = by_bucket[bucket_key]
        by_ccy = cast(dict[str, int], entry["byCcy"])
        amounts = [
            _serialize_amount_item(
                permission_service,
                principal,
                {"currency": ccy, "amount": {"amountMinor": minor, "currency": ccy}},
            )
            for ccy, minor in sorted(by_ccy.items())
        ]
        buckets_list.append(
            {
                "key": bucket_key,
                "bucket": bucket_key,
                "count": entry["count"],
                "amounts": amounts,
            }
        )

    selected_sort = "bucket" if sort is None or sort == "" else sort
    descending = selected_sort.startswith("-")
    field = selected_sort[1:] if descending else selected_sort
    if field not in {"bucket", "count"}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "sort 只支持 bucket, count",
            status_code=422,
        )
    if field == "count":
        buckets_list.sort(key=lambda b: (int(b["count"]), str(b["bucket"])), reverse=descending)
    elif descending:
        buckets_list.reverse()

    total = len(buckets_list)
    start = (page - 1) * page_size
    return {
        "items": buckets_list[start : start + page_size],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def read_ar_aging(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """GET /finance/ar/aging 应收账龄分析."""
    permission_service.require(principal, "report:read")
    scope = permission_service.store_scope(principal, "ReceivableView")
    as_of = datetime.now(UTC).date()
    items = _open_ar_items(session, scope=scope, as_of=as_of, q=q)
    return _summarize_aging(
        items,
        permission_service=permission_service,
        principal=principal,
        sort=sort,
        page=page,
        page_size=page_size,
    )


def _period_end_date(period: str) -> date:
    year_str, month_str = period.split("-", 1)
    year = int(year_str)
    month = int(month_str)
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, last_day)


def _open_ap_items(
    session: Session,
    *,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    as_of: date,
    q: str | None,
) -> list[dict[str, Any]]:
    if isinstance(s_scope, AllStores):
        pass
    elif not s_scope:
        return []
    if isinstance(w_scope, AllWarehouses):
        pass
    elif not w_scope:
        return []

    stmt_query = (
        select(SupplierStatement, Supplier.name)
        .join(Supplier, Supplier.id == SupplierStatement.supplier_id)
        .where(
            SupplierStatement.status == "confirmed",
            SupplierStatement.balance_amount > Decimal("0"),
        )
    )
    if q is not None and q.strip():
        needle = f"%{q.strip()}%"
        stmt_query = stmt_query.where(
            or_(
                Supplier.name.ilike(needle),
                SupplierStatement.period.ilike(needle),
                SupplierStatement.currency.ilike(needle),
                uuid_text_match(SupplierStatement.id, q),
                uuid_text_match(SupplierStatement.supplier_id, q),
            )
        )
    statement_rows = session.execute(stmt_query).all()

    allowed_suppliers_in_wh: set[UUID] | None
    if isinstance(w_scope, AllWarehouses):
        allowed_suppliers_in_wh = None
    else:
        wh_supplier_ids = session.scalars(
            select(PurchaseReceipt.supplier_id)
            .where(
                PurchaseReceipt.status == "confirmed",
                PurchaseReceipt.warehouse_id.in_(w_scope),
            )
            .distinct()
        )
        allowed_suppliers_in_wh = set(wh_supplier_ids)

    covered_supplier_periods: set[tuple[UUID, str]] = set()
    items: list[dict[str, Any]] = []
    for stmt_row, supplier_name in statement_rows:
        if (
            allowed_suppliers_in_wh is not None
            and stmt_row.supplier_id not in allowed_suppliers_in_wh
        ):
            continue
        covered_supplier_periods.add((stmt_row.supplier_id, stmt_row.period))
        doc_date = _period_end_date(stmt_row.period)
        days = max(0, (as_of - doc_date).days)
        items.append(
            {
                "id": str(stmt_row.id),
                "sourceType": "supplier_statement",
                "sourceId": str(stmt_row.id),
                "supplierId": str(stmt_row.supplier_id),
                "supplierName": supplier_name,
                "period": stmt_row.period,
                "currency": stmt_row.currency,
                "docDate": doc_date.isoformat(),
                "days": days,
                "bucket": _aging_bucket(days),
                "amount": _money(stmt_row.balance_amount, stmt_row.currency),
                "status": stmt_row.status,
            }
        )

    receipt_query = apply_warehouse_scope(
        select(PurchaseReceipt, Supplier.name)
        .join(Supplier, Supplier.id == PurchaseReceipt.supplier_id)
        .where(
            PurchaseReceipt.status == "confirmed",
            PurchaseReceipt.total_amount > Decimal("0"),
        ),
        PurchaseReceipt.warehouse_id,
        w_scope,
    )
    if q is not None and q.strip():
        needle = f"%{q.strip()}%"
        receipt_query = receipt_query.where(
            or_(
                Supplier.name.ilike(needle),
                PurchaseReceipt.currency.ilike(needle),
                uuid_text_match(PurchaseReceipt.id, q),
                uuid_text_match(PurchaseReceipt.supplier_id, q),
            )
        )
    receipt_rows = session.execute(receipt_query).all()
    for receipt, supplier_name in receipt_rows:
        doc_date = receipt.occurred_at.astimezone(UTC).date()
        period = doc_date.strftime("%Y-%m")
        if (receipt.supplier_id, period) in covered_supplier_periods:
            continue
        days = max(0, (as_of - doc_date).days)
        items.append(
            {
                "id": str(receipt.id),
                "sourceType": "purchase_receipt",
                "sourceId": str(receipt.id),
                "supplierId": str(receipt.supplier_id),
                "supplierName": supplier_name,
                "warehouseId": str(receipt.warehouse_id),
                "period": period,
                "currency": receipt.currency,
                "docDate": doc_date.isoformat(),
                "days": days,
                "bucket": _aging_bucket(days),
                "amount": _money(receipt.total_amount, receipt.currency),
                "baseAmount": _money(receipt.base_total_amount, _BASE_CURRENCY),
                "status": receipt.status,
            }
        )
    return items


def list_ap(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """GET /finance/ap 应付账款列表."""
    permission_service.require(principal, "accounts_payable:read")
    s_scope = permission_service.store_scope(principal, "PayableView")
    w_scope = permission_service.warehouse_scope(principal, "PayableView")
    as_of = datetime.now(UTC).date()
    items = _open_ap_items(session, s_scope=s_scope, w_scope=w_scope, as_of=as_of, q=q)

    selected_sort = "-docDate" if sort is None or sort == "" else sort
    descending = selected_sort.startswith("-")
    field = selected_sort[1:] if descending else selected_sort
    if field not in {"docDate", "amount", "days", "supplierName"}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "sort 只支持 docDate, amount, days, supplierName",
            status_code=422,
        )

    def _ap_sort_key(item: dict[str, Any]) -> tuple[Any, str]:
        if field == "amount":
            return (int(item["amount"]["amountMinor"]), str(item["id"]))
        if field == "days":
            return (int(item["days"]), str(item["id"]))
        if field == "supplierName":
            return (str(item["supplierName"]), str(item["id"]))
        return (str(item["docDate"]), str(item["id"]))

    items.sort(key=_ap_sort_key, reverse=descending)
    total = len(items)
    start = (page - 1) * page_size
    page_rows = [
        _serialize_amount_item(permission_service, principal, row)
        for row in items[start : start + page_size]
    ]
    return {"items": page_rows, "page": page, "pageSize": page_size, "total": total}


def read_ap_aging(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """GET /finance/ap/aging 应付账龄分析."""
    permission_service.require(principal, "accounts_payable:read")
    s_scope = permission_service.store_scope(principal, "PayableView")
    w_scope = permission_service.warehouse_scope(principal, "PayableView")
    as_of = datetime.now(UTC).date()
    items = _open_ap_items(session, s_scope=s_scope, w_scope=w_scope, as_of=as_of, q=q)
    return _summarize_aging(
        items,
        permission_service=permission_service,
        principal=principal,
        sort=sort,
        page=page,
        page_size=page_size,
    )


def _apply_optional_store_scope(statement: Any, column: Any, scope: StoreScope) -> Any:
    if isinstance(scope, AllStores):
        return statement
    if not scope:
        return statement.where(false())
    return statement.where(column.in_(scope))


def list_cash_transactions(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """GET /finance/cash 资金流水分页列表."""
    permission_service.require(principal, "payment_entry:read")
    scope = permission_service.store_scope(principal, "CashTransaction")
    stmt = _apply_optional_store_scope(select(CashTransaction), CashTransaction.store_id, scope)

    if q is not None and q.strip():
        needle = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(CashTransaction.id, q),
                CashTransaction.counterparty.ilike(needle),
                CashTransaction.reference_no.ilike(needle),
                CashTransaction.account_id.ilike(needle),
                CashTransaction.currency.ilike(needle),
                CashTransaction.status.ilike(needle),
            )
        )

    selected_sort = "-valueDate" if sort is None or sort == "" else sort
    descending = selected_sort.startswith("-")
    field = selected_sort[1:] if descending else selected_sort
    sort_cols: dict[str, Any] = {
        "valueDate": CashTransaction.value_date,
        "amount": CashTransaction.amount,
        "status": CashTransaction.status,
        "counterparty": CashTransaction.counterparty,
        "createdAt": CashTransaction.created_at,
    }
    if field not in sort_cols:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "sort 只支持 valueDate, amount, status, counterparty, createdAt",
            status_code=422,
        )
    col = sort_cols[field]
    ordering = (
        col.desc() if descending else col.asc(),
        CashTransaction.id.desc() if descending else CashTransaction.id.asc(),
    )

    total_scalar = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        record: dict[str, Any] = {
            "id": str(row.id),
            "txnId": str(row.id),
            "storeId": None if row.store_id is None else str(row.store_id),
            "accountId": row.account_id,
            "currency": row.currency,
            "amount": _money(row.amount, row.currency),
            "baseAmount": _money(row.base_amount, _BASE_CURRENCY),
            "valueDate": row.value_date.isoformat(),
            "counterparty": row.counterparty,
            "referenceNo": row.reference_no,
            "status": row.status,
            "matchedRef": None if row.matched_ref is None else str(row.matched_ref),
            "version": int(row.version),
            "createdAt": row.created_at.astimezone(UTC).isoformat(),
            "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
            "provenance": row.provenance_json,
        }
        items.append(_serialize_amount_item(permission_service, principal, record))
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def _find_subset_exact_minor(
    candidates: Sequence[CashTransaction],
    target_minor: int,
) -> list[CashTransaction] | None:
    """在最多 20 笔窗口流水中寻找原币合计精确等于 target_minor 的多笔组合(>=2 笔)."""
    pool = list(candidates[:20])
    if len(pool) < 2:
        return None
    amounts = [to_amount_minor(c.amount) for c in pool]
    if sum(amounts) == target_minor:
        return pool
    n = len(pool)

    def _dfs(idx: int, picked: list[int], acc: int) -> list[int] | None:
        if len(picked) >= 2 and acc == target_minor:
            return list(picked)
        if idx >= n:
            return None
        picked.append(idx)
        res = _dfs(idx + 1, picked, acc + amounts[idx])
        if res is not None:
            return res
        picked.pop()
        return _dfs(idx + 1, picked, acc)

    found = _dfs(0, [], 0)
    if found is not None:
        return [pool[i] for i in found]
    return None


def _match_clearing_candidates(
    session: Session,
    *,
    scope: StoreScope,
) -> list[dict[str, Any]]:
    """按 07 B-5.5 确定性规则 1 -> 2 -> 3 -> 4 生成核销候选与已有 Clearing 列表."""
    clearing_rows = list(
        session.scalars(
            _apply_optional_store_scope(select(Clearing), Clearing.store_id, scope).order_by(
                Clearing.created_at.desc(), Clearing.id.asc()
            )
        )
    )
    reserved_settlement_ids: set[UUID] = set()
    reserved_cash_ids: set[UUID] = set()
    results: list[dict[str, Any]] = []

    for clr in clearing_rows:
        if clr.settlement_id is not None and clr.status in {
            "draft",
            "pending",
            "approved",
            "posted",
        }:
            reserved_settlement_ids.add(clr.settlement_id)
        if clr.cash_txn_id is not None and clr.status in {"draft", "pending", "approved", "posted"}:
            reserved_cash_ids.add(clr.cash_txn_id)
        if type(clr.items_json) is list and clr.status in {
            "draft",
            "pending",
            "approved",
            "posted",
        }:
            for item in clr.items_json:
                if isinstance(item, Mapping) and "cashTxnId" in item:
                    reserved_cash_ids.add(UUID(str(item["cashTxnId"])))
        cash_ids = (
            [str(clr.cash_txn_id)]
            if clr.cash_txn_id is not None
            else (
                [
                    str(item["cashTxnId"])
                    for item in clr.items_json
                    if isinstance(item, Mapping) and "cashTxnId" in item
                ]
                if type(clr.items_json) is list
                else []
            )
        )
        results.append(
            {
                "id": str(clr.id),
                "clearingId": str(clr.id),
                "kind": "clearing",
                "storeId": None if clr.store_id is None else str(clr.store_id),
                "settlementId": None if clr.settlement_id is None else str(clr.settlement_id),
                "cashTxnIds": cash_ids,
                "currency": clr.currency,
                "amount": _money(clr.amount, clr.currency),
                "payoutTotal": _money(clr.amount, clr.currency),
                "bankCharge": _money(clr.bank_charge, _BASE_CURRENCY),
                "fxDiff": _money(clr.fx_diff, _BASE_CURRENCY),
                "difference": _money(Decimal("0"), clr.currency),
                "ruleId": clr.rule_id,
                "queueStatus": clr.queue_status,
                "status": clr.status,
                "voucherId": None if clr.voucher_id is None else str(clr.voucher_id),
                "version": int(clr.version),
                "createdAt": clr.created_at.astimezone(UTC).isoformat(),
            }
        )

    settlements = list(
        session.scalars(
            apply_store_scope(select(Settlement), Settlement.store_id, scope).order_by(
                Settlement.period_end.asc(), Settlement.id.asc()
            )
        )
    )
    unmatched_cash = list(
        session.scalars(
            _apply_optional_store_scope(select(CashTransaction), CashTransaction.store_id, scope)
            .where(
                CashTransaction.status != "matched",
                CashTransaction.matched_ref.is_(None),
            )
            .order_by(CashTransaction.value_date.asc(), CashTransaction.id.asc())
        )
    )

    pending_settlements = [s for s in settlements if s.id not in reserved_settlement_ids]
    matched_settlement_ids: set[UUID] = set()

    def _append_candidate(
        settle: Settlement,
        *,
        cash_txn_ids: list[str],
        payout_total: Decimal,
        difference: Decimal,
        rule_id: str,
        queue_status: str,
    ) -> None:
        results.append(
            {
                "id": f"cand:{settle.id}",
                "clearingId": None,
                "kind": "candidate",
                "storeId": str(settle.store_id),
                "settlementId": str(settle.id),
                "externalId": settle.external_id,
                "cashTxnIds": cash_txn_ids,
                "currency": settle.currency,
                "amount": _money(settle.total, settle.currency),
                "arAmount": _money(settle.total, settle.currency),
                "payoutTotal": _money(payout_total, settle.currency),
                "difference": _money(difference, settle.currency),
                "ruleId": rule_id,
                "queueStatus": queue_status,
                "status": "candidate",
                "voucherId": None,
                "version": 0,
                "createdAt": settle.period_end.astimezone(UTC).isoformat(),
            }
        )

    # 规则 1: 外部单号 + 原币相等
    for settle in pending_settlements:
        target_minor = to_amount_minor(settle.total)
        rule1 = next(
            (
                c
                for c in unmatched_cash
                if c.id not in reserved_cash_ids
                and c.currency == settle.currency
                and (c.store_id is None or c.store_id == settle.store_id)
                and c.reference_no is not None
                and (c.reference_no == settle.external_id or settle.external_id in c.reference_no)
                and to_amount_minor(c.amount) == target_minor
            ),
            None,
        )
        if rule1 is not None:
            reserved_cash_ids.add(rule1.id)
            matched_settlement_ids.add(settle.id)
            _append_candidate(
                settle,
                cash_txn_ids=[str(rule1.id)],
                payout_total=rule1.amount,
                difference=Decimal("0"),
                rule_id="rule_1_external_id",
                queue_status="auto",
            )

    # 规则 2: 同店 15 天窗口 + 原币相等
    for settle in pending_settlements:
        if settle.id in matched_settlement_ids:
            continue
        target_minor = to_amount_minor(settle.total)
        end_date = settle.period_end.astimezone(UTC).date()
        window_end = end_date + timedelta(days=_CLEARING_WINDOW_DAYS)
        rule2 = next(
            (
                c
                for c in unmatched_cash
                if c.id not in reserved_cash_ids
                and c.store_id == settle.store_id
                and c.currency == settle.currency
                and end_date <= c.value_date <= window_end
                and to_amount_minor(c.amount) == target_minor
            ),
            None,
        )
        if rule2 is not None:
            reserved_cash_ids.add(rule2.id)
            matched_settlement_ids.add(settle.id)
            _append_candidate(
                settle,
                cash_txn_ids=[str(rule2.id)],
                payout_total=rule2.amount,
                difference=Decimal("0"),
                rule_id="rule_2_store_window",
                queue_status="auto",
            )

    # 规则 3: 同店窗口内多笔 CashTransaction 原币合计 == 结算净额
    for settle in pending_settlements:
        if settle.id in matched_settlement_ids:
            continue
        target_minor = to_amount_minor(settle.total)
        end_date = settle.period_end.astimezone(UTC).date()
        window_end = end_date + timedelta(days=_CLEARING_WINDOW_DAYS)
        window_same_store = [
            c
            for c in unmatched_cash
            if c.id not in reserved_cash_ids
            and c.store_id == settle.store_id
            and c.currency == settle.currency
            and end_date <= c.value_date <= window_end
        ]
        rule3 = _find_subset_exact_minor(window_same_store, target_minor)
        if rule3 is not None:
            for c in rule3:
                reserved_cash_ids.add(c.id)
            matched_settlement_ids.add(settle.id)
            payout_sum = sum((c.amount for c in rule3), Decimal("0"))
            _append_candidate(
                settle,
                cash_txn_ids=[str(c.id) for c in rule3],
                payout_total=payout_sum,
                difference=Decimal("0"),
                rule_id="rule_3_one_to_many",
                queue_status="auto",
            )

    # 规则 4: 差额哪怕 0.01 或无匹配 -> manual 人工队列
    for settle in pending_settlements:
        if settle.id in matched_settlement_ids:
            continue
        end_date = settle.period_end.astimezone(UTC).date()
        window_end = end_date + timedelta(days=_CLEARING_WINDOW_DAYS)
        available = [c for c in unmatched_cash if c.id not in reserved_cash_ids]
        near_cash = next(
            (
                c
                for c in available
                if c.currency == settle.currency
                and (c.store_id is None or c.store_id == settle.store_id)
                and c.reference_no is not None
                and (c.reference_no == settle.external_id or settle.external_id in c.reference_no)
            ),
            None,
        )
        if near_cash is None:
            near_cash = next(
                (
                    c
                    for c in available
                    if c.currency == settle.currency
                    and c.store_id == settle.store_id
                    and end_date <= c.value_date <= window_end
                ),
                None,
            )
        payout_amt = Decimal("0") if near_cash is None else near_cash.amount
        diff_amt = settle.total - payout_amt
        _append_candidate(
            settle,
            cash_txn_ids=[] if near_cash is None else [str(near_cash.id)],
            payout_total=payout_amt,
            difference=diff_amt,
            rule_id="rule_4_manual",
            queue_status="manual",
        )

    return results


def list_clearing_candidates(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """GET /finance/clearing 核销候选与已有核销单分页列表."""
    permission_service.require(principal, "payment_entry:read")
    scope = permission_service.store_scope(principal, "Clearing")
    items = _match_clearing_candidates(session, scope=scope)

    if q is not None and q.strip():
        needle = q.strip().casefold()
        compact = needle.replace("-", "")
        filtered: list[dict[str, Any]] = []
        for row in items:
            haystack = [
                str(row["id"]),
                "" if row["clearingId"] is None else str(row["clearingId"]),
                "" if row["settlementId"] is None else str(row["settlementId"]),
                "" if "externalId" not in row else str(row["externalId"]),
                "" if row["ruleId"] is None else str(row["ruleId"]),
                str(row["queueStatus"]),
                str(row["status"]),
                str(row["currency"]),
            ]
            if any(
                needle in val.casefold() or compact in val.replace("-", "").casefold()
                for val in haystack
                if val
            ):
                filtered.append(row)
        items = filtered

    selected_sort = "-createdAt" if sort is None or sort == "" else sort
    descending = selected_sort.startswith("-")
    field = selected_sort[1:] if descending else selected_sort
    if field not in {"createdAt", "amount", "queueStatus", "status"}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "sort 只支持 createdAt, amount, queueStatus, status",
            status_code=422,
        )

    def _clr_sort_key(item: dict[str, Any]) -> tuple[Any, str]:
        if field == "amount":
            return (int(item["amount"]["amountMinor"]), str(item["id"]))
        if field == "queueStatus":
            return (str(item["queueStatus"]), str(item["id"]))
        if field == "status":
            return (str(item["status"]), str(item["id"]))
        return (str(item["createdAt"]), str(item["id"]))

    items.sort(key=_clr_sort_key, reverse=descending)
    total = len(items)
    start = (page - 1) * page_size
    page_rows = [
        _serialize_amount_item(permission_service, principal, row)
        for row in items[start : start + page_size]
    ]
    return {"items": page_rows, "page": page, "pageSize": page_size, "total": total}


def _has_pending_clearing_approval(
    session: Session,
    *,
    clearing_id: UUID,
    settlement_id: UUID,
) -> bool:
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "Clearing",
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    for app in approvals:
        if app.target_id == str(clearing_id):
            return True
        res = app.resolution
        if isinstance(res, Mapping) and "effect" in res:
            eff = res["effect"]
            if (
                isinstance(eff, Mapping)
                and "payload" in eff
                and isinstance(eff["payload"], Mapping)
                and "settlementId" in eff["payload"]
                and eff["payload"]["settlementId"] == str(settlement_id)
            ):
                return True
    return False


def _book_receivable_cny(session: Session, settlement: Settlement) -> Decimal:
    """获取结算凭证留下的 platform_receivable 本位币余额, 若未先清分生单则按结算日汇率折算."""
    if settlement.voucher_id is not None:
        lines = list(
            session.scalars(
                select(VoucherLine).where(
                    VoucherLine.voucher_id == settlement.voucher_id,
                    VoucherLine.account_key == "platform_receivable",
                )
            )
        )
        if lines:
            return sum((line.debit - line.credit for line in lines), Decimal("0"))
    rate_date = settlement.period_end.astimezone(UTC).date()
    rate_info = _resolve_fx_rate(session, currency=settlement.currency, rate_date=rate_date)
    if rate_info is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "缺少结算日有效汇率, 无法确定账面应收本位币",
            details={"currency": settlement.currency, "rateDate": rate_date.isoformat()},
            status_code=422,
        )
    return _round_half_up_4(settlement.total * rate_info[0])


def _cash_received_cny(session: Session, cash_txns: Sequence[CashTransaction]) -> Decimal:
    """按打款到账日汇率计算实收本位币(无当日汇率时采用流水已落地 base_amount)."""
    total_cny = Decimal("0")
    for cash in cash_txns:
        if cash.currency == _BASE_CURRENCY:
            total_cny += cash.amount
            continue
        rate_info = _resolve_fx_rate(session, currency=cash.currency, rate_date=cash.value_date)
        if rate_info is not None:
            total_cny += _round_half_up_4(cash.amount * rate_info[0])
        elif cash.base_amount != Decimal("0"):
            total_cny += cash.base_amount
        else:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "缺少打款到账日有效汇率",
                details={"currency": cash.currency, "valueDate": cash.value_date.isoformat()},
                status_code=422,
            )
    return total_cny


def _resolve_clearing_target(
    session: Session,
    *,
    scope: StoreScope,
    payload: ClearingSubmitInput,
) -> tuple[
    UUID,
    Clearing | None,
    Settlement,
    list[CashTransaction],
    Decimal,
    str,
    str,
]:
    """解析核销目标: 支持 clearingId / settlementId+cashTxnIds / 唯一草稿."""
    existing_clearing: Clearing | None
    existing_clearing = None
    if payload.clearing_id is not None:
        existing_clearing = session.scalar(
            lock_for_update(session, select(Clearing).where(Clearing.id == payload.clearing_id))
        )
        if existing_clearing is None:
            raise not_found(message="核销单不存在")
        if existing_clearing.store_id is None:
            if not isinstance(scope, AllStores):
                raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        elif not store_contains(scope, existing_clearing.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        if existing_clearing.status != "draft":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"核销单当前状态 {existing_clearing.status} 不允许提交",
                status_code=409,
            )
        clearing_id = existing_clearing.id
        settlement_id = existing_clearing.settlement_id
        if settlement_id is None:
            raise APIError(ErrorCode.VALIDATION_FAILED, "核销单缺少关联结算单", status_code=422)
        settlement = session.scalar(
            lock_for_update(session, select(Settlement).where(Settlement.id == settlement_id))
        )
        if settlement is None:
            raise not_found(message="关联结算单不存在")
    elif payload.settlement_id is not None:
        settlement = session.scalar(
            lock_for_update(
                session, select(Settlement).where(Settlement.id == payload.settlement_id)
            )
        )
        if settlement is None:
            raise not_found(message="结算单不存在")
        if not store_contains(scope, settlement.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        clearing_id = uuid4()
    else:
        drafts = list(
            session.scalars(
                _apply_optional_store_scope(select(Clearing), Clearing.store_id, scope).where(
                    Clearing.status == "draft"
                )
            )
        )
        if len(drafts) != 1:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "未指定核销对象且不存在唯一待提交草稿, 请传入 clearingId 或 settlementId",
                details={"draftCount": len(drafts)},
                status_code=422,
            )
        existing_clearing = drafts[0]
        if existing_clearing.settlement_id is None:
            raise APIError(ErrorCode.VALIDATION_FAILED, "核销单缺少关联结算单", status_code=422)
        clearing_id = existing_clearing.id
        settlement = session.scalar(
            lock_for_update(
                session, select(Settlement).where(Settlement.id == existing_clearing.settlement_id)
            )
        )
        if settlement is None:
            raise not_found(message="关联结算单不存在")

    posted_for_settle = session.scalar(
        select(Clearing.id).where(
            Clearing.settlement_id == settlement.id,
            Clearing.status == "posted",
        )
    )
    if posted_for_settle is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "该结算单已完成核销过账",
            status_code=409,
        )

    if _has_pending_clearing_approval(
        session, clearing_id=clearing_id, settlement_id=settlement.id
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的核销提交请求",
            status_code=409,
        )

    requested_cash_ids: list[UUID] = []
    if payload.cash_txn_ids is not None:
        requested_cash_ids.extend(payload.cash_txn_ids)
    if payload.cash_txn_id is not None and payload.cash_txn_id not in requested_cash_ids:
        requested_cash_ids.append(payload.cash_txn_id)
    if not requested_cash_ids and existing_clearing is not None:
        if existing_clearing.cash_txn_id is not None:
            requested_cash_ids.append(existing_clearing.cash_txn_id)
        if type(existing_clearing.items_json) is list:
            for item in existing_clearing.items_json:
                if isinstance(item, Mapping) and "cashTxnId" in item:
                    cid = UUID(str(item["cashTxnId"]))
                    if cid not in requested_cash_ids:
                        requested_cash_ids.append(cid)

    if not requested_cash_ids:
        candidates = _match_clearing_candidates(session, scope=scope)
        auto_match = next(
            (
                c
                for c in candidates
                if c["kind"] == "candidate"
                and c["settlementId"] == str(settlement.id)
                and c["queueStatus"] == "auto"
            ),
            None,
        )
        if auto_match is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "未找到可自动匹配的资金流水, 请显式传入 cashTxnIds 或先建人工核销草稿",
                status_code=422,
            )
        requested_cash_ids = [UUID(cid) for cid in auto_match["cashTxnIds"]]
        rule_id = str(auto_match["ruleId"])
        queue_status = "auto"
    else:
        rule_id = (
            existing_clearing.rule_id
            if existing_clearing is not None and existing_clearing.rule_id is not None
            else ("rule_3_one_to_many" if len(requested_cash_ids) > 1 else "rule_manual")
        )
        queue_status = existing_clearing.queue_status if existing_clearing is not None else "manual"

    cash_txns: list[CashTransaction] = []
    for cid in requested_cash_ids:
        cash = session.scalar(
            lock_for_update(session, select(CashTransaction).where(CashTransaction.id == cid))
        )
        if cash is None:
            raise not_found(message="资金流水不存在")
        if cash.store_id is None:
            if not isinstance(scope, AllStores):
                raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        elif not store_contains(scope, cash.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        if cash.store_id is not None and cash.store_id != settlement.store_id:
            raise APIError(
                ErrorCode.VALIDATION_FAILED, "资金流水与结算单店铺不一致", status_code=422
            )
        if cash.currency != settlement.currency:
            raise APIError(
                ErrorCode.VALIDATION_FAILED, "资金流水与结算单币种不一致", status_code=422
            )
        if cash.status == "matched" or cash.matched_ref is not None:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "资金流水已被核销匹配",
                details={"cashTxnId": str(cash.id)},
                status_code=409,
            )
        cash_txns.append(cash)

    payout_fc = sum((c.amount for c in cash_txns), Decimal("0"))
    bank_charge_cny = (
        Decimal(payload.bank_charge_minor).scaleb(-4)
        if payload.bank_charge_minor is not None
        else (existing_clearing.bank_charge if existing_clearing is not None else Decimal("0"))
    )
    if (
        payout_fc != settlement.total
        and bank_charge_cny == Decimal("0")
        and (existing_clearing is None or existing_clearing.queue_status != "manual")
    ):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "打款原币金额与结算净额存在差异, 必须进入人工队列或填写银行手续费",
            details={
                "settlementTotal": str(settlement.total),
                "payoutTotal": str(payout_fc),
            },
            status_code=422,
        )

    return (
        clearing_id,
        existing_clearing,
        settlement,
        cash_txns,
        bank_charge_cny,
        rule_id,
        queue_status,
    )


def _execute_clearing_submit(
    session: Session,
    *,
    principal: Principal,
    clearing_id: UUID,
    existing_clearing: Clearing | None,
    settlement: Settlement,
    cash_txns: Sequence[CashTransaction],
    bank_charge_cny: Decimal,
    rule_id: str,
    queue_status: str,
) -> dict[str, Any]:
    accounts = resolve_posting_accounts(allow_placeholder=False)
    payout_fc = sum((c.amount for c in cash_txns), Decimal("0"))
    receivable_cny = _book_receivable_cny(session, settlement)
    bank_deposit_cny = _cash_received_cny(session, cash_txns)
    fx_diff_cny = receivable_cny - bank_deposit_cny - bank_charge_cny

    if (
        receivable_cny == Decimal("0")
        and bank_deposit_cny == Decimal("0")
        and bank_charge_cny == Decimal("0")
    ):
        raise APIError(ErrorCode.VALIDATION_FAILED, "核销金额不能为零", status_code=422)

    lines: list[VoucherLineDraft] = []
    line_no = 1
    source_ref = str(clearing_id)

    if bank_deposit_cny != Decimal("0"):
        bank_acc = accounts["bank_deposit"]
        lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=bank_acc.key,
                account_code=bank_acc.code,
                account_name=bank_acc.name,
                debit=bank_deposit_cny if bank_deposit_cny > 0 else Decimal("0"),
                credit=abs(bank_deposit_cny) if bank_deposit_cny < 0 else Decimal("0"),
                summary=f"收款核销 {settlement.external_id} 银行实收",
                source_ref=source_ref,
            )
        )
        line_no += 1

    if bank_charge_cny != Decimal("0"):
        charge_acc = accounts["bank_charge"]
        lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=charge_acc.key,
                account_code=charge_acc.code,
                account_name=charge_acc.name,
                debit=bank_charge_cny if bank_charge_cny > 0 else Decimal("0"),
                credit=abs(bank_charge_cny) if bank_charge_cny < 0 else Decimal("0"),
                summary=f"收款核销 {settlement.external_id} 银行手续费",
                source_ref=source_ref,
            )
        )
        line_no += 1

    if fx_diff_cny != Decimal("0"):
        fx_acc = accounts["fx_diff"]
        lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=fx_acc.key,
                account_code=fx_acc.code,
                account_name=fx_acc.name,
                debit=fx_diff_cny if fx_diff_cny > 0 else Decimal("0"),
                credit=abs(fx_diff_cny) if fx_diff_cny < 0 else Decimal("0"),
                summary=f"收款核销 {settlement.external_id} 已实现汇兑损益",
                source_ref=source_ref,
            )
        )
        line_no += 1

    if receivable_cny != Decimal("0"):
        recv_acc = accounts["platform_receivable"]
        lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=recv_acc.key,
                account_code=recv_acc.code,
                account_name=recv_acc.name,
                debit=abs(receivable_cny) if receivable_cny < 0 else Decimal("0"),
                credit=receivable_cny if receivable_cny > 0 else Decimal("0"),
                summary=f"收款核销 {settlement.external_id} 冲减平台应收",
                source_ref=source_ref,
            )
        )

    latest_value_date = max(c.value_date for c in cash_txns)
    period = latest_value_date.strftime("%Y-%m")
    if principal.user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

    voucher = create_balanced_voucher_draft(
        session,
        store_id=settlement.store_id,
        period=period,
        source_type="clearing",
        source_id=str(clearing_id),
        currency=_BASE_CURRENCY,
        origin="agent" if principal.is_agent else "human",
        created_by=str(principal.user_id),
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=lines,
        allow_closed_period=False,
        provenance_json={
            "clearingId": str(clearing_id),
            "settlementId": str(settlement.id),
            "cashTxnIds": [str(c.id) for c in cash_txns],
            "ruleId": rule_id,
        },
    )

    approval = session.scalar(
        select(Approval)
        .where(
            Approval.target_type == "Clearing",
            Approval.target_id == str(clearing_id),
            Approval.state.in_(_POSTED_APPROVAL_STATES),
        )
        .order_by(Approval.requested_at.desc(), Approval.id.desc())
    )
    posted_voucher = post_approved_voucher(
        session,
        voucher_id=voucher.id,
        approval=approval,
        allow_closed_period=False,
    )

    now = datetime.now(UTC)
    items_payload = [{"cashTxnId": str(c.id), "amount": str(c.amount)} for c in cash_txns]
    if existing_clearing is None:
        before: dict[str, Any] | None
        before = None
        clearing_row = Clearing(
            id=clearing_id,
            store_id=settlement.store_id,
            settlement_id=settlement.id,
            cash_txn_id=cash_txns[0].id,
            currency=settlement.currency,
            amount=payout_fc,
            bank_charge=bank_charge_cny,
            fx_diff=fx_diff_cny,
            rule_id=rule_id,
            queue_status=queue_status,
            status="posted",
            items_json=items_payload,
            voucher_id=posted_voucher.id,
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            provenance_json={
                "actionId": "Clearing.submit",
                "actorType": "agent" if principal.is_agent else "human",
                "actorId": str(principal.user_id),
                "onBehalfOf": None
                if principal.on_behalf_of is None
                else str(principal.on_behalf_of),
            },
        )
        session.add(clearing_row)
    else:
        before = {
            "id": str(existing_clearing.id),
            "status": existing_clearing.status,
            "voucherId": (
                None if existing_clearing.voucher_id is None else str(existing_clearing.voucher_id)
            ),
            "version": int(existing_clearing.version),
        }
        existing_clearing.cash_txn_id = cash_txns[0].id
        existing_clearing.amount = payout_fc
        existing_clearing.bank_charge = bank_charge_cny
        existing_clearing.fx_diff = fx_diff_cny
        existing_clearing.rule_id = rule_id
        existing_clearing.queue_status = queue_status
        existing_clearing.status = "posted"
        existing_clearing.items_json = items_payload
        flag_modified(existing_clearing, "items_json")
        existing_clearing.voucher_id = posted_voucher.id
        existing_clearing.version = int(existing_clearing.version) + 1
        existing_clearing.updated_at = now
        clearing_row = existing_clearing

    for cash in cash_txns:
        cash.status = "matched"
        cash.matched_ref = clearing_row.id
        cash.version = int(cash.version) + 1
        cash.updated_at = now

    session.flush()
    after = {
        "id": str(clearing_row.id),
        "status": clearing_row.status,
        "voucherId": str(posted_voucher.id),
        "version": int(clearing_row.version),
    }
    return {
        "id": str(clearing_row.id),
        "clearingId": str(clearing_row.id),
        "settlementId": str(settlement.id),
        "cashTxnIds": [str(c.id) for c in cash_txns],
        "voucherId": str(posted_voucher.id),
        "voucherNo": posted_voucher.voucher_no,
        "voucherState": posted_voucher.state,
        "status": clearing_row.status,
        "amount": _money(clearing_row.amount, clearing_row.currency),
        "bankCharge": _money(clearing_row.bank_charge, _BASE_CURRENCY),
        "fxDiff": _money(clearing_row.fx_diff, _BASE_CURRENCY),
        "applied": True,
        **action_audit(before=before, after=after),
    }


def clearing_version(session: Session, entity_id: str) -> int:
    row = session.get(Clearing, UUID(entity_id))
    if row is not None:
        return int(row.version)
    value = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == "Clearing",
            EntityVersion.entity_id == entity_id,
        )
    )
    if value is None:
        return 0
    return int(value)


def apply_clearing_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    permission_service.require(principal, "approval:create")
    scope = permission_service.store_scope(principal, "Clearing")
    payload = ClearingSubmitInput.model_validate(effect["payload"])
    clearing_id = UUID(effect["entityId"])
    existing_clearing = session.scalar(
        lock_for_update(session, select(Clearing).where(Clearing.id == clearing_id))
    )
    effective_payload = (
        ClearingSubmitInput(
            clearingId=clearing_id,
            settlementId=payload.settlement_id,
            cashTxnId=payload.cash_txn_id,
            cashTxnIds=payload.cash_txn_ids,
            bankChargeMinor=payload.bank_charge_minor,
            comment=payload.comment,
            reason=payload.reason,
            expectedVersion=payload.expected_version,
        )
        if existing_clearing is not None and payload.clearing_id is None
        else payload
    )
    (
        _resolved_id,
        locked_clearing,
        settlement,
        cash_txns,
        bank_charge_cny,
        rule_id,
        queue_status,
    ) = _resolve_clearing_target(session, scope=scope, payload=effective_payload)
    return _execute_clearing_submit(
        session,
        principal=principal,
        clearing_id=clearing_id,
        existing_clearing=existing_clearing if existing_clearing is not None else locked_clearing,
        settlement=settlement,
        cash_txns=cash_txns,
        bank_charge_cny=bank_charge_cny,
        rule_id=rule_id,
        queue_status=queue_status,
    )


def submit_clearing(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    payload: ClearingSubmitInput,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """POST /finance/clearing/submit 核销提交审批与过账."""
    permission_service.require(principal, "approval:create")
    scope = permission_service.store_scope(principal, "Clearing")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key is not None and not principal.is_agent:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Clearing.submit",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    (
        clearing_id,
        existing_clearing,
        settlement,
        cash_txns,
        bank_charge_cny,
        rule_id,
        queue_status,
    ) = _resolve_clearing_target(session, scope=scope, payload=payload)

    if existing_clearing is not None:
        existing_ver = session.scalar(
            select(EntityVersion.id).where(
                EntityVersion.entity_type == "Clearing",
                EntityVersion.entity_id == str(existing_clearing.id),
            )
        )
        if existing_ver is None:
            session.add(
                EntityVersion(
                    id=uuid4(),
                    entity_type="Clearing",
                    entity_id=str(existing_clearing.id),
                    version=int(existing_clearing.version),
                    changed_at=existing_clearing.created_at,
                    actor_type="human",
                    actor_id=existing_clearing.created_by,
                    on_behalf_of=None,
                    delegation_id=None,
                    run_id=None,
                    is_subagent=False,
                    channel="system",
                    action_id="Clearing.create",
                    before_json=None,
                    after_json={
                        "id": str(existing_clearing.id),
                        "status": existing_clearing.status,
                    },
                    diff_json=None,
                    audit_log_id=None,
                )
            )
            session.flush()

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="approval:create",
        risk_tier=RiskTier.HIGH,
        action="Clearing.submit",
        entity="Clearing",
        entity_id=clearing_id,
        payload=payload_data,
        expected_version=payload.expected_version,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=lambda: _execute_clearing_submit(
            session,
            principal=principal,
            clearing_id=clearing_id,
            existing_clearing=existing_clearing,
            settlement=settlement,
            cash_txns=cash_txns,
            bank_charge_cny=bank_charge_cny,
            rule_id=rule_id,
            queue_status=queue_status,
        ),
    )
    return cast(dict[str, Any], result)


register_effect("Clearing.submit", apply_clearing_submit, clearing_version)

__all__ = [
    "ALLOWED_ISSUE_TAGS",
    "ClearingSubmitInput",
    "IssueTagInput",
    "SettlementSplitDraftInput",
    "draft_settlement_split_voucher",
    "list_ap",
    "list_ar",
    "list_cash_transactions",
    "list_clearing_candidates",
    "read_ap_aging",
    "read_ar_aging",
    "read_settlement_split",
    "submit_clearing",
    "tag_recon_issue",
]
