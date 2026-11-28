"""站内消息查询与已读标记领域服务及请求模型."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import EntityEvent, EntityVersion, Notification
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": Notification.created_at,
    "status": Notification.status,
    "kind": Notification.kind,
    "id": Notification.id,
}


class NotificationActionInput(CamelModel):
    """站内消息操作请求模型 (兼容 OpenAPI ActionInput, extra='forbid')."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_notify_scopes(principal: Principal, permission_service: PermissionService) -> None:
    """触发店铺与仓库范围校验, 拦截未实现维度为 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    permission_service.store_scope(principal, "Notification")
    permission_service.warehouse_scope(principal, "Notification")


def _require_effective_user_id(principal: Principal) -> UUID:
    user_id = principal.effective_user_id
    if user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    return user_id


def _parse_uuid(raw: str, *, message: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise not_found(message=message) from exc


def notification_message_dict(row: Notification) -> dict[str, Any]:
    """严格按 OpenAPI NotificationMessage (additionalProperties: false) 序列化."""
    record: dict[str, Any] = {
        "messageId": str(row.id),
        "kind": row.kind,
        "status": row.status,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
    }
    if row.ref_entity is not None and row.ref_entity != "":
        record["refEntity"] = row.ref_entity
    if row.ref_id is not None and row.ref_id != "":
        record["refId"] = row.ref_id
    return record


def _notification_audit_dict(row: Notification) -> dict[str, Any]:
    return {
        **notification_message_dict(row),
        "readAt": None if row.read_at is None else row.read_at.astimezone(UTC).isoformat(),
    }


def list_notify_messages(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前调用人自己的站内消息."""
    permission_service.require(principal, "notification:read")
    _check_notify_scopes(principal, permission_service)
    user_id = _require_effective_user_id(principal)

    statement = select(Notification).where(Notification.recipient_user_id == user_id)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                Notification.kind.ilike(pattern),
                Notification.status.ilike(pattern),
                Notification.ref_entity.ilike(pattern),
                Notification.ref_id.ilike(pattern),
            )
        )

    if sort is None or sort == "":
        ordering: tuple[Any, ...] = (Notification.created_at.desc(), Notification.id.desc())
    else:
        descending = sort.startswith("-")
        sort_key = sort[1:] if descending else sort
        if sort_key not in _SORT_COLUMNS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
        column = _SORT_COLUMNS[sort_key]
        ordering = (
            column.desc() if descending else column.asc(),
            Notification.id.desc() if descending else Notification.id.asc(),
        )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [notification_message_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _build_read_response(
    session: Session,
    message_id: UUID,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "Notification",
            EntityVersion.entity_id == str(message_id),
            EntityVersion.version == version_num,
        )
    )
    response: dict[str, Any] = {
        "id": str(message_id),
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


def mark_notify_message_read(
    session: Session,
    principal: Principal,
    message_id_raw: str,
    payload: NotificationActionInput | None,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """将本人名下的单条站内消息标记为已读 (low 风险, 他人或不存在一律 404)."""
    permission_service.require(principal, "notification:read")
    _check_notify_scopes(principal, permission_service)
    user_id = _require_effective_user_id(principal)

    message_id = _parse_uuid(message_id_raw, message="站内消息不存在")
    row = session.get(Notification, message_id)
    if row is None or row.recipient_user_id != user_id:
        raise not_found(message="站内消息不存在")

    resolved_payload = NotificationActionInput() if payload is None else payload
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
            action="Notification.read",
        )
        if replay is not None:
            return _build_read_response(session, row.id, cast(dict[str, Any], replay))

    def business_action() -> dict[str, Any]:
        stmt = select(Notification).where(
            Notification.id == message_id,
            Notification.recipient_user_id == user_id,
        )
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            stmt = stmt.with_for_update()
        locked = session.scalar(stmt)
        if locked is None:
            raise not_found(message="站内消息不存在")

        before = _notification_audit_dict(locked)
        if locked.status != "read":
            locked.status = "read"
            locked.read_at = _utc_now()
            session.flush()

        after = _notification_audit_dict(locked)
        return {
            "id": str(locked.id),
            "status": locked.status,
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:read",
            risk_tier=RiskTier.LOW,
            action="Notification.read",
            entity="Notification",
            entity_id=row.id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )

    return _build_read_response(session, row.id, dispatched)


def _execute_mark_all_read(
    session: Session,
    principal: Principal,
    *,
    user_id: UUID,
    payload: NotificationActionInput,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    now = _utc_now()
    stmt = (
        select(Notification)
        .where(
            Notification.recipient_user_id == user_id,
            Notification.status == "unread",
        )
        .order_by(Notification.created_at.asc(), Notification.id.asc())
    )
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    unread_rows = list(session.scalars(stmt))

    message_ids = [str(row.id) for row in unread_rows]
    for row in unread_rows:
        row.status = "read"
        row.read_at = now
    session.flush()

    audit_payload = action_audit(
        before={"unreadCount": len(unread_rows), "messageIds": message_ids},
        after={"unreadCount": 0, "readCount": len(unread_rows), "messageIds": message_ids},
    )
    audit_row = DefaultAuditRecorder(session).record(
        principal=principal,
        entity="Notification",
        action="Notification.read_all",
        diff=audit_payload["diff"],
        request_id=request_id,
        tool_call_id=tool_call_id,
        reason=payload.reason,
    )
    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="notification.read_all.done",
            entity_type="Notification",
            entity_id=str(audit_row.id),
            action_id="Notification.read_all",
            payload_json={
                "recipientUserId": str(user_id),
                "updatedCount": len(unread_rows),
                "messageIds": message_ids,
                "auditLogId": str(audit_row.id),
            },
            created_at=now,
        )
    )
    session.flush()

    return {
        "id": str(audit_row.id),
        "status": "read",
        "approvalId": None,
        "auditLogId": str(audit_row.id),
        "jobId": None,
        "updatedCount": len(unread_rows),
    }


def mark_all_notify_messages_read(
    session: Session,
    principal: Principal,
    payload: NotificationActionInput | None,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """将当前调用人名下全部未读消息批量标为已读 (low 风险, 写唯一 AuditLog 与汇总事件)."""
    permission_service.require(principal, "notification:read")
    _check_notify_scopes(principal, permission_service)
    user_id = _require_effective_user_id(principal)

    resolved_payload = NotificationActionInput() if payload is None else payload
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
            action="Notification.read_all",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    def business_action() -> dict[str, Any]:
        return _execute_mark_all_read(
            session,
            principal,
            user_id=user_id,
            payload=resolved_payload,
            request_id=request_id,
            tool_call_id=tool_call_id,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:read",
            risk_tier=RiskTier.LOW,
            action="Notification.read_all",
            entity="Notification",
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
    "NotificationActionInput",
    "list_notify_messages",
    "mark_all_notify_messages_read",
    "mark_notify_message_read",
    "notification_message_dict",
]
