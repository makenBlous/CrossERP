"""通知订阅、规则与渠道配置 JSON API (对应 OpenAPI 9 个端点)."""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body.
# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.notify.settings import (
    NotifyChannelCreateInput,
    NotifyChannelTestInput,
    NotifyChannelUpdateInput,
    NotifyRuleUpdateInput,
    SubscriptionUpdateInput,
    create_notify_channel,
    list_channel_plugins,
    list_notify_channels,
    list_notify_rules,
    list_subscriptions,
    test_notify_channel,
    update_notify_channel,
    update_notify_rule,
    update_subscriptions,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["通知与IM插件"])


@router.get("/notify/subscriptions")
@api_endpoint(
    entity="Subscription",
    action="Subscription.list",
    permission="notification:read",
    risk_tier="none",
    idempotency="none",
)
def get_notify_subscriptions(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询当前调用人自己的订阅列表及集合版本."""
    with Session(request.app.state.database_engine) as session:
        return list_subscriptions(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.put("/notify/subscriptions", status_code=200)
@api_endpoint(
    entity="Subscription",
    action="Subscription.update",
    permission="notification:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_notify_subscriptions(
    request: Request,
    body: SubscriptionUpdateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """整体保存当前调用人订阅列表 (200, critical 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return update_subscriptions(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/notify/rules")
@api_endpoint(
    entity="NotifyRule",
    action="NotifyRule.list",
    permission="notification:read",
    risk_tier="none",
    idempotency="none",
)
def get_notify_rules(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询通知规则列表."""
    with Session(request.app.state.database_engine) as session:
        return list_notify_rules(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.patch("/notify/rules/{id}", status_code=200)
@api_endpoint(
    entity="NotifyRule",
    action="NotifyRule.update",
    permission="notification:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def patch_notify_rules_by_id(
    request: Request,
    id: str = Path(...),
    body: NotifyRuleUpdateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """修改单条通知规则 (200, critical 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return update_notify_rule(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.get("/notify/channel-plugins")
@api_endpoint(
    entity="ChannelPlugin",
    action="ChannelPlugin.list",
    permission="notification:read",
    risk_tier="none",
    idempotency="none",
)
def get_notify_channel_plugins(
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询可用渠道插件及其能力清单."""
    return list_channel_plugins(
        principal,
        page=page,
        page_size=page_size,
        q=q,
        sort=sort,
        permission_service=permission_service,
    )


@router.get("/notify/channels")
@api_endpoint(
    entity="NotifyChannel",
    action="NotifyChannel.list",
    permission="notification:read",
    risk_tier="none",
    idempotency="none",
)
def get_notify_channels(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=200),
    q: str | None = Query(None),
    sort: str | None = Query(None),
) -> dict[str, Any]:
    """分页查询已配置通知渠道 (密钥仅返回 secretStatus)."""
    with Session(request.app.state.database_engine) as session:
        return list_notify_channels(
            session,
            principal,
            page=page,
            page_size=page_size,
            q=q,
            sort=sort,
            permission_service=permission_service,
        )


@router.post("/notify/channels", status_code=201)
@api_endpoint(
    entity="NotifyChannel",
    action="NotifyChannel.create",
    permission="notification:create",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_notify_channels(
    request: Request,
    body: NotifyChannelCreateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """新增通知渠道配置 (201, critical 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return create_notify_channel(
            session,
            principal,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.patch("/notify/channels/{id}", status_code=200)
@api_endpoint(
    entity="NotifyChannel",
    action="NotifyChannel.update",
    permission="notification:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def patch_notify_channels_by_id(
    request: Request,
    id: str = Path(...),
    body: NotifyChannelUpdateInput = Body(...),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """修改通知渠道配置 (200, critical 风险)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return update_notify_channel(
            session,
            principal,
            id,
            body,
            permission_service=permission_service,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
            tool_call_id=request.headers.get("X-Tool-Call-ID"),
        )


@router.post("/notify/channels/{id}/test", status_code=200)
@api_endpoint(
    entity="NotifyChannel",
    action="NotifyChannel.test",
    permission="notification:write",
    risk_tier="low",
    idempotency="dispatcher",
)
def post_notify_channels_by_id_test(
    request: Request,
    id: str = Path(...),
    body: NotifyChannelTestInput | None = Body(default=None),
    csrf: str | None = Header(None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key", max_length=128),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """测试通知渠道连通性 (200, low 风险, P2 不外发并写站内消息)."""
    _write_guard(request, principal, csrf)
    with Session(request.app.state.database_engine) as session, session.begin():
        return test_notify_channel(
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
    "get_notify_channel_plugins",
    "get_notify_channels",
    "get_notify_rules",
    "get_notify_subscriptions",
    "patch_notify_channels_by_id",
    "patch_notify_rules_by_id",
    "post_notify_channels",
    "post_notify_channels_by_id_test",
    "put_notify_subscriptions",
    "router",
]
