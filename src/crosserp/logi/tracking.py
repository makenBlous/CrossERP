"""物流追踪领域服务: 列表查询(双仓范围)、白名单状态归类(low)与订单异常自动联动."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr
from sqlalchemy import String, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import EntityVersion, OrderException, SalesOrder, Shipment, TrackingEvent
from crosserp.iam.scope import AllWarehouses, WarehouseScope
from crosserp.logi.shipments import _require_shipment_scope
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

TRACKING_TAG_WHITELIST: frozenset[str] = frozenset(
    {"normal", "delay", "lost", "returned", "customs_hold", "damaged"}
)
TRACKING_EXCEPTION_TAGS: frozenset[str] = frozenset({"delay", "lost", "returned"})

_ACTIVE_EXCEPTION_STATUSES = ("open", "tagged")

_SORT_COLUMNS: dict[str, Any] = {
    "occurredAt": TrackingEvent.occurred_at,
    "createdAt": TrackingEvent.created_at,
    "status": TrackingEvent.status,
    "shipmentId": TrackingEvent.shipment_id,
}


class TrackingClassifyInput(CamelModel):
    """物流轨迹状态归类请求模型 (对应 OpenAPI ActionInput 扩展白名单 tags)."""

    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)
    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    tags: list[StrictStr] | None = Field(default=None, max_length=20)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def tracking_scopes(principal: Principal, permission_service: PermissionService) -> WarehouseScope:
    """触发 TrackingEvent 的店铺与仓库双维范围解析, 拦截未实现维度为 403."""
    permission_service.store_scope(principal, "TrackingEvent")
    return permission_service.warehouse_scope(principal, "TrackingEvent")


def _parse_tracking_uuid(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="物流追踪事件不存在") from exc


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (TrackingEvent.occurred_at.desc(), TrackingEvent.id.asc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    col = _SORT_COLUMNS[key]
    return (
        col.desc() if descending else col.asc(),
        TrackingEvent.id.desc() if descending else TrackingEvent.id.asc(),
    )


def tracking_event_dict(row: TrackingEvent) -> dict[str, Any]:
    """将 TrackingEvent ORM 记录序列化为 OpenAPI camelCase 字典."""
    occurred_iso = row.occurred_at.astimezone(UTC).isoformat()
    return {
        "id": str(row.id),
        "shipmentId": str(row.shipment_id),
        "at": occurred_iso,
        "occurredAt": occurred_iso,
        "status": row.status,
        "location": row.location,
        "tags": list(row.tags_json),
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def ensure_tracking_baseline_version(session: Session, row: TrackingEvent) -> None:
    """为 depart/arrive 或种子写入的追踪事件补齐基线 EntityVersion, 避免版本号从 0 起算."""
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "TrackingEvent",
            EntityVersion.entity_id == str(row.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="TrackingEvent",
                entity_id=str(row.id),
                version=int(row.version),
                changed_at=row.created_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="TrackingEvent.create",
                before_json=None,
                after_json=tracking_event_dict(row),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def normalize_tracking_tags(raw_tags: list[str]) -> list[str]:
    """校验标签闭集白名单并去重保序."""
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw_tags:
        token = item.strip()
        if not token:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "标签内容不能为空白",
                details={"field": "tags"},
                status_code=422,
            )
        if token not in TRACKING_TAG_WHITELIST:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"轨迹归类标签不在白名单内: {token}",
                details={"field": "tags", "tag": token},
                status_code=422,
            )
        if token not in seen:
            seen.add(token)
            normalized.append(token)
    return normalized


def _parse_classify_tags(payload: TrackingClassifyInput) -> list[str]:
    if payload.tags is not None:
        if not payload.tags:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "归类标签列表不能为空",
                details={"field": "tags"},
                status_code=422,
            )
        return normalize_tracking_tags(list(payload.tags))

    if payload.comment is not None:
        parts = [part for part in re.split(r"[\s,\uFF0C]+", payload.comment.strip()) if part]
        if parts:
            return normalize_tracking_tags(parts)

    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        "必须提供有效的白名单 tags 或 comment 归类标签",
        details={"field": "tags"},
        status_code=422,
    )


def _format_classify_response(
    session: Session,
    tracking_id: UUID,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "TrackingEvent",
            EntityVersion.entity_id == str(tracking_id),
            EntityVersion.version == version_num,
        )
    )
    response: dict[str, Any] = {
        "id": str(tracking_id),
        "shipmentId": str(dispatched["shipmentId"]),
        "at": str(dispatched["at"]),
        "occurredAt": str(dispatched["occurredAt"]),
        "status": str(dispatched["status"]),
        "location": str(dispatched["location"]),
        "tags": list(dispatched["tags"]),
        "version": version_num,
        "createdExceptionIds": list(dispatched["createdExceptionIds"]),
        "approvalId": None,
        "jobId": None,
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    if "undoId" in dispatched:
        response["undoId"] = dispatched["undoId"]
    return response


def list_tracking_events(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """按关联头程运单的双仓范围分页查询物流追踪事件."""
    permission_service.require(principal, "shipment:read")
    w_scope = tracking_scopes(principal, permission_service)

    statement = select(TrackingEvent).join(Shipment, TrackingEvent.shipment_id == Shipment.id)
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
        statement = statement.where(
            or_(
                TrackingEvent.status.ilike(pattern),
                TrackingEvent.location.ilike(pattern),
                sa_cast(TrackingEvent.shipment_id, String).ilike(pattern),
            )
        )

    ordering = _resolve_ordering(sort)
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [tracking_event_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def classify_tracking_event(
    session: Session,
    principal: Principal,
    tracking_id_raw: str,
    payload: TrackingClassifyInput | None,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """白名单归类物流轨迹(low 风险, AI L3 直接执行)并幂等联动创建订单异常."""
    permission_service.require(principal, "shipment:write")
    w_scope = tracking_scopes(principal, permission_service)

    tracking_id = _parse_tracking_uuid(tracking_id_raw)
    row = session.get(TrackingEvent, tracking_id)
    if row is None:
        raise not_found(message="物流追踪事件不存在")
    shipment = session.get(Shipment, row.shipment_id)
    if shipment is None:
        raise not_found(message="关联头程运单不存在")

    _require_shipment_scope(
        w_scope,
        shipment.origin_warehouse_id,
        shipment.destination_warehouse_id,
        for_read=False,
    )

    resolved_payload = TrackingClassifyInput() if payload is None else payload
    normalized_tags = _parse_classify_tags(resolved_payload)
    payload_body = resolved_payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    payload_data = {
        "trackingId": str(row.id),
        "tags": normalized_tags,
        **payload_body,
    }

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="TrackingEvent.classify",
        )
        if replay is not None:
            return _format_classify_response(session, row.id, cast(dict[str, Any], replay))

    if (
        resolved_payload.expected_version is not None
        and resolved_payload.expected_version != row.version
    ):
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={
                "expectedVersion": resolved_payload.expected_version,
                "actualVersion": row.version,
            },
            status_code=409,
        )

    ensure_tracking_baseline_version(session, row)

    def business_action() -> dict[str, Any]:
        stmt = select(TrackingEvent).where(TrackingEvent.id == tracking_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="物流追踪事件不存在")

        now = datetime.now(UTC)
        before = {
            "exists": True,
            "shipmentId": str(locked.shipment_id),
            "occurredAt": locked.occurred_at.astimezone(UTC).isoformat(),
            "status": locked.status,
            "location": locked.location,
            "tags": list(locked.tags_json),
            "version": int(locked.version),
        }
        locked.tags_json = list(normalized_tags)
        flag_modified(locked, "tags_json")
        locked.version += 1
        locked.updated_at = now
        session.flush()

        created_exception_ids: list[str] = []
        exception_tags = [tag for tag in normalized_tags if tag in TRACKING_EXCEPTION_TAGS]
        if exception_tags:
            linked_orders = list(
                session.scalars(
                    select(SalesOrder)
                    .where(SalesOrder.shipment_id == shipment.id)
                    .order_by(SalesOrder.created_at.asc(), SalesOrder.id.asc())
                )
            )
            for order in linked_orders:
                for tag in exception_tags:
                    existing_exc = session.scalar(
                        select(OrderException.id).where(
                            OrderException.order_id == order.id,
                            OrderException.kind == tag,
                            OrderException.status.in_(_ACTIVE_EXCEPTION_STATUSES),
                        )
                    )
                    if existing_exc is None:
                        new_exc = OrderException(
                            id=uuid4(),
                            order_id=order.id,
                            store_id=order.store_id,
                            warehouse_id=order.warehouse_id,
                            kind=tag,
                            status="open",
                            tags_json=[tag],
                            resolution_note=None,
                            version=1,
                            created_at=now,
                            updated_at=now,
                        )
                        session.add(new_exc)
                        session.flush()
                        created_exception_ids.append(str(new_exc.id))

        after = {
            **tracking_event_dict(locked),
            "createdExceptionIds": created_exception_ids,
        }
        return {
            **after,
            "undo": {
                "action": "TrackingEvent.revert_classify",
                "entityId": str(locked.id),
                "payload": {
                    "permission": "shipment:write",
                    "before": before,
                },
            },
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:write",
            risk_tier=RiskTier.LOW,
            action="TrackingEvent.classify",
            entity="TrackingEvent",
            entity_id=row.id,
            payload=payload_data,
            expected_version=resolved_payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _format_classify_response(session, row.id, dispatched)


__all__ = [
    "TRACKING_EXCEPTION_TAGS",
    "TRACKING_TAG_WHITELIST",
    "TrackingClassifyInput",
    "classify_tracking_event",
    "ensure_tracking_baseline_version",
    "list_tracking_events",
    "normalize_tracking_tags",
    "tracking_event_dict",
    "tracking_scopes",
]
