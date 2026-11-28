"""供应商评分重算与查询领域服务及请求模型."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.schemas import CamelModel
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    EntityEvent,
    EntityVersion,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    PurchaseReturn,
    PurchaseReturnLine,
    Supplier,
    SupplierScore,
)
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.proc.suppliers import SUPPLIER_ACTIVE_STATUSES

SCORE_PERIOD_90D = "90d"
SCORE_WINDOW_DAYS = 90
_WEIGHT_ON_TIME = 40
_WEIGHT_QUALITY = 40
_WEIGHT_PRICE = 20

_SCORE_SORT_FIELDS = frozenset(
    {
        "id",
        "supplierId",
        "asOf",
        "period",
        "status",
        "score",
        "version",
        "updatedAt",
    }
)


def _reject_numeric_timestamp(value: Any) -> Any:
    if type(value) in {int, float, bool} or (type(value) is str and value.strip().isdigit()):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "asOf 必须是合法 ISO-8601 日期时间字符串",
            details={"field": "asOf"},
            status_code=422,
        )
    return value


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "asOf 必须包含时区信息",
            details={"field": "asOf"},
            status_code=422,
        )
    return value.astimezone(UTC)


def _round_half_up_fraction(value: Fraction) -> int:
    """对任意 Fraction 执行纯整数四舍五入 (ROUND_HALF_UP)."""
    sign = -1 if value < 0 else 1
    abs_val = abs(value)
    quotient, remainder = divmod(abs_val.numerator, abs_val.denominator)
    if remainder * 2 >= abs_val.denominator:
        quotient += 1
    return sign * quotient


def _format_fraction_4dp(value: Fraction) -> str:
    """将 Fraction 按纯整数 ROUND_HALF_UP 格式化为固定 4 位十进制字符串."""
    scaled = _round_half_up_fraction(value * 10000)
    return f"{Decimal(scaled).scaleb(-4):.4f}"


class SupplierScoreRecalculateInput(CamelModel):
    """供应商评分重算请求模型 (兼容 OpenAPI ActionInput 与可选 UTC asOf)."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    as_of: datetime | None = Field(default=None, alias="asOf")

    @field_validator("as_of", mode="before")
    @classmethod
    def reject_numeric_as_of(cls, value: Any) -> Any:
        return None if value is None else _reject_numeric_timestamp(value)

    @field_validator("as_of")
    @classmethod
    def validate_as_of(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _require_aware_utc(value)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_proc_scopes(
    principal: Principal, permission_service: PermissionService, entity: str
) -> None:
    """触发店铺与仓库范围校验, 确保存在未实现维度时立即拒绝 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    permission_service.store_scope(principal, entity)
    permission_service.warehouse_scope(principal, entity)


def supplier_score_detail_dict(row: SupplierScore) -> dict[str, Any]:
    """序列化供应商评分详情; insufficient_data 时严禁出现 score 键."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "version": int(row.version),
        "supplierId": str(row.supplier_id),
        "asOf": row.as_of.astimezone(UTC).isoformat(),
        "period": row.period,
        "status": row.status,
        "factors": dict(row.factors_json),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.status == "scored" and row.score is not None:
        record["score"] = str(row.score)
    return record


def _matches_score_query(item: dict[str, Any], supplier_name: str, needle: str) -> bool:
    lowered = needle.casefold()
    if lowered in supplier_name.casefold():
        return True
    if lowered in str(item["supplierId"]).casefold():
        return True
    if lowered in str(item["period"]).casefold():
        return True
    if lowered in str(item["status"]).casefold():
        return True
    return "score" in item and lowered in str(item["score"]).casefold()


def _score_sort_key(item: dict[str, Any], field: str, *, descending: bool) -> tuple[Any, str]:
    if field == "version":
        return (int(item["version"]), str(item["id"]))
    if field == "score":
        if "score" in item:
            return ((0 if not descending else 1, Decimal(str(item["score"]))), str(item["id"]))
        return ((1 if not descending else 0, Decimal(0)), str(item["id"]))
    return (str(item[field]).casefold(), str(item["id"]))


def list_supplier_scores(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询已生效供应商评分记录."""
    permission_service.require(principal, "supplier_scorecard:read")
    _check_proc_scopes(principal, permission_service, "SupplierScore")

    sort_field = "updatedAt"
    descending = True
    if sort is not None and sort != "":
        descending = sort.startswith("-")
        sort_field = sort[1:] if descending else sort
        if sort_field not in _SCORE_SORT_FIELDS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)

    rows = session.execute(
        select(SupplierScore, Supplier.name)
        .join(Supplier, Supplier.id == SupplierScore.supplier_id)
        .where(Supplier.status.in_(SUPPLIER_ACTIVE_STATUSES))
    ).all()

    items: list[dict[str, Any]] = []
    for score_row, supplier_name in rows:
        item = supplier_score_detail_dict(score_row)
        if q and not _matches_score_query(item, supplier_name, q):
            continue
        items.append(item)

    items.sort(
        key=lambda item: _score_sort_key(item, sort_field, descending=descending),
        reverse=descending,
    )
    total = len(items)
    start = (page - 1) * page_size
    return {
        "items": items[start : start + page_size],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _load_window_receipt_entries(
    session: Session,
    *,
    supplier_ids: Sequence[UUID],
    window_start: datetime,
    as_of_utc: datetime,
) -> dict[UUID, list[tuple[PurchaseReceipt, PurchaseReceiptLine, PurchaseOrderLine]]]:
    entries_by_supplier: dict[
        UUID, list[tuple[PurchaseReceipt, PurchaseReceiptLine, PurchaseOrderLine]]
    ] = {sid: [] for sid in supplier_ids}
    if not supplier_ids:
        return entries_by_supplier

    rows = session.execute(
        select(PurchaseReceipt, PurchaseReceiptLine, PurchaseOrderLine)
        .join(PurchaseReceiptLine, PurchaseReceiptLine.receipt_id == PurchaseReceipt.id)
        .join(PurchaseOrderLine, PurchaseOrderLine.id == PurchaseReceiptLine.po_line_id)
        .where(
            PurchaseReceipt.supplier_id.in_(supplier_ids),
            PurchaseReceipt.status == "confirmed",
        )
    ).all()

    for receipt, rcpt_line, po_line in rows:
        occurred_utc = receipt.occurred_at.astimezone(UTC)
        if window_start <= occurred_utc <= as_of_utc:
            entries_by_supplier[receipt.supplier_id].append((receipt, rcpt_line, po_line))

    for supplier_entries in entries_by_supplier.values():
        supplier_entries.sort(
            key=lambda pair: (
                pair[0].occurred_at.astimezone(UTC),
                pair[0].created_at.astimezone(UTC),
                str(pair[0].id),
                int(pair[1].line_no),
            )
        )
    return entries_by_supplier


def _load_window_return_qty_by_supplier(
    session: Session,
    *,
    supplier_ids: Sequence[UUID],
    window_start: datetime,
    as_of_utc: datetime,
) -> dict[UUID, int]:
    qty_by_supplier: dict[UUID, int] = {sid: 0 for sid in supplier_ids}
    if not supplier_ids:
        return qty_by_supplier

    rows = session.execute(
        select(PurchaseReturn, PurchaseReturnLine)
        .join(PurchaseReturnLine, PurchaseReturnLine.return_id == PurchaseReturn.id)
        .where(
            PurchaseReturn.supplier_id.in_(supplier_ids),
            PurchaseReturn.status == "confirmed",
            PurchaseReturn.confirmed_at.is_not(None),
        )
    ).all()

    for return_row, return_line in rows:
        if return_row.confirmed_at is None:
            continue
        confirmed_utc = return_row.confirmed_at.astimezone(UTC)
        if window_start <= confirmed_utc <= as_of_utc:
            qty_by_supplier[return_row.supplier_id] += int(return_line.qty)
    return qty_by_supplier


def _compute_supplier_score(
    receipt_entries: Sequence[tuple[PurchaseReceipt, PurchaseReceiptLine, PurchaseOrderLine]],
    returned_qty: int,
) -> tuple[str, str | None, dict[str, Any]]:
    """按 90 UTC 日窗口与有分母权重归一公式计算单家供应商评分."""
    weighted_parts: list[tuple[str, Fraction, int]] = []

    total_rcpt_lines = len(receipt_entries)
    if total_rcpt_lines > 0:
        on_time_cnt = sum(
            1
            for receipt, _rcpt_line, po_line in receipt_entries
            if receipt.occurred_at.astimezone(UTC) <= po_line.expected_at.astimezone(UTC)
        )
        weighted_parts.append(("onTime", Fraction(on_time_cnt, total_rcpt_lines), _WEIGHT_ON_TIME))

    total_rcpt_qty = sum(int(rcpt_line.qty) for _receipt, rcpt_line, _po_line in receipt_entries)
    if total_rcpt_qty > 0:
        quality_ratio = max(Fraction(0), Fraction(1) - Fraction(returned_qty, total_rcpt_qty))
        weighted_parts.append(("quality", quality_ratio, _WEIGHT_QUALITY))

    prices_by_sku: dict[str, list[Fraction]] = {}
    for _receipt, rcpt_line, po_line in receipt_entries:
        po_qty = int(po_line.qty)
        if po_qty <= 0:
            continue
        unit_price = Fraction(to_amount_minor(po_line.base_line_amount), po_qty)
        prices_by_sku.setdefault(rcpt_line.internal_sku, []).append(unit_price)

    comparable_sku_ratios: list[Fraction] = []
    for sku_prices in prices_by_sku.values():
        if len(sku_prices) < 2:
            continue
        prev = sku_prices[-2]
        latest = sku_prices[-1]
        if latest <= 0:
            continue
        if latest <= prev:
            comparable_sku_ratios.append(Fraction(1))
        else:
            comparable_sku_ratios.append(max(Fraction(0), prev / latest))

    if comparable_sku_ratios:
        price_ratio = sum(comparable_sku_ratios, Fraction(0)) / len(comparable_sku_ratios)
        weighted_parts.append(("price", price_ratio, _WEIGHT_PRICE))

    factors_json: dict[str, Any] = {"windowDays": SCORE_WINDOW_DAYS}
    if not weighted_parts:
        return "insufficient_data", None, factors_json

    total_weight = sum(weight for _key, _ratio, weight in weighted_parts)
    weighted_sum = sum((ratio * weight for _key, ratio, weight in weighted_parts), Fraction(0))
    score_frac = weighted_sum * Fraction(100, total_weight)
    score_str = _format_fraction_4dp(score_frac)
    for key, ratio, _weight in weighted_parts:
        factors_json[key] = _format_fraction_4dp(ratio)
    return "scored", score_str, factors_json


def _execute_recalculate_supplier_scores(
    session: Session,
    principal: Principal,
    *,
    payload: SupplierScoreRecalculateInput,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    as_of_utc = now if payload.as_of is None else payload.as_of.astimezone(UTC)
    window_start = as_of_utc - timedelta(days=SCORE_WINDOW_DAYS)

    suppliers = list(
        session.scalars(
            select(Supplier)
            .where(Supplier.status.in_(SUPPLIER_ACTIVE_STATUSES))
            .order_by(Supplier.id.asc())
        )
    )
    supplier_ids = [supplier.id for supplier in suppliers]
    receipt_entries_by_supplier = _load_window_receipt_entries(
        session,
        supplier_ids=supplier_ids,
        window_start=window_start,
        as_of_utc=as_of_utc,
    )
    return_qty_by_supplier = _load_window_return_qty_by_supplier(
        session,
        supplier_ids=supplier_ids,
        window_start=window_start,
        as_of_utc=as_of_utc,
    )

    existing_stmt = select(SupplierScore).where(SupplierScore.supplier_id.in_(supplier_ids))
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        existing_stmt = existing_stmt.with_for_update()
    existing_by_supplier: dict[UUID, SupplierScore] = (
        {row.supplier_id: row for row in session.scalars(existing_stmt)} if supplier_ids else {}
    )

    before_items: list[dict[str, Any]] = []
    after_items: list[dict[str, Any]] = []
    pending_versions: list[tuple[SupplierScore, dict[str, Any] | None, dict[str, Any]]] = []
    scored_count = 0
    insufficient_count = 0

    for supplier in suppliers:
        status, score_str, factors_json = _compute_supplier_score(
            receipt_entries_by_supplier[supplier.id],
            return_qty_by_supplier[supplier.id],
        )
        if status == "scored":
            scored_count += 1
        else:
            insufficient_count += 1

        existing = existing_by_supplier.get(supplier.id)
        before_snapshot = None if existing is None else supplier_score_detail_dict(existing)
        if before_snapshot is not None:
            before_items.append(before_snapshot)

        if existing is None:
            score_row = SupplierScore(
                id=uuid4(),
                supplier_id=supplier.id,
                as_of=as_of_utc,
                period=SCORE_PERIOD_90D,
                status=status,
                score=score_str,
                factors_json=factors_json,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(score_row)
        else:
            existing.as_of = as_of_utc
            existing.period = SCORE_PERIOD_90D
            existing.status = status
            existing.score = score_str
            existing.factors_json = factors_json
            existing.version = int(existing.version) + 1
            existing.updated_at = now
            flag_modified(existing, "factors_json")
            score_row = existing

        session.flush()
        after_snapshot = supplier_score_detail_dict(score_row)
        after_items.append(after_snapshot)
        pending_versions.append((score_row, before_snapshot, after_snapshot))

    before_summary: dict[str, Any] = {
        "asOf": as_of_utc.isoformat(),
        "period": SCORE_PERIOD_90D,
        "items": before_items,
    }
    after_summary: dict[str, Any] = {
        "asOf": as_of_utc.isoformat(),
        "period": SCORE_PERIOD_90D,
        "supplierCount": len(after_items),
        "scoredCount": scored_count,
        "insufficientDataCount": insufficient_count,
        "items": after_items,
    }
    audit_payload = action_audit(before=before_summary, after=after_summary)
    audit_row = DefaultAuditRecorder(session).record(
        principal=principal,
        entity="SupplierScore",
        action="SupplierScore.recalculate",
        diff=audit_payload["diff"],
        request_id=request_id,
        tool_call_id=tool_call_id,
        reason=payload.reason,
    )

    for score_row, before_snapshot, after_snapshot in pending_versions:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="SupplierScore",
                entity_id=str(score_row.id),
                version=int(score_row.version),
                changed_at=now,
                actor_type="agent" if principal.is_agent else "human",
                actor_id=principal.user_id,
                on_behalf_of=principal.on_behalf_of,
                delegation_id=principal.delegation_id,
                run_id=principal.run_id,
                is_subagent=principal.is_subagent,
                channel=principal.channel,
                action_id="SupplierScore.recalculate",
                before_json=before_snapshot,
                after_json=after_snapshot,
                diff_json=None,
                audit_log_id=audit_row.id,
            )
        )

    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="supplier_score.recalculated",
            entity_type="SupplierScore",
            entity_id=str(audit_row.id),
            action_id="SupplierScore.recalculate",
            payload_json={
                "asOf": as_of_utc.isoformat(),
                "windowStart": window_start.isoformat(),
                "period": SCORE_PERIOD_90D,
                "supplierCount": len(after_items),
                "scoredCount": scored_count,
                "insufficientDataCount": insufficient_count,
                "auditLogId": str(audit_row.id),
            },
            created_at=now,
        )
    )
    session.flush()

    return {
        "id": str(audit_row.id),
        "status": "recalculated",
        "approvalId": None,
        "auditLogId": str(audit_row.id),
        "jobId": None,
        "asOf": as_of_utc.isoformat(),
        "period": SCORE_PERIOD_90D,
        "supplierCount": len(after_items),
        "scoredCount": scored_count,
        "insufficientDataCount": insufficient_count,
        "items": after_items,
    }


def recalculate_supplier_scores(
    session: Session,
    principal: Principal,
    payload: SupplierScoreRecalculateInput | None,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """重算全部已生效供应商 90 UTC 日评分 (low 风险, 支持幂等回放与 AI 直接执行)."""
    permission_service.require(principal, "supplier_scorecard:write")
    _check_proc_scopes(principal, permission_service, "SupplierScore")

    resolved_payload = SupplierScoreRecalculateInput() if payload is None else payload
    payload_data = (
        {}
        if payload is None
        else resolved_payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    )
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SupplierScore.recalculate",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    def business_action() -> dict[str, Any]:
        return _execute_recalculate_supplier_scores(
            session,
            principal,
            payload=resolved_payload,
            request_id=request_id,
            tool_call_id=tool_call_id,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="supplier_scorecard:write",
            risk_tier=RiskTier.LOW,
            action="SupplierScore.recalculate",
            entity="SupplierScore",
            entity_id=None,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


__all__ = [
    "SCORE_PERIOD_90D",
    "SCORE_WINDOW_DAYS",
    "SupplierScoreRecalculateInput",
    "list_supplier_scores",
    "recalculate_supplier_scores",
    "supplier_score_detail_dict",
]
