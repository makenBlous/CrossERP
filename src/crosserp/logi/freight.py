"""头程运费核对领域服务、高风险审批生效回调与外部账单预期计算。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr
from sqlalchemy import String, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    EntityVersion,
    FreightCheck,
    RateCard,
    Shipment,
    ShipmentLine,
    Warehouse,
)
from crosserp.iam.scope import AllWarehouses, WarehouseScope
from crosserp.logi.shipments import _require_shipment_scope, _round_half_up_fraction
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

FREIGHT_CHECK_STATUSES = frozenset({"open", "matched", "disputed"})
FREIGHT_CHECK_SUBMIT_RESULTS = frozenset({"matched", "disputed"})

_FREIGHT_CHECK_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": FreightCheck.created_at,
    "updatedAt": FreightCheck.updated_at,
    "status": FreightCheck.status,
    "shipmentId": FreightCheck.shipment_id,
}


class FreightCheckSubmitInput(CamelModel):
    """运费核对差异提交审批请求。"""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    result: Literal["matched", "disputed"] | None = Field(default=None)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def freight_check_scopes(
    principal: Principal, permission_service: PermissionService
) -> WarehouseScope:
    """触发店铺与仓库范围解析, 拦截任意未实现维度为 403 SCOPE_DIMENSION_UNIMPLEMENTED。"""
    permission_service.store_scope(principal, "FreightCheck")
    return permission_service.warehouse_scope(principal, "FreightCheck")


def _parse_freight_check_uuid(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="运费核对单不存在") from exc


def _load_freight_check_and_shipment(
    session: Session, check_id: UUID, *, lock_row: bool
) -> tuple[FreightCheck, Shipment]:
    stmt = select(FreightCheck).where(FreightCheck.id == check_id)
    if lock_row and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="运费核对单不存在")
    shipment = session.get(Shipment, row.shipment_id)
    if shipment is None:
        raise not_found(message="关联头程运单不存在")
    return row, shipment


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (FreightCheck.created_at.desc(), FreightCheck.id.asc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _FREIGHT_CHECK_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _FREIGHT_CHECK_SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        FreightCheck.id.desc() if descending else FreightCheck.id.asc(),
    )


def _resolve_resolution_note(reason: str | None, comment: str | None) -> str | None:
    if reason is not None:
        cleaned_reason = reason.strip()
        if cleaned_reason != "":
            return cleaned_reason
    if comment is not None:
        cleaned_comment = comment.strip()
        if cleaned_comment != "":
            return cleaned_comment
    return None


def freight_check_dict(row: FreightCheck) -> dict[str, Any]:
    """序列化 FreightCheck 为包含 Money 万分位整数与 UTC ISO 时间的字典。"""
    return {
        "id": str(row.id),
        "shipmentId": str(row.shipment_id),
        "expected": {
            "amountMinor": to_amount_minor(row.expected_amount),
            "currency": row.expected_currency,
        },
        "billed": {
            "amountMinor": to_amount_minor(row.billed_amount),
            "currency": row.billed_currency,
        },
        "status": row.status,
        "resolutionNote": row.resolution_note,
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def ensure_freight_check_baseline_version(session: Session, row: FreightCheck) -> None:
    """按需补齐 FreightCheck 基线 EntityVersion, 避免缺版本行或仅运单录费同步后被误判版本冲突。"""
    max_ver = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == "FreightCheck",
            EntityVersion.entity_id == str(row.id),
        )
    )
    if max_ver is None or int(max_ver) < int(row.version):
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="FreightCheck",
                entity_id=str(row.id),
                version=int(row.version),
                changed_at=row.updated_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="FreightCheck.create",
                before_json=None,
                after_json=freight_check_dict(row),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def compute_expected_freight_for_shipment(
    session: Session,
    shipment: Shipment,
    *,
    currency: str,
) -> tuple[Decimal, str]:
    """按运单目的仓国家与承运商匹配最新同币种 qty 运价卡计算应付运费; 无匹配或价格带时回退 0。"""
    dest_wh = session.get(Warehouse, shipment.destination_warehouse_id)
    if dest_wh is None:
        return Decimal("0.0000"), currency
    rate_card = session.scalar(
        select(RateCard)
        .where(
            RateCard.carrier_id == shipment.carrier_id,
            RateCard.zone == dest_wh.country,
            RateCard.charge_basis == "qty",
            RateCard.currency == currency,
        )
        .order_by(RateCard.updated_at.desc(), RateCard.created_at.desc(), RateCard.id.desc())
        .limit(1)
    )
    if rate_card is None:
        return Decimal("0.0000"), currency
    lines = list(
        session.scalars(select(ShipmentLine).where(ShipmentLine.shipment_id == shipment.id))
    )
    total_qty = sum(line.qty for line in lines)
    matched_band = cast(dict[str, Any] | None, None)
    for band in rate_card.bands_json:
        min_inc = int(band["minInclusive"])
        in_upper = (
            "maxExclusive" not in band
            or band["maxExclusive"] is None
            or total_qty < int(band["maxExclusive"])
        )
        if total_qty >= min_inc and in_upper:
            matched_band = band
            break
    if matched_band is None:
        return Decimal("0.0000"), currency
    expected_minor = _round_half_up_fraction(
        Fraction(total_qty) * Fraction(str(matched_band["unitPrice"])) * 10000
    )
    return Decimal(expected_minor).scaleb(-4), rate_card.currency


def _format_freight_check_action_response(
    session: Session,
    check_id: UUID,
    fallback_version: int,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    if dispatched["applied"] is False:
        return {
            "id": str(check_id),
            "status": str(dispatched["status"]),
            "version": fallback_version,
            "approvalId": str(dispatched["approvalId"]),
            "jobId": None,
            "applied": False,
        }

    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "FreightCheck",
            EntityVersion.entity_id == str(check_id),
            EntityVersion.version == version_num,
        )
    )
    approval_id: Any = None
    if "approvalId" in dispatched:
        approval_id = dispatched["approvalId"]
    response: dict[str, Any] = {
        "id": str(check_id),
        "status": str(dispatched["status"]),
        "version": version_num,
        "approvalId": approval_id,
        "jobId": None,
        "applied": True,
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    return response


def list_freight_checks(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """按关联头程运单的双仓范围分页查询运费核对单。"""
    permission_service.require(principal, "shipment:read")
    w_scope = freight_check_scopes(principal, permission_service)

    statement = select(FreightCheck).join(Shipment, FreightCheck.shipment_id == Shipment.id)
    if isinstance(w_scope, AllWarehouses):
        pass
    elif not w_scope:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        statement = statement.where(
            Shipment.origin_warehouse_id.in_(w_scope),
            Shipment.destination_warehouse_id.in_(w_scope),
        )

    if q is not None and q != "":
        pattern = f"%{q}%"
        predicates: list[Any] = [
            FreightCheck.status.ilike(pattern),
            FreightCheck.resolution_note.ilike(pattern),
            sa_cast(FreightCheck.shipment_id, String).ilike(pattern),
        ]
        q_uuid = cast(UUID | None, None)
        try:
            q_uuid = UUID(q.strip())
        except ValueError:
            q_uuid = None
        if q_uuid is not None:
            predicates.append(FreightCheck.shipment_id == q_uuid)
        statement = statement.where(or_(*predicates))

    ordering = _resolve_ordering(sort)
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [freight_check_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _execute_freight_check_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    check_id: UUID,
    *,
    expected_version: int,
    requested_result: str | None,
    resolution_note: str | None,
) -> dict[str, Any]:
    w_scope = freight_check_scopes(principal, permission_service)
    row, shipment = _load_freight_check_and_shipment(session, check_id, lock_row=True)
    _require_shipment_scope(
        w_scope,
        shipment.origin_warehouse_id,
        shipment.destination_warehouse_id,
        for_read=False,
    )
    if row.status != "open":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "只有 open 状态的运费核对单可以提交审批",
            details={"freightCheckId": str(row.id), "status": row.status},
            status_code=409,
        )
    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
            status_code=409,
        )

    if requested_result is not None:
        if requested_result not in FREIGHT_CHECK_SUBMIT_RESULTS:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "result 仅允许 matched 或 disputed",
                status_code=422,
            )
        target_status = requested_result
    elif (
        to_amount_minor(row.expected_amount) == to_amount_minor(row.billed_amount)
        and row.expected_currency == row.billed_currency
    ):
        target_status = "matched"
    else:
        target_status = "disputed"

    before = freight_check_dict(row)
    now = datetime.now(UTC)
    row.status = target_status
    row.resolution_note = resolution_note
    row.version += 1
    row.updated_at = now
    session.flush()
    after = freight_check_dict(row)
    return {**after, **action_audit(before=before, after=after)}


def submit_freight_check(
    session: Session,
    principal: Principal,
    freight_check_id_raw: str,
    payload: FreightCheckSubmitInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交运费核对差异审批 (high 风险, 审批生效前状态与版本保持不变)。"""
    permission_service.require(principal, "shipment:write")
    w_scope = freight_check_scopes(principal, permission_service)

    check_id = _parse_freight_check_uuid(freight_check_id_raw)
    row, shipment = _load_freight_check_and_shipment(session, check_id, lock_row=False)
    _require_shipment_scope(
        w_scope,
        shipment.origin_warehouse_id,
        shipment.destination_warehouse_id,
        for_read=False,
    )

    payload_body = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    payload_data: dict[str, Any] = {
        "freightCheckId": str(row.id),
        **payload_body,
    }

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="FreightCheck.submit",
        )
        if replay is not None:
            return _format_freight_check_action_response(
                session,
                row.id,
                payload.expected_version,
                cast(dict[str, Any], replay),
            )

    if row.status != "open":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "只有 open 状态的运费核对单可以提交审批",
            details={"freightCheckId": str(row.id), "status": row.status},
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
            status_code=409,
        )

    ensure_freight_check_baseline_version(session, row)
    resolution_note = _resolve_resolution_note(payload.reason, payload.comment)

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:write",
            risk_tier=RiskTier.HIGH,
            action="FreightCheck.submit",
            entity="FreightCheck",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_freight_check_submit(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
                requested_result=payload.result,
                resolution_note=resolution_note,
            ),
        ),
    )
    return _format_freight_check_action_response(session, row.id, row.version, dispatched)


def freight_check_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与校验的当前运费核对单版本号读取。"""
    row = session.get(FreightCheck, UUID(entity_id))
    if row is None:
        raise not_found(message="运费核对单不存在")
    return int(row.version)


def apply_freight_check_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 FreightCheck.submit 状态迁移与落库。"""
    effect_payload = effect["payload"]
    requested_result = effect_payload.get("result")
    raw_reason = effect_payload.get("reason")
    raw_comment = effect_payload.get("comment")
    resolution_note = _resolve_resolution_note(raw_reason, raw_comment)
    return _execute_freight_check_submit(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
        requested_result=None if requested_result is None else str(requested_result),
        resolution_note=resolution_note,
    )


register_effect("FreightCheck.submit", apply_freight_check_submit, freight_check_version)

__all__ = [
    "FREIGHT_CHECK_STATUSES",
    "FREIGHT_CHECK_SUBMIT_RESULTS",
    "FreightCheckSubmitInput",
    "apply_freight_check_submit",
    "compute_expected_freight_for_shipment",
    "ensure_freight_check_baseline_version",
    "freight_check_dict",
    "freight_check_scopes",
    "freight_check_version",
    "list_freight_checks",
    "submit_freight_check",
]
