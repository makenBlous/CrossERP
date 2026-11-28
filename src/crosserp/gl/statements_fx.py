"""总账查询、试算平衡、三大报表与期末未实现汇兑重估领域服务."""

from __future__ import annotations

import calendar
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError
from sqlalchemy import String, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    Approval,
    EntityVersion,
    FxRateDaily,
    FxRevaluation,
    ProfitSnapshot,
    Voucher,
    VoucherLine,
)
from crosserp.iam.scope import AllStores, StoreScope, apply_store_scope
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    resolve_posting_accounts,
)
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_SCALE_QUANTUM = Decimal("0.0001")
_SCALE_DIVISOR = Decimal(10000)
_ALLOWED_STATEMENT_KINDS = frozenset({"income", "balance", "cashflow"})
_CLOSING_SOURCE_TYPES = frozenset({"period_closing", "closing", "profit_closing"})
_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")

# 07 A-5.3 / B-5.7: 仅对货币性外币余额重估, 明确排除存货科目.
_MONETARY_ASSET_KEYS = frozenset({"platform_receivable", "platform_reserve", "bank_deposit"})
_MONETARY_LIABILITY_KEYS = frozenset({"ap"})
_MONETARY_ACCOUNT_KEYS = _MONETARY_ASSET_KEYS | _MONETARY_LIABILITY_KEYS
_EXCLUDED_NON_MONETARY_KEYS = frozenset({"inventory", "inventory_in_transit"})

_SENSITIVE_GL_FIELDS = {
    "debit": "sku.cost:read",
    "credit": "sku.cost:read",
    "runningBalance": "sku.cost:read",
}
_SENSITIVE_TB_FIELDS = {
    "opening": "sku.cost:read",
    "debit": "sku.cost:read",
    "credit": "sku.cost:read",
    "closing": "sku.cost:read",
}
_SENSITIVE_TB_SUMMARY_FIELDS = {
    "totalDebit": "sku.cost:read",
    "totalCredit": "sku.cost:read",
}

_GL_SORT_FIELDS = frozenset(
    {"period", "voucherNo", "accountKey", "accountCode", "debit", "credit", "lineNo"}
)
_TB_SORT_FIELDS = frozenset(
    {"accountKey", "accountCode", "accountName", "opening", "debit", "credit", "closing"}
)
_FX_SORT_COLUMNS: dict[str, Any] = {
    "id": FxRevaluation.id,
    "period": FxRevaluation.period,
    "currency": FxRevaluation.currency,
    "status": FxRevaluation.status,
    "diffCny": FxRevaluation.diff_cny,
    "revaluedCny": FxRevaluation.revalued_cny,
    "createdAt": FxRevaluation.created_at,
    "updatedAt": FxRevaluation.updated_at,
}


class FxRevaluationDraftInput(CamelModel):
    """生成未实现汇兑损益凭证草稿请求模型 (对应 OpenAPI ActionInput, extra='forbid')."""

    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class _FxBalanceEntryModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    account_key: StrictStr = Field(alias="accountKey")
    balance_fc: StrictStr | None = Field(default=None, alias="balanceFc")
    balance_fc_minor: StrictInt | None = Field(default=None, alias="balanceFcMinor")
    base_cny: StrictStr | None = Field(default=None, alias="baseCny")
    base_cny_minor: StrictInt | None = Field(default=None, alias="baseCnyMinor")


def _money(amount: Decimal, currency: str) -> dict[str, Any]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _validate_period(period: str | None) -> str | None:
    if period is not None:
        if _PERIOD_RE.fullmatch(period) is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "period 必须是 YYYY-MM",
                details={"period": period},
                status_code=422,
            )
        return period
    return None


def _parse_uuid_or_404(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_filter_uuid(raw_id: str | None) -> tuple[bool, UUID | None]:
    if raw_id is None or raw_id == "":
        return True, None
    try:
        return True, UUID(raw_id)
    except ValueError:
        return False, None


def _escape_like(value: str) -> str:
    escaped = value.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


def _scope_empty(scope: StoreScope) -> bool:
    return not isinstance(scope, AllStores) and len(scope) == 0


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _page_dict(
    items: list[dict[str, Any]], *, page: int, page_size: int, total: int
) -> dict[str, Any]:
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def _sort_spec(sort: str | None, allowed: frozenset[str], default_field: str) -> tuple[str, bool]:
    if sort is None or sort == "":
        return default_field, False
    descending = sort.startswith("-")
    field = sort[1:] if descending else sort
    if field not in allowed:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"sort 字段无效, 仅支持 {', '.join(sorted(allowed))}",
            status_code=422,
        )
    return field, descending


def list_gl_entries(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    period: str | None,
    voucher_id: str | None,
    account_key: str | None,
) -> dict[str, Any]:
    """查询已过账总账/明细账分录及逐笔余额 (排除 draft/pending/rejected/reversed/void)."""
    permission_service.require(principal, "report:read")
    scope = permission_service.store_scope(principal, "LedgerView")
    valid_period = _validate_period(period)
    if _scope_empty(scope):
        return _page_dict([], page=page, page_size=page_size, total=0)

    uuid_ok, target_voucher_uuid = _parse_filter_uuid(voucher_id)
    if not uuid_ok:
        return _page_dict([], page=page, page_size=page_size, total=0)

    stmt = (
        select(VoucherLine, Voucher)
        .join(Voucher, VoucherLine.voucher_id == Voucher.id)
        .where(Voucher.state == "posted")
    )
    stmt = apply_store_scope(stmt, Voucher.store_id, scope)
    if valid_period is not None:
        stmt = stmt.where(Voucher.period == valid_period)
    if target_voucher_uuid is not None:
        stmt = stmt.where(Voucher.id == target_voucher_uuid)
    if account_key is not None and account_key != "":
        stmt = stmt.where(VoucherLine.account_key == account_key)

    base_rows = list(
        session.execute(
            stmt.order_by(
                Voucher.period.asc(),
                Voucher.created_at.asc(),
                Voucher.id.asc(),
                VoucherLine.line_no.asc(),
                VoucherLine.id.asc(),
            )
        ).all()
    )

    running_by_account: dict[tuple[str, str], Decimal] = {}
    computed_rows: list[dict[str, Any]] = []
    for line, voucher in base_rows:
        bucket_key = (line.account_key, voucher.currency)
        prev_balance = (
            running_by_account[bucket_key] if bucket_key in running_by_account else Decimal("0")
        )
        next_balance = prev_balance + line.debit - line.credit
        running_by_account[bucket_key] = next_balance
        computed_rows.append(
            {
                "id": str(line.id),
                "voucherId": str(voucher.id),
                "voucherNo": "" if voucher.voucher_no is None else voucher.voucher_no,
                "storeId": None if voucher.store_id is None else str(voucher.store_id),
                "period": voucher.period,
                "lineNo": line.line_no,
                "account": line.account_name,
                "accountKey": line.account_key,
                "accountCode": line.account_code,
                "accountName": line.account_name,
                "summary": line.summary,
                "debit": _money(line.debit, voucher.currency),
                "credit": _money(line.credit, voucher.currency),
                "runningBalance": _money(next_balance, voucher.currency),
                "currency": voucher.currency,
                "sourceType": voucher.source_type,
                "sourceId": voucher.source_id,
                "sourceRef": line.source_ref,
                "voucherState": voucher.state,
                "_debit_dec": line.debit,
                "_credit_dec": line.credit,
            }
        )

    if q is not None and q.strip() != "":
        matched_ids = _matching_gl_line_ids(
            session,
            scope=scope,
            period=valid_period,
            voucher_uuid=target_voucher_uuid,
            account_key=account_key,
            q=q.strip(),
        )
        computed_rows = [row for row in computed_rows if row["id"] in matched_ids]

    sort_field, descending = _sort_spec(sort, _GL_SORT_FIELDS, "period")
    if sort is not None and sort != "":
        computed_rows = sorted(
            computed_rows,
            key=lambda row: _gl_sort_key(row, sort_field),
            reverse=descending,
        )

    total = len(computed_rows)
    start = (page - 1) * page_size
    sliced = computed_rows[start : start + page_size]
    visible_items = [
        permission_service.serialize(
            principal,
            {k: v for k, v in row.items() if not k.startswith("_")},
            _SENSITIVE_GL_FIELDS,
        )
        for row in sliced
    ]
    return _page_dict(visible_items, page=page, page_size=page_size, total=total)


def _gl_sort_key(row: dict[str, Any], field: str) -> Any:
    if field == "debit":
        return (row["_debit_dec"], row["id"])
    if field == "credit":
        return (row["_credit_dec"], row["id"])
    return (row[field], row["id"])


def _matching_gl_line_ids(
    session: Session,
    *,
    scope: StoreScope,
    period: str | None,
    voucher_uuid: UUID | None,
    account_key: str | None,
    q: str,
) -> set[str]:
    pattern = _escape_like(q.casefold())
    stmt = (
        select(VoucherLine.id)
        .join(Voucher, VoucherLine.voucher_id == Voucher.id)
        .where(Voucher.state == "posted")
    )
    stmt = apply_store_scope(stmt, Voucher.store_id, scope)
    if period is not None:
        stmt = stmt.where(Voucher.period == period)
    if voucher_uuid is not None:
        stmt = stmt.where(Voucher.id == voucher_uuid)
    if account_key is not None and account_key != "":
        stmt = stmt.where(VoucherLine.account_key == account_key)
    stmt = stmt.where(
        or_(
            uuid_text_match(Voucher.id, q),
            uuid_text_match(VoucherLine.id, q),
            func.lower(func.coalesce(Voucher.voucher_no, "")).like(pattern, escape="!"),
            func.lower(VoucherLine.account_key).like(pattern, escape="!"),
            func.lower(VoucherLine.account_code).like(pattern, escape="!"),
            func.lower(VoucherLine.account_name).like(pattern, escape="!"),
            func.lower(VoucherLine.summary).like(pattern, escape="!"),
            func.lower(VoucherLine.source_ref).like(pattern, escape="!"),
        )
    )
    return {str(item) for item in session.scalars(stmt)}


def get_trial_balance(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    period: str | None,
) -> dict[str, Any]:
    """计算已过账凭证科目余额表, 强制校验总借方 == 总贷方并按 sku.cost:read 脱敏."""
    permission_service.require(principal, "report:read")
    scope = permission_service.store_scope(principal, "LedgerView")
    valid_period = _validate_period(period)
    if _scope_empty(scope):
        summary_empty = permission_service.serialize(
            principal,
            {"totalDebit": _money(Decimal("0"), "CNY"), "totalCredit": _money(Decimal("0"), "CNY")},
            _SENSITIVE_TB_SUMMARY_FIELDS,
        )
        return {
            **_page_dict([], page=page, page_size=page_size, total=0),
            "balanced": True,
            "period": valid_period,
            **summary_empty,
        }

    stmt = (
        select(VoucherLine, Voucher)
        .join(Voucher, VoucherLine.voucher_id == Voucher.id)
        .where(Voucher.state == "posted")
    )
    stmt = apply_store_scope(stmt, Voucher.store_id, scope)
    if valid_period is not None:
        stmt = stmt.where(Voucher.period <= valid_period)

    rows = list(
        session.execute(stmt.order_by(VoucherLine.account_code.asc(), VoucherLine.id.asc())).all()
    )
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    total_debit = Decimal("0")
    total_credit = Decimal("0")

    for line, voucher in rows:
        bucket_key = (line.account_key, voucher.currency)
        if bucket_key not in buckets:
            buckets[bucket_key] = {
                "accountKey": line.account_key,
                "accountCode": line.account_code,
                "accountName": line.account_name,
                "account": line.account_name,
                "currency": voucher.currency,
                "opening_dec": Decimal("0"),
                "debit_dec": Decimal("0"),
                "credit_dec": Decimal("0"),
            }
        entry = buckets[bucket_key]
        if valid_period is not None and voucher.period < valid_period:
            entry["opening_dec"] += line.debit - line.credit
        else:
            entry["debit_dec"] += line.debit
            entry["credit_dec"] += line.credit
            total_debit += line.debit
            total_credit += line.credit

    if total_debit != total_credit:
        raise APIError(
            ErrorCode.LEDGER_UNBALANCED,
            f"试算平衡校验失败: 总借方 {total_debit} != 总贷方 {total_credit}",
            details={"totalDebit": str(total_debit), "totalCredit": str(total_credit)},
            status_code=422,
        )

    tb_rows: list[dict[str, Any]] = []
    for entry in buckets.values():
        closing_dec = entry["opening_dec"] + entry["debit_dec"] - entry["credit_dec"]
        tb_rows.append(
            {
                "accountKey": entry["accountKey"],
                "accountCode": entry["accountCode"],
                "accountName": entry["accountName"],
                "account": entry["account"],
                "currency": entry["currency"],
                "opening": _money(entry["opening_dec"], entry["currency"]),
                "debit": _money(entry["debit_dec"], entry["currency"]),
                "credit": _money(entry["credit_dec"], entry["currency"]),
                "closing": _money(closing_dec, entry["currency"]),
                "_opening_dec": entry["opening_dec"],
                "_debit_dec": entry["debit_dec"],
                "_credit_dec": entry["credit_dec"],
                "_closing_dec": closing_dec,
            }
        )

    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        tb_rows = [
            row
            for row in tb_rows
            if needle in row["accountKey"].casefold()
            or needle in row["accountCode"].casefold()
            or needle in row["accountName"].casefold()
        ]

    sort_field, descending = _sort_spec(sort, _TB_SORT_FIELDS, "accountCode")
    tb_rows = sorted(tb_rows, key=lambda row: _tb_sort_key(row, sort_field), reverse=descending)

    total = len(tb_rows)
    start = (page - 1) * page_size
    sliced = tb_rows[start : start + page_size]
    visible_items = [
        permission_service.serialize(
            principal,
            {k: v for k, v in row.items() if not k.startswith("_")},
            _SENSITIVE_TB_FIELDS,
        )
        for row in sliced
    ]
    summary_payload = permission_service.serialize(
        principal,
        {"totalDebit": _money(total_debit, "CNY"), "totalCredit": _money(total_credit, "CNY")},
        _SENSITIVE_TB_SUMMARY_FIELDS,
    )
    return {
        **_page_dict(visible_items, page=page, page_size=page_size, total=total),
        "balanced": True,
        "period": valid_period,
        **summary_payload,
    }


def _tb_sort_key(row: dict[str, Any], field: str) -> Any:
    if field in {"opening", "debit", "credit", "closing"}:
        return (row[f"_{field}_dec"], row["accountCode"], row["accountKey"])
    return (row[field], row["accountCode"], row["accountKey"])


def get_statement(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
    kind: str,
    period: str | None,
) -> dict[str, Any]:
    """从已过账凭证计算确定性三大财务报表 (income/balance/cashflow) 与 07 A-5.8 利润差异桥."""
    permission_service.require(principal, "report:read")
    if kind not in _ALLOWED_STATEMENT_KINDS:
        raise not_found(message=f"未知报表类型: {kind}")
    scope = permission_service.store_scope(principal, "LedgerView")
    valid_period = _validate_period(period)
    accounts_chart = resolve_posting_accounts(allow_placeholder=True)

    posted_rows = _load_posted_statement_lines(session, scope=scope, period=valid_period, kind=kind)
    income_rows = (
        posted_rows
        if kind == "income"
        else _load_posted_statement_lines(session, scope=scope, period=valid_period, kind="income")
    )
    profit_bridge_data = _compute_profit_bridge(
        session,
        scope=scope,
        period=valid_period,
        income_rows=income_rows,
        accounts_chart=accounts_chart,
    )

    if kind == "income":
        return _build_income_statement(
            period=valid_period,
            rows=posted_rows,
            accounts_chart=accounts_chart,
            profit_bridge_data=profit_bridge_data,
        )
    if kind == "balance":
        return _build_balance_statement(
            period=valid_period,
            rows=posted_rows,
            accounts_chart=accounts_chart,
            profit_bridge_data=profit_bridge_data,
        )
    return _build_cashflow_statement(
        period=valid_period,
        rows=posted_rows,
        profit_bridge_data=profit_bridge_data,
    )


def _load_posted_statement_lines(
    session: Session,
    *,
    scope: StoreScope,
    period: str | None,
    kind: str,
) -> list[tuple[VoucherLine, Voucher]]:
    if _scope_empty(scope):
        return []
    stmt = (
        select(VoucherLine, Voucher)
        .join(Voucher, VoucherLine.voucher_id == Voucher.id)
        .where(Voucher.state == "posted")
    )
    stmt = apply_store_scope(stmt, Voucher.store_id, scope)
    if period is not None:
        if kind == "balance":
            stmt = stmt.where(Voucher.period <= period)
        else:
            stmt = stmt.where(Voucher.period == period)
    if kind == "income":
        stmt = stmt.where(Voucher.source_type.notin_(_CLOSING_SOURCE_TYPES))
    return list(
        session.execute(
            stmt.order_by(Voucher.period.asc(), Voucher.id.asc(), VoucherLine.line_no.asc())
        ).all()
    )


def _account_code_for_line(line: VoucherLine, accounts_chart: Mapping[str, Any]) -> str:
    if line.account_key in accounts_chart:
        return str(accounts_chart[line.account_key].code)
    return line.account_code


def _build_income_statement(
    *,
    period: str | None,
    rows: list[tuple[VoucherLine, Voucher]],
    accounts_chart: Mapping[str, Any],
    profit_bridge_data: dict[str, Any],
) -> dict[str, Any]:
    grouped: dict[str, dict[str, Any]] = {}
    for line, voucher in rows:
        code = _account_code_for_line(line, accounts_chart)
        is_pl = code.startswith("6") or line.account_key in _EXCLUDED_PL_GAIN_LOSS_KEYS
        if not is_pl:
            continue
        if line.account_key not in grouped:
            grouped[line.account_key] = {
                "accountKey": line.account_key,
                "accountCode": line.account_code,
                "label": line.account_name,
                "debit": Decimal("0"),
                "credit": Decimal("0"),
                "sourceIds": [],
            }
        bucket = grouped[line.account_key]
        bucket["debit"] += line.debit
        bucket["credit"] += line.credit
        vid = str(voucher.id)
        if vid not in bucket["sourceIds"]:
            bucket["sourceIds"].append(vid)

    items: list[dict[str, Any]] = []
    for bucket in sorted(grouped.values(), key=lambda x: (x["accountCode"], x["accountKey"])):
        net_credit = bucket["credit"] - bucket["debit"]
        items.append(
            {
                "account": bucket["accountKey"],
                "accountCode": bucket["accountCode"],
                "label": bucket["label"],
                "amount": _money(net_credit, "CNY"),
                "currency": "CNY",
                "sourceIds": bucket["sourceIds"],
            }
        )

    return {
        "kind": "income",
        "period": period,
        "currency": "CNY",
        "items": items,
        "summary": profit_bridge_data["financialSummary"],
        "profitBridge": profit_bridge_data["bridge"],
    }


_EXCLUDED_PL_GAIN_LOSS_KEYS = frozenset({"inventory_gain", "inventory_loss"})


def _build_balance_statement(
    *,
    period: str | None,
    rows: list[tuple[VoucherLine, Voucher]],
    accounts_chart: Mapping[str, Any],
    profit_bridge_data: dict[str, Any],
) -> dict[str, Any]:
    grouped: dict[str, dict[str, Any]] = {}
    unclosed_pl_credit = Decimal("0")

    for line, voucher in rows:
        code = _account_code_for_line(line, accounts_chart)
        if code.startswith(("6", "1901")):
            unclosed_pl_credit += line.credit - line.debit
            continue
        if not code.startswith(("1", "2", "3", "4")):
            continue
        if line.account_key not in grouped:
            grouped[line.account_key] = {
                "accountKey": line.account_key,
                "accountCode": line.account_code,
                "label": line.account_name,
                "debit": Decimal("0"),
                "credit": Decimal("0"),
                "sourceIds": [],
            }
        bucket = grouped[line.account_key]
        bucket["debit"] += line.debit
        bucket["credit"] += line.credit
        vid = str(voucher.id)
        if vid not in bucket["sourceIds"]:
            bucket["sourceIds"].append(vid)

    items: list[dict[str, Any]] = []
    total_assets = Decimal("0")
    total_liabilities = Decimal("0")
    total_equity = Decimal("0")

    for bucket in sorted(grouped.values(), key=lambda x: (x["accountCode"], x["accountKey"])):
        code = bucket["accountCode"]
        if code.startswith("1"):
            section = "asset"
            balance = bucket["debit"] - bucket["credit"]
            total_assets += balance
        elif code.startswith("2"):
            section = "liability"
            balance = bucket["credit"] - bucket["debit"]
            total_liabilities += balance
        else:
            section = "equity"
            balance = bucket["credit"] - bucket["debit"]
            total_equity += balance
        items.append(
            {
                "account": bucket["accountKey"],
                "accountCode": code,
                "label": bucket["label"],
                "section": section,
                "amount": _money(balance, "CNY"),
                "currency": "CNY",
                "sourceIds": bucket["sourceIds"],
            }
        )

    if unclosed_pl_credit != 0:
        total_equity += unclosed_pl_credit
        items.append(
            {
                "account": "unclosed_profit",
                "accountCode": "4104",
                "label": "未结转本年损益",
                "section": "equity",
                "amount": _money(unclosed_pl_credit, "CNY"),
                "currency": "CNY",
                "sourceIds": [],
            }
        )

    return {
        "kind": "balance",
        "period": period,
        "currency": "CNY",
        "items": items,
        "summary": {
            "totalAssets": _money(total_assets, "CNY"),
            "totalLiabilities": _money(total_liabilities, "CNY"),
            "totalEquity": _money(total_equity, "CNY"),
            "balanced": total_assets == (total_liabilities + total_equity),
        },
        "profitBridge": profit_bridge_data["bridge"],
    }


def _build_cashflow_statement(
    *,
    period: str | None,
    rows: list[tuple[VoucherLine, Voucher]],
    profit_bridge_data: dict[str, Any],
) -> dict[str, Any]:
    lines_by_voucher: dict[UUID, list[VoucherLine]] = {}
    for line, _voucher in rows:
        if line.voucher_id not in lines_by_voucher:
            lines_by_voucher[line.voucher_id] = []
        lines_by_voucher[line.voucher_id].append(line)

    cash_inflow = Decimal("0")
    cash_outflow = Decimal("0")
    inflow_sources: list[str] = []
    outflow_sources: list[str] = []
    bank_charge_outflow = Decimal("0")

    for line, voucher in rows:
        if line.account_key != "bank_deposit" and not line.account_code.startswith("1002"):
            continue
        vid = str(voucher.id)
        if line.debit > 0:
            cash_inflow += line.debit
            if vid not in inflow_sources:
                inflow_sources.append(vid)
        if line.credit > 0:
            cash_outflow += line.credit
            if vid not in outflow_sources:
                outflow_sources.append(vid)
            counterparts = lines_by_voucher[voucher.id]
            if any(item.account_key == "bank_charge" for item in counterparts):
                bank_charge_outflow += line.credit

    net_cashflow = cash_inflow - cash_outflow
    items = [
        {
            "account": "operating_cash_inflow",
            "label": "经营活动现金流入",
            "amount": _money(cash_inflow, "CNY"),
            "currency": "CNY",
            "sourceIds": inflow_sources,
        },
        {
            "account": "operating_cash_outflow",
            "label": "经营活动现金流出",
            "amount": _money(-cash_outflow, "CNY"),
            "currency": "CNY",
            "sourceIds": outflow_sources,
        },
        {
            "account": "operating_net_cashflow",
            "label": "经营活动产生的现金流量净额",
            "amount": _money(net_cashflow, "CNY"),
            "currency": "CNY",
            "sourceIds": sorted(set(inflow_sources + outflow_sources)),
        },
    ]
    return {
        "kind": "cashflow",
        "period": period,
        "currency": "CNY",
        "items": items,
        "summary": {
            "cashInflow": _money(cash_inflow, "CNY"),
            "cashOutflow": _money(cash_outflow, "CNY"),
            "netCashflow": _money(net_cashflow, "CNY"),
            "bankChargeOutflow": _money(bank_charge_outflow, "CNY"),
        },
        "profitBridge": profit_bridge_data["bridge"],
    }


def _compute_profit_bridge(
    session: Session,
    *,
    scope: StoreScope,
    period: str | None,
    income_rows: list[tuple[VoucherLine, Voucher]],
    accounts_chart: Mapping[str, Any],
) -> dict[str, Any]:
    """计算 07 A-5.8 管理利润 (ProfitSnapshot) vs 财务利润 (已过账凭证) 差异桥."""
    revenue_total = Decimal("0")
    cogs_total = Decimal("0")
    operating_expense = Decimal("0")
    fx_realized = Decimal("0")
    fx_unrealized = Decimal("0")
    bank_charge = Decimal("0")
    other_gain_loss = Decimal("0")

    for line, _voucher in income_rows:
        code = _account_code_for_line(line, accounts_chart)
        key = line.account_key
        if key == "sales_revenue" or key == "refund_revenue" or code.startswith("6001"):
            revenue_total += line.credit - line.debit
        elif key == "cogs" or code.startswith("6401"):
            cogs_total += line.debit - line.credit
        elif key == "fx_diff" or code == "6603.01":
            fx_realized += line.credit - line.debit
        elif key == "fx_unrealized" or code == "6603.03":
            fx_unrealized += line.credit - line.debit
        elif key == "bank_charge" or code == "6603.02":
            bank_charge += line.debit - line.credit
        elif code.startswith("6601") or key in {"platform_fee", "ad_cost", "refund_fee", "fba_fee"}:
            operating_expense += line.debit - line.credit
        elif key in _EXCLUDED_PL_GAIN_LOSS_KEYS or code.startswith("1901"):
            other_gain_loss += line.credit - line.debit
        elif code.startswith("6"):
            operating_expense += line.debit - line.credit

    gross_profit = revenue_total - cogs_total
    financial_operating_profit = gross_profit - operating_expense
    financial_net_profit = (
        financial_operating_profit + fx_realized + fx_unrealized - bank_charge + other_gain_loss
    )

    management_profit = Decimal("0")
    management_revenue = Decimal("0")
    management_cogs = Decimal("0")
    if not _scope_empty(scope):
        snap_stmt = apply_store_scope(select(ProfitSnapshot), ProfitSnapshot.store_id, scope)
        if period is not None:
            snap_stmt = snap_stmt.where(ProfitSnapshot.period == period)
        for snap in session.scalars(snap_stmt):
            management_revenue += snap.revenue
            if snap.cogs is not None:
                management_cogs += snap.cogs
            if snap.profit_cny is not None:
                management_profit += snap.profit_cny
            elif snap.profit is not None:
                management_profit += snap.profit

    cost_and_method_diff = financial_operating_profit - management_profit
    bridge = [
        {
            "code": "management_profit",
            "label": "管理经营利润 (ProfitSnapshot)",
            "amount": _money(management_profit, "CNY"),
            "currency": "CNY",
            "explanation": "基于 sku_cost 与月汇率的管理口径快照利润",
        },
        {
            "code": "cost_and_method_diff",
            "label": "成本方法及汇率折算差异",
            "amount": _money(cost_and_method_diff, "CNY"),
            "currency": "CNY",
            "explanation": "财务移动加权/到岸成本/结算汇率与管理快照利润差异",
        },
        {
            "code": "financial_operating_profit",
            "label": "财务经营利润",
            "amount": _money(financial_operating_profit, "CNY"),
            "currency": "CNY",
            "explanation": "已过账收入减营业成本与销售费用",
        },
        {
            "code": "fx_realized_diff",
            "label": "已实现汇兑损益 (fx_diff)",
            "amount": _money(fx_realized, "CNY"),
            "currency": "CNY",
            "explanation": "收付款结算日与入账日汇率差额",
        },
        {
            "code": "fx_unrealized_diff",
            "label": "未实现汇兑损益 (fx_unrealized)",
            "amount": _money(fx_unrealized, "CNY"),
            "currency": "CNY",
            "explanation": "期末外币货币性科目重估差额",
        },
        {
            "code": "bank_charge_diff",
            "label": "银行手续费",
            "amount": _money(-bank_charge, "CNY"),
            "currency": "CNY",
            "explanation": "银行回单扣费",
        },
        {
            "code": "other_gain_loss",
            "label": "盘盈盘亏及其他损益",
            "amount": _money(other_gain_loss, "CNY"),
            "currency": "CNY",
            "explanation": "已过账盘盈盘亏净额",
        },
        {
            "code": "financial_profit",
            "label": "财务净利润",
            "amount": _money(financial_net_profit, "CNY"),
            "currency": "CNY",
            "explanation": "财务口径净利润 (含已实现与未实现汇兑损益)",
        },
    ]

    return {
        "bridge": bridge,
        "financialSummary": {
            "revenue": _money(revenue_total, "CNY"),
            "cogs": _money(cogs_total, "CNY"),
            "grossProfit": _money(gross_profit, "CNY"),
            "operatingExpense": _money(operating_expense, "CNY"),
            "operatingProfit": _money(financial_operating_profit, "CNY"),
            "fxRealized": _money(fx_realized, "CNY"),
            "fxUnrealized": _money(fx_unrealized, "CNY"),
            "bankCharge": _money(bank_charge, "CNY"),
            "otherGainLoss": _money(other_gain_loss, "CNY"),
            "netProfit": _money(financial_net_profit, "CNY"),
            "managementRevenue": _money(management_revenue, "CNY"),
            "managementCogs": _money(management_cogs, "CNY"),
            "managementProfit": _money(management_profit, "CNY"),
        },
    }


def _fx_revaluation_dict(row: FxRevaluation) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "period": row.period,
        "currency": row.currency,
        "baseCurrency": row.base_currency,
        "baseCny": _money(row.base_cny, row.base_currency),
        "revaluedCny": _money(row.revalued_cny, row.base_currency),
        "diffCny": _money(row.diff_cny, row.base_currency),
        "closingRate": row.rate_text,
        "rateText": row.rate_text,
        "reversalPolicy": row.reversal_policy,
        "status": row.status,
        "voucherId": None if row.voucher_id is None else str(row.voucher_id),
        "reversalVoucherId": (
            None if row.reversal_voucher_id is None else str(row.reversal_voucher_id)
        ),
        "details": row.details_json,
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def list_fx_revaluations(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    period: str | None,
    currency: str | None,
    status: str | None,
) -> dict[str, Any]:
    """分页查询期末未实现汇兑重估单."""
    permission_service.require(principal, "exchange_rate_revaluation:read")
    scope = permission_service.store_scope(principal, "FxRevaluation")
    valid_period = _validate_period(period)
    if _scope_empty(scope):
        return _page_dict([], page=page, page_size=page_size, total=0)

    stmt = select(FxRevaluation)
    if valid_period is not None:
        stmt = stmt.where(FxRevaluation.period == valid_period)
    if currency is not None and currency != "":
        stmt = stmt.where(FxRevaluation.currency == currency.strip().upper())
    if status is not None and status != "":
        stmt = stmt.where(FxRevaluation.status == status.strip())
    if q is not None and q.strip() != "":
        needle = q.strip()
        pattern = _escape_like(needle.casefold())
        conditions: list[ColumnElement[bool]] = [
            uuid_text_match(FxRevaluation.id, needle),
            func.lower(FxRevaluation.period).like(pattern, escape="!"),
            func.lower(FxRevaluation.currency).like(pattern, escape="!"),
            func.lower(FxRevaluation.status).like(pattern, escape="!"),
            func.lower(FxRevaluation.rate_text).like(pattern, escape="!"),
            func.lower(sa_cast(FxRevaluation.__table__.c.id, String(36))).like(pattern, escape="!"),
        ]
        stmt = stmt.where(or_(*conditions))

    if sort is None or sort == "":
        ordering: tuple[Any, ...] = (
            FxRevaluation.period.desc(),
            FxRevaluation.created_at.desc(),
            FxRevaluation.id.asc(),
        )
    else:
        descending = sort.startswith("-")
        field = sort[1:] if descending else sort
        if field not in _FX_SORT_COLUMNS:
            raise APIError(ErrorCode.VALIDATION_FAILED, "sort 字段不支持", status_code=422)
        column = _FX_SORT_COLUMNS[field]
        ordering = (
            column.desc() if descending else column.asc(),
            FxRevaluation.id.desc() if descending else FxRevaluation.id.asc(),
        )

    total_scalar = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return _page_dict(
        [_fx_revaluation_dict(row) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
    )


def _period_date_range(period: str) -> tuple[date, date]:
    if _PERIOD_RE.fullmatch(period) is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "period 必须是 YYYY-MM", status_code=422)
    year_str, month_str = period.split("-", 1)
    year = int(year_str)
    month = int(month_str)
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _lookup_closing_rate(
    session: Session, *, period: str, from_ccy: str, to_ccy: str
) -> FxRateDaily:
    start_date, end_date = _period_date_range(period)
    rate_row = session.scalar(
        select(FxRateDaily)
        .where(
            FxRateDaily.from_ccy == from_ccy,
            FxRateDaily.to_ccy == to_ccy,
            FxRateDaily.status == "approved",
            FxRateDaily.rate_date >= start_date,
            FxRateDaily.rate_date <= end_date,
        )
        .order_by(FxRateDaily.rate_date.desc(), FxRateDaily.updated_at.desc())
    )
    if rate_row is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"缺少期间 {period} {from_ccy}->{to_ccy} 的已审批期末汇率",
            details={"rule": "FX_RATE_REQUIRED", "period": period, "currency": from_ccy},
            status_code=422,
        )
    return rate_row


def _resolve_entry_decimal(
    decimal_text: str | None, minor_value: int | None, field_label: str
) -> Decimal:
    if decimal_text is not None:
        return Decimal(decimal_text).quantize(_SCALE_QUANTUM, rounding=ROUND_HALF_UP)
    if minor_value is not None:
        return (Decimal(minor_value) / _SCALE_DIVISOR).quantize(
            _SCALE_QUANTUM, rounding=ROUND_HALF_UP
        )
    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        f"重估明细缺少金额字段 {field_label}",
        status_code=422,
    )


def _extract_raw_reval_items(details: Any) -> list[_FxBalanceEntryModel]:
    if type(details) is not dict:
        raise APIError(ErrorCode.VALIDATION_FAILED, "汇兑重估明细格式必须是对象", status_code=422)
    raw_items: Any = None
    for list_key in ("items", "balances", "accounts"):
        if list_key in details:
            raw_items = details[list_key]
            break
    if raw_items is None and (
        "accountKey" in details or "balanceFc" in details or "balanceFcMinor" in details
    ):
        raw_items = [details]
    if raw_items is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "汇兑重估单缺少外币货币性余额明细",
            details={"rule": "FX_BALANCE_ITEMS_REQUIRED"},
            status_code=422,
        )
    if type(raw_items) is not list:
        raise APIError(ErrorCode.VALIDATION_FAILED, "汇兑重估明细列表格式无效", status_code=422)
    parsed: list[_FxBalanceEntryModel] = []
    for raw_entry in raw_items:
        try:
            parsed.append(_FxBalanceEntryModel.model_validate(raw_entry))
        except ValidationError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "汇兑重估明细格式无效 (禁止浮点或缺失字段)",
                details={"errors": str(exc)},
                status_code=422,
            ) from exc
    return parsed


def _compute_revaluation_plan(
    session: Session,
    row: FxRevaluation,
) -> dict[str, Any]:
    """按 07 A-5.3 / B-5.7 计算外币货币性余额未实现汇兑差额与平衡分录, 严格排除存货."""
    if row.currency == row.base_currency:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "本位币不需要执行外币汇兑重估",
            status_code=422,
        )
    rate_row = _lookup_closing_rate(
        session, period=row.period, from_ccy=row.currency, to_ccy=row.base_currency
    )
    rate_decimal = Decimal(rate_row.rate_num) / Decimal(rate_row.rate_den)
    rate_text = format(rate_decimal.quantize(_SCALE_QUANTUM, rounding=ROUND_HALF_UP), "f")
    accounts = resolve_posting_accounts(allow_placeholder=False)
    if "fx_unrealized" not in accounts:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "科目映射缺少 fx_unrealized",
            status_code=422,
        )
    fx_unrealized_acc = accounts["fx_unrealized"]

    raw_items = _extract_raw_reval_items(row.details_json)
    computed_items: list[dict[str, Any]] = []
    excluded_accounts: list[str] = []
    line_drafts: list[VoucherLineDraft] = []
    total_base_cny = Decimal("0")
    total_revalued_cny = Decimal("0")
    total_gain_cny = Decimal("0")
    line_no = 1
    source_ref = str(row.id)

    for entry in raw_items:
        account_key = entry.account_key.strip()
        if account_key in _EXCLUDED_NON_MONETARY_KEYS:
            excluded_accounts.append(account_key)
            continue
        if account_key not in _MONETARY_ACCOUNT_KEYS:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"科目 {account_key} 不是受支持的外币货币性重估科目",
                details={"accountKey": account_key},
                status_code=422,
            )
        if account_key not in accounts:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"科目映射缺少 {account_key}",
                details={"accountKey": account_key},
                status_code=422,
            )

        balance_fc = _resolve_entry_decimal(entry.balance_fc, entry.balance_fc_minor, "balanceFc")
        base_cny = _resolve_entry_decimal(entry.base_cny, entry.base_cny_minor, "baseCny")
        revalued_cny = (
            (balance_fc * Decimal(rate_row.rate_num)) / Decimal(rate_row.rate_den)
        ).quantize(_SCALE_QUANTUM, rounding=ROUND_HALF_UP)

        if account_key in _MONETARY_LIABILITY_KEYS and balance_fc >= 0:
            gain_cny = base_cny - revalued_cny
        else:
            gain_cny = revalued_cny - base_cny

        total_base_cny += base_cny
        total_revalued_cny += revalued_cny
        total_gain_cny += gain_cny

        acc = accounts[account_key]
        if gain_cny > 0:
            line_drafts.append(
                VoucherLineDraft(
                    line_no=line_no,
                    account_key=acc.key,
                    account_code=acc.code,
                    account_name=acc.name,
                    debit=gain_cny,
                    credit=Decimal("0"),
                    summary=f"期末未实现汇兑重估收益 {row.period} {row.currency} ({acc.key})"[:200],
                    source_ref=source_ref,
                )
            )
            line_no += 1
        elif gain_cny < 0:
            line_drafts.append(
                VoucherLineDraft(
                    line_no=line_no,
                    account_key=acc.key,
                    account_code=acc.code,
                    account_name=acc.name,
                    debit=Decimal("0"),
                    credit=abs(gain_cny),
                    summary=f"期末未实现汇兑重估损失 {row.period} {row.currency} ({acc.key})"[:200],
                    source_ref=source_ref,
                )
            )
            line_no += 1

        computed_items.append(
            {
                "accountKey": account_key,
                "balanceFc": format(balance_fc, "f"),
                "baseCny": format(base_cny, "f"),
                "revaluedCny": format(revalued_cny, "f"),
                "nextBaseCny": format(revalued_cny, "f"),
                "gainCny": format(gain_cny, "f"),
            }
        )

    if not computed_items:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "没有可重估的外币货币性余额 (存货不参与汇兑重估)",
            details={"excludedAccounts": excluded_accounts},
            status_code=422,
        )

    if total_gain_cny > 0:
        line_drafts.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=fx_unrealized_acc.key,
                account_code=fx_unrealized_acc.code,
                account_name=fx_unrealized_acc.name,
                debit=Decimal("0"),
                credit=total_gain_cny,
                summary=f"期末未实现汇兑重估净收益 {row.period} {row.currency}"[:200],
                source_ref=source_ref,
            )
        )
    elif total_gain_cny < 0:
        line_drafts.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key=fx_unrealized_acc.key,
                account_code=fx_unrealized_acc.code,
                account_name=fx_unrealized_acc.name,
                debit=abs(total_gain_cny),
                credit=Decimal("0"),
                summary=f"期末未实现汇兑重估净损失 {row.period} {row.currency}"[:200],
                source_ref=source_ref,
            )
        )

    if not line_drafts:
        raise APIError(
            ErrorCode.LEDGER_UNBALANCED,
            "汇兑重估差额为零, 无需生成凭证草稿",
            status_code=422,
        )

    return {
        "rate_row": rate_row,
        "rate_text": rate_text,
        "base_cny": total_base_cny,
        "revalued_cny": total_revalued_cny,
        "diff_cny": total_gain_cny,
        "line_drafts": tuple(line_drafts),
        "details_json": {
            "items": computed_items,
            "excludedAccounts": excluded_accounts,
            "rateDate": rate_row.rate_date.isoformat(),
            "rateNum": rate_row.rate_num,
            "rateDen": rate_row.rate_den,
            "nextBaseCny": format(total_revalued_cny, "f"),
            "reversalPolicy": "no_reversal",
        },
    }


def _load_fx_revaluation(session: Session, reval_id: UUID, *, lock: bool) -> FxRevaluation:
    stmt = select(FxRevaluation).where(FxRevaluation.id == reval_id)
    if lock and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="汇兑重估单不存在")
    return row


def _is_fx_draft_approval(row: Approval) -> bool:
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] == "FxRevaluation.draft"
    return False


def _has_pending_fx_approval(session: Session, reval_id: UUID) -> bool:
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "FxRevaluation",
            Approval.target_id == str(reval_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    return any(_is_fx_draft_approval(item) for item in approvals)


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
            EntityVersion.entity_type == "FxRevaluation",
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="FxRevaluation",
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
                action_id="FxRevaluation.create",
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _execute_fx_revaluation_draft(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    reval_id: UUID,
    *,
    expected_version: int | None,
    comment: str | None,
    reason: str | None,
) -> dict[str, Any]:
    permission_service.require(principal, "exchange_rate_revaluation:create")
    scope = permission_service.store_scope(principal, "FxRevaluation")
    if _scope_empty(scope):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "数据范围不足", status_code=403)

    row = _load_fx_revaluation(session, reval_id, lock=True)
    if expected_version is not None and int(row.version) != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(row.version)},
        )
    if row.status != "draft" or row.voucher_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"汇兑重估单当前状态 {row.status} 不能生成凭证草稿",
            status_code=409,
        )

    plan = _compute_revaluation_plan(session, row)
    before = _fx_revaluation_dict(row)
    rate_row = cast(FxRateDaily, plan["rate_row"])
    created_by = str(principal.user_id) if principal.user_id is not None else "system"
    voucher = create_balanced_voucher_draft(
        session,
        store_id=None,
        period=row.period,
        source_type="fx_revaluation",
        source_id=str(row.id),
        currency=row.base_currency,
        origin="agent" if principal.is_agent else "human",
        created_by=created_by,
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=plan["line_drafts"],
        allow_closed_period=False,
        provenance_json={
            "fxRevaluationId": str(row.id),
            "period": row.period,
            "currency": row.currency,
            "reversalPolicy": "no_reversal",
            "rateText": plan["rate_text"],
            "rateDate": rate_row.rate_date.isoformat(),
            "rateNum": rate_row.rate_num,
            "rateDen": rate_row.rate_den,
            "comment": comment,
            "reason": reason,
        },
    )

    row.base_cny = plan["base_cny"]
    row.revalued_cny = plan["revalued_cny"]
    row.diff_cny = plan["diff_cny"]
    row.rate_text = plan["rate_text"]
    row.reversal_policy = "no_reversal"
    row.reversal_voucher_id = None
    row.status = "vouchered"
    row.voucher_id = voucher.id
    row.details_json = plan["details_json"]
    row.version = int(row.version) + 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    after = _fx_revaluation_dict(row)
    return {**after, **action_audit(before=before, after=after)}


def draft_fx_revaluation(
    session: Session,
    principal: Principal,
    reval_id_raw: str,
    payload: FxRevaluationDraftInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """生成未实现汇兑损益凭证草稿 (high 风险, 默认 no_reversal, 走统一审批与写账出口)."""
    permission_service.require(principal, "exchange_rate_revaluation:create")
    scope = permission_service.store_scope(principal, "FxRevaluation")
    if _scope_empty(scope):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "数据范围不足", status_code=403)

    reval_id = _parse_uuid_or_404(reval_id_raw, message="汇兑重估单不存在")
    row = _load_fx_revaluation(session, reval_id, lock=True)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="FxRevaluation.draft",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if (
        row.status != "draft"
        or row.voucher_id is not None
        or _has_pending_fx_approval(session, row.id)
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前汇兑重估单状态不可生成凭证草稿",
            status_code=409,
        )
    if payload.expected_version is not None and int(row.version) != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={
                "expectedVersion": payload.expected_version,
                "actualVersion": int(row.version),
            },
        )
    # 预先校验汇率与货币性余额明细, 避免无效单据进入审批流.
    _compute_revaluation_plan(session, row)
    _ensure_baseline_entity_version(
        session,
        entity_id=row.id,
        version=int(row.version),
        changed_at=row.created_at,
        after_json=_fx_revaluation_dict(row),
    )

    result = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="exchange_rate_revaluation:create",
            risk_tier=RiskTier.HIGH,
            action="FxRevaluation.draft",
            entity="FxRevaluation",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_fx_revaluation_draft(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
                comment=payload.comment,
                reason=payload.reason,
            ),
        ),
    )
    if "id" not in result:
        return {**result, "id": str(row.id)}
    return result


def fx_revaluation_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定与执行时的汇兑重估单版本号读取."""
    row = session.get(FxRevaluation, UUID(entity_id))
    if row is None:
        raise not_found(message="汇兑重估单不存在")
    return int(row.version)


def apply_fx_revaluation_draft(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 FxRevaluation.draft."""
    validated = FxRevaluationDraftInput.model_validate(effect["payload"])
    return _execute_fx_revaluation_draft(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
        comment=validated.comment,
        reason=validated.reason,
    )


register_effect(
    "FxRevaluation.draft",
    apply_fx_revaluation_draft,
    fx_revaluation_version,
)

__all__ = [
    "FxRevaluationDraftInput",
    "apply_fx_revaluation_draft",
    "draft_fx_revaluation",
    "fx_revaluation_version",
    "get_statement",
    "get_trial_balance",
    "list_fx_revaluations",
    "list_gl_entries",
]
