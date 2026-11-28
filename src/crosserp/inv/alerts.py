"""库存预警计算、查询与低风险确认服务."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from datetime import timezone as fixed_timezone
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, StrictInt, StrictStr
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import (
    Batch,
    EntityEvent,
    EntityVersion,
    InventoryAlert,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    StockBalance,
    Warehouse,
)
from crosserp.iam.scope import (
    AllWarehouses,
    WarehouseScope,
    apply_warehouse_scope,
    warehouse_contains,
)
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal


def _beijing_timezone() -> tzinfo:
    """返回北京时间(Asia/Shanghai); 无 IANA tzdata 时使用固定 UTC+8."""
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return fixed_timezone(timedelta(hours=8), "Asia/Shanghai")


_BEIJING_TZ = _beijing_timezone()
_NEAR_EXPIRY_DAYS = 30
_OVERSTOCK_MULTIPLIER = 3
_ALERT_KINDS = frozenset({"below_safety", "overstock", "near_expiry"})
_ALERT_STATUSES = frozenset({"open", "acked"})

_EVENT_BY_KIND: dict[str, str] = {
    "below_safety": "inventory.below_safety",
    "near_expiry": "inventory.batch.near_expiry",
    "overstock": "inventory.overstock",
}

_SORT_COLUMNS: dict[str, Any] = {
    "id": InventoryAlert.id,
    "warehouseId": InventoryAlert.warehouse_id,
    "internalSku": InventoryAlert.internal_sku,
    "kind": InventoryAlert.kind,
    "status": InventoryAlert.status,
    "currentQty": InventoryAlert.current_qty,
    "thresholdQty": InventoryAlert.threshold_qty,
    "expiresAt": InventoryAlert.expires_at,
    "ackedAt": InventoryAlert.acked_at,
    "version": InventoryAlert.version,
    "createdAt": InventoryAlert.created_at,
    "updatedAt": InventoryAlert.updated_at,
}


@dataclass(frozen=True, slots=True)
class ReadySafetyTarget:
    """已就绪补货计划行提供的安全库存输入 (复用 07 C-5.2 口径)."""

    warehouse_id: UUID
    internal_sku: str
    daily_scaled: int
    safety_days: int


@dataclass(frozen=True, slots=True)
class _AlertCandidate:
    warehouse_id: UUID
    internal_sku: str
    batch_id: UUID | None
    batch_key: str
    kind: str
    current_qty: int
    threshold_qty: int | None
    expires_at: date | None


class InventoryAlertAckRequest(CamelModel):
    """库存预警确认请求模型 (对应 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _parse_path_uuid(raw: str, *, message: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _require_alert_scope(
    scope: WarehouseScope,
    warehouse_id: UUID,
    *,
    for_read: bool,
) -> None:
    if isinstance(scope, AllWarehouses) or warehouse_contains(scope, warehouse_id):
        return
    if for_read:
        raise not_found(message="库存预警不存在")
    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")


def compute_safety_qty(daily_scaled: int, safety_days: int) -> int:
    """按 07 C-5.2 全整数四舍五入计算安全库存: round_half_up(daily_scaled * safety_days / 10000)."""
    if daily_scaled < 0 or safety_days < 0:
        raise ValueError("daily_scaled 与 safety_days 不能为负数")
    return (daily_scaled * safety_days + 5000) // 10000


def inventory_alert_dict(row: InventoryAlert) -> dict[str, Any]:
    """序列化库存预警记录为 camelCase 字典, 所有时间输出 UTC ISO-8601."""
    return {
        "id": str(row.id),
        "warehouseId": str(row.warehouse_id),
        "internalSku": row.internal_sku,
        "batchId": None if row.batch_id is None else str(row.batch_id),
        "kind": row.kind,
        "status": row.status,
        "currentQty": row.current_qty,
        "thresholdQty": row.threshold_qty,
        "expiresAt": None if row.expires_at is None else row.expires_at.isoformat(),
        "ackedBy": None if row.acked_by is None else str(row.acked_by),
        "ackedAt": None if row.acked_at is None else row.acked_at.astimezone(UTC).isoformat(),
        "version": row.version,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _sellable_available_map(
    session: Session,
    targets: Sequence[ReadySafetyTarget],
) -> dict[tuple[UUID, str], int]:
    """按 07 C-5.1 统计非在途仓且可售现货可用量 sum(on_hand - reserved)."""
    if not targets:
        return {}
    wh_ids = sorted({item.warehouse_id for item in targets}, key=str)
    skus = sorted({item.internal_sku for item in targets})
    avail_expr = func.sum(StockBalance.on_hand - StockBalance.reserved)
    rows = session.execute(
        select(
            StockBalance.warehouse_id,
            StockBalance.internal_sku,
            avail_expr,
        )
        .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
        .where(
            Warehouse.kind != "transit",
            StockBalance.is_sellable.is_(True),
            StockBalance.warehouse_id.in_(wh_ids),
            StockBalance.internal_sku.in_(skus),
        )
        .group_by(StockBalance.warehouse_id, StockBalance.internal_sku)
    ).all()
    result: dict[tuple[UUID, str], int] = {
        (item.warehouse_id, item.internal_sku): 0 for item in targets
    }
    for row in rows:
        result[(row.warehouse_id, row.internal_sku)] = int(row[2])
    return result


def _upsert_alert(
    session: Session,
    candidate: _AlertCandidate,
    *,
    now: datetime,
) -> InventoryAlert:
    existing = session.scalar(
        select(InventoryAlert).where(
            InventoryAlert.warehouse_id == candidate.warehouse_id,
            InventoryAlert.internal_sku == candidate.internal_sku,
            InventoryAlert.batch_key == candidate.batch_key,
            InventoryAlert.kind == candidate.kind,
        )
    )
    if existing is not None:
        changed = (
            existing.current_qty != candidate.current_qty
            or existing.threshold_qty != candidate.threshold_qty
            or existing.expires_at != candidate.expires_at
        )
        if changed:
            existing.current_qty = candidate.current_qty
            existing.threshold_qty = candidate.threshold_qty
            existing.expires_at = candidate.expires_at
            existing.updated_at = now
            session.flush()
        return existing

    alert_id = uuid4()
    row = InventoryAlert(
        id=alert_id,
        warehouse_id=candidate.warehouse_id,
        internal_sku=candidate.internal_sku,
        batch_id=candidate.batch_id,
        batch_key=candidate.batch_key,
        kind=candidate.kind,
        status="open",
        current_qty=candidate.current_qty,
        threshold_qty=candidate.threshold_qty,
        expires_at=candidate.expires_at,
        acked_by=None,
        acked_at=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()

    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type="InventoryAlert",
            entity_id=str(row.id),
            version=1,
            changed_at=now,
            actor_type="human",
            actor_id=None,
            on_behalf_of=None,
            delegation_id=None,
            run_id=None,
            is_subagent=False,
            channel="system",
            action_id="InventoryAlert.evaluate",
            before_json=None,
            after_json=inventory_alert_dict(row),
            diff_json=None,
            audit_log_id=None,
        )
    )
    session.add(
        EntityEvent(
            id=uuid4(),
            event_type=_EVENT_BY_KIND[candidate.kind],
            entity_type="InventoryAlert",
            entity_id=str(row.id),
            action_id="InventoryAlert.evaluate",
            payload_json=inventory_alert_dict(row),
            created_at=now,
        )
    )
    session.flush()
    return row


def evaluate_inventory_alerts(
    session: Session,
    *,
    as_of: datetime,
    ready_safety_targets: Sequence[ReadySafetyTarget],
) -> list[InventoryAlert]:
    """评估并落地安全库存(below_safety/overstock)与 30 天临期(near_expiry)预警.

    - 安全库存与积压仅在显式传入 ready_safety_targets 时触发, 无目标时绝不猜测安全库存.
    - 30 天临期预警基于北京时间(Asia/Shanghai)自然日独立生效, 仅覆盖有有效期且 on_hand > 0 的批次.
    - 已存在的 acked 预警维持 acked 状态不重置, 仅同步更新数量与阈值字段.
    """
    now = as_of.astimezone(UTC)
    beijing_today = as_of.astimezone(_BEIJING_TZ).date()

    deduped_candidates: dict[tuple[UUID, str, str, str], _AlertCandidate] = {}

    if ready_safety_targets:
        targets_by_key: dict[tuple[UUID, str], ReadySafetyTarget] = {}
        for target in ready_safety_targets:
            targets_by_key[(target.warehouse_id, target.internal_sku)] = target

        available_map = _sellable_available_map(session, list(targets_by_key.values()))
        for key in sorted(targets_by_key, key=lambda pair: (str(pair[0]), pair[1])):
            target = targets_by_key[key]
            safety_qty = compute_safety_qty(target.daily_scaled, target.safety_days)
            available_qty = available_map[key]
            if available_qty < safety_qty:
                candidate = _AlertCandidate(
                    warehouse_id=target.warehouse_id,
                    internal_sku=target.internal_sku,
                    batch_id=None,
                    batch_key="",
                    kind="below_safety",
                    current_qty=available_qty,
                    threshold_qty=safety_qty,
                    expires_at=None,
                )
                deduped_candidates[
                    (target.warehouse_id, target.internal_sku, "", "below_safety")
                ] = candidate
            elif safety_qty > 0 and available_qty > safety_qty * _OVERSTOCK_MULTIPLIER:
                candidate = _AlertCandidate(
                    warehouse_id=target.warehouse_id,
                    internal_sku=target.internal_sku,
                    batch_id=None,
                    batch_key="",
                    kind="overstock",
                    current_qty=available_qty,
                    threshold_qty=safety_qty * _OVERSTOCK_MULTIPLIER,
                    expires_at=None,
                )
                deduped_candidates[(target.warehouse_id, target.internal_sku, "", "overstock")] = (
                    candidate
                )

    batch_rows = session.execute(
        select(StockBalance, Batch)
        .join(Batch, Batch.id == StockBalance.batch_id)
        .where(Batch.expires_at.is_not(None), StockBalance.on_hand > 0)
        .order_by(
            StockBalance.warehouse_id.asc(),
            StockBalance.internal_sku.asc(),
            StockBalance.batch_key.asc(),
        )
    ).all()
    for balance, batch in batch_rows:
        if batch.expires_at is None:
            continue
        days_remaining = (batch.expires_at - beijing_today).days
        if days_remaining <= _NEAR_EXPIRY_DAYS:
            batch_key = str(batch.id)
            candidate = _AlertCandidate(
                warehouse_id=balance.warehouse_id,
                internal_sku=balance.internal_sku,
                batch_id=batch.id,
                batch_key=batch_key,
                kind="near_expiry",
                current_qty=balance.on_hand,
                threshold_qty=_NEAR_EXPIRY_DAYS,
                expires_at=batch.expires_at,
            )
            deduped_candidates[
                (balance.warehouse_id, balance.internal_sku, batch_key, "near_expiry")
            ] = candidate

    results: list[InventoryAlert] = []
    for candidate in deduped_candidates.values():
        results.append(_upsert_alert(session, candidate, now=now))
    return results


def list_inventory_alerts(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    kind: str | None,
    status: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """刷新实时临期预警并按调用人仓库数据范围分页返回预警列表."""
    permission_service.require(principal, "stock_ledger:read")
    scope = permission_service.warehouse_scope(principal, "InventoryAlert")
    if kind is not None and kind not in _ALERT_KINDS:
        raise APIError(ErrorCode.VALIDATION_FAILED, "kind 参数不支持", status_code=422)
    if status is not None and status not in _ALERT_STATUSES:
        raise APIError(ErrorCode.VALIDATION_FAILED, "status 参数不支持", status_code=422)

    if isinstance(scope, AllWarehouses):
        statement = apply_warehouse_scope(
            select(InventoryAlert), InventoryAlert.warehouse_id, scope
        )
    elif len(scope) == 0:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        statement = apply_warehouse_scope(
            select(InventoryAlert), InventoryAlert.warehouse_id, scope
        )

    latest_plan_id = session.scalar(
        select(ReplenishmentPlan.id)
        .where(ReplenishmentPlan.status == "ready")
        .order_by(ReplenishmentPlan.created_at.desc(), ReplenishmentPlan.id.desc())
        .limit(1)
    )
    targets: list[ReadySafetyTarget] = []
    if latest_plan_id is not None:
        line_stmt = apply_warehouse_scope(
            select(ReplenishmentPlanLine).where(ReplenishmentPlanLine.plan_id == latest_plan_id),
            ReplenishmentPlanLine.warehouse_id,
            scope,
        )
        plan_lines = list(
            session.scalars(
                line_stmt.order_by(
                    ReplenishmentPlanLine.warehouse_id.asc(),
                    ReplenishmentPlanLine.internal_sku.asc(),
                )
            )
        )
        targets = [
            ReadySafetyTarget(
                warehouse_id=line.warehouse_id,
                internal_sku=line.internal_sku,
                daily_scaled=int(line.daily_scaled),
                safety_days=int(line.safety_days),
            )
            for line in plan_lines
        ]

    evaluate_inventory_alerts(session, as_of=_utc_now(), ready_safety_targets=targets)
    if kind is not None:
        statement = statement.where(InventoryAlert.kind == kind)
    if status is not None:
        statement = statement.where(InventoryAlert.status == status)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                InventoryAlert.internal_sku.ilike(pattern),
                InventoryAlert.kind.ilike(pattern),
                InventoryAlert.status.ilike(pattern),
            )
        )

    if sort is None:
        ordering: tuple[Any, ...] = (InventoryAlert.created_at.desc(), InventoryAlert.id.desc())
    else:
        descending = sort.startswith("-")
        sort_key = sort[1:] if descending else sort
        if sort_key not in _SORT_COLUMNS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
        column = _SORT_COLUMNS[sort_key]
        ordering = (
            column.desc() if descending else column.asc(),
            InventoryAlert.id.desc() if descending else InventoryAlert.id.asc(),
        )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [inventory_alert_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def ack_inventory_alert(
    session: Session,
    principal: Principal,
    alert_id_raw: str,
    payload: InventoryAlertAckRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """确认/已读库存预警 (low 风险, stock_ledger:read 权限, 只改 open -> acked)."""
    permission_service.require(principal, "stock_ledger:read")
    scope = permission_service.warehouse_scope(principal, "InventoryAlert")
    alert_id = _parse_path_uuid(alert_id_raw, message="库存预警不存在")
    row = session.get(InventoryAlert, alert_id)
    if row is None:
        raise not_found(message="库存预警不存在")
    _require_alert_scope(scope, row.warehouse_id, for_read=False)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)

    def business_action() -> dict[str, Any]:
        stmt = select(InventoryAlert).where(InventoryAlert.id == alert_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="库存预警不存在")
        if locked.status != "open":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅未确认状态的预警可确认",
                status_code=409,
            )

        before = inventory_alert_dict(locked)
        now = _utc_now()
        locked.status = "acked"
        locked.acked_by = principal.effective_user_id
        locked.acked_at = now
        locked.updated_at = now
        locked.version += 1
        session.flush()

        after = inventory_alert_dict(locked)
        return {**after, **action_audit(before=before, after=after)}

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_ledger:read",
            risk_tier=RiskTier.LOW,
            action="InventoryAlert.ack",
            entity="InventoryAlert",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )

    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "InventoryAlert",
            EntityVersion.entity_id == str(row.id),
            EntityVersion.version == version_num,
        )
    )
    response: dict[str, Any] = {
        "id": str(row.id),
        "status": str(dispatched["status"]),
        "version": version_num,
        "approvalId": None,
        "jobId": None,
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    if "undoId" in dispatched:
        response["undoId"] = dispatched["undoId"]
    return response


__all__ = [
    "InventoryAlertAckRequest",
    "ReadySafetyTarget",
    "ack_inventory_alert",
    "compute_safety_qty",
    "evaluate_inventory_alerts",
    "inventory_alert_dict",
    "list_inventory_alerts",
]
