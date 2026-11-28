"""站内消息 JSON API (对应 OpenAPI 3 个站内消息端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.notify.messages import (
    NotificationActionInput,
    list_notify_messages,
    mark_all_notify_messages_read,
    mark_notify_message_read,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["通知与IM插件"])


@router.get("/notify/messages")
@api_endpoint(
    entity="Notification",
    action="Notification.list",
    permission="notification:read",
    risk_tier="none",
    idempotency="none",
)
def get_notify_messages(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前调用人自己的站内消息."""
    with Session(request.app.state.database_engine) as session:
        return list_notify_messages(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/notify/messages/read-all", status_code=200)
@api_endpoint(
    entity="Notification",
    action="Notification.read_all",
    permission="notification:read",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_notify_messages_read_all(
    request: Request,
    body: NotificationActionInput | None = Body(default=None),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """将当前调用人名下全部未读站内消息标记为已读 (200, low 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return mark_all_notify_messages_read(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/notify/messages/{id}/read", status_code=200)
@api_endpoint(
    entity="Notification",
    action="Notification.read",
    permission="notification:read",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_notify_messages_by_id_read(
    request: Request,
    id: str = Path(...),
    body: NotificationActionInput | None = Body(default=None),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """将本人名下的单条站内消息标记为已读 (200, low 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return mark_notify_message_read(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


__all__ = [
    "get_notify_messages",
    "post_notify_messages_by_id_read",
    "post_notify_messages_read_all",
    "router",
]
