"""P5-03a IM 审批绑定、配置、卡片预览与签名回调 8 接口 JSON API 路由。"""

# FastAPI 依赖声明需要在参数默认值调用 Depends/Query/Header/Path/Body。
# ruff: noqa: B008, RUF002

from __future__ import annotations

from typing import Any, cast

from fastapi import APIRouter, Body, Depends, Header, Path, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from crosserp.api.metadata import api_endpoint
from crosserp.api.routers._platform_common import _write_guard
from crosserp.im.service import (
    ImApprovalSettingsUpdateBody,
    ImBindingStartBody,
    ImCallbackRequestBody,
    delete_im_binding,
    get_im_approval_settings,
    get_my_im_bindings,
    handle_im_callback,
    handle_im_oauth_callback,
    preview_im_approval_card,
    start_im_binding,
    update_im_approval_settings,
)
from crosserp.platform.permissions import PermissionService, get_permission_service
from crosserp.platform.principal import Principal, get_principal

router = APIRouter(tags=["通知与IM插件"])


def _engine(request: Request) -> Engine:
    return cast(Engine, request.app.state.database_engine)


def _client_ip(request: Request) -> str | None:
    return None if request.client is None else request.client.host


@router.get("/im/bindings/me")
@api_endpoint(
    entity="ImBinding",
    action="ImBinding.read_me",
    permission="integration:read",
    risk_tier="none",
    idempotency="none",
)
def get_im_bindings_me_route(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询当前登录用户的 IM 绑定列表。"""
    with Session(_engine(request)) as session:
        return get_my_im_bindings(
            session,
            principal=principal,
            permission_service=permission_service,
        )


@router.post("/im/bindings/{channel}/start")
@api_endpoint(
    entity="ImBinding",
    action="ImBinding.start",
    permission="integration:read",
    risk_tier="critical",
    idempotency="dispatcher",
)
def post_im_bindings_start_route(
    request: Request,
    channel: str = Path(...),
    body: ImBindingStartBody = Body(default_factory=ImBindingStartBody),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """发起 IM 账号绑定并签发高熵防伪 state。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return start_im_binding(
            session,
            principal=principal,
            permission_service=permission_service,
            channel=channel,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/im/bindings/{channel}/oauth-callback")
@api_endpoint(
    entity="ImBinding",
    action="ImBinding.read_oauth_callback",
    permission="public",
    risk_tier="critical",
    idempotency="none",
)
def get_im_bindings_oauth_callback_route(
    request: Request,
    channel: str = Path(...),
    state: str = Query(...),
    external_user_id: str | None = Query(default=None, alias="externalUserId"),
    code: str | None = Query(default=None),
) -> RedirectResponse:
    """IM OAuth 授权回调：校验防伪 state 并完成一对一绑定，返回 302 重定向。"""
    redirect_url = handle_im_oauth_callback(
        _engine(request),
        channel=channel,
        state=state,
        external_user_id=external_user_id,
        code=code,
        ip=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.state.request_id,
    )
    return RedirectResponse(url=redirect_url, status_code=302)


@router.delete("/im/bindings/{channel}")
@api_endpoint(
    entity="ImBinding",
    action="ImBinding.delete",
    permission="integration:read",
    risk_tier="critical",
    idempotency="dispatcher",
)
def delete_im_bindings_route(
    request: Request,
    channel: str = Path(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """解绑当前用户的 IM 账号。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return delete_im_binding(
            session,
            principal=principal,
            permission_service=permission_service,
            channel=channel,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/im/approval-settings")
@api_endpoint(
    entity="ImApprovalSetting",
    action="ImApprovalSetting.list",
    permission="approval:write",
    risk_tier="none",
    idempotency="none",
)
def get_im_approval_settings_route(
    request: Request,
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """查询 IM 审批设置（脱敏返回密钥状态，绝不返回明文或密文）。"""
    with Session(_engine(request)) as session:
        return get_im_approval_settings(
            session,
            principal=principal,
            permission_service=permission_service,
        )


@router.put("/im/approval-settings")
@api_endpoint(
    entity="ImApprovalSetting",
    action="ImApprovalSetting.update",
    permission="approval:write",
    risk_tier="critical",
    idempotency="dispatcher",
)
def put_im_approval_settings_route(
    request: Request,
    body: ImApprovalSettingsUpdateBody = Body(...),
    csrf: str | None = Header(default=None, alias="X-CSRF-Token"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """保存 IM 审批设置（AES-256-GCM 加密密钥、拒收 *** 掩码、带乐观锁）。"""
    _write_guard(request, principal, csrf)
    with Session(_engine(request)) as session, session.begin():
        return update_im_approval_settings(
            session,
            principal=principal,
            permission_service=permission_service,
            body=body,
            idempotency_key=idempotency_key,
            request_id=request.state.request_id,
        )


@router.get("/im/approval-cards/{approvalId}/preview")
@api_endpoint(
    entity="ImApprovalCard",
    action="ImApprovalCard.read_preview",
    permission="approval:approve",
    risk_tier="none",
    idempotency="none",
)
def get_im_approval_card_preview_route(
    request: Request,
    approval_id: str = Path(..., alias="approvalId"),
    channel: str = Query(default="feishu"),
    principal: Principal = Depends(get_principal),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """预览指定审批单的 IM 卡片（含超额网页拦截状态与 contentHash）。"""
    with Session(_engine(request)) as session:
        return preview_im_approval_card(
            session,
            principal=principal,
            permission_service=permission_service,
            approval_id_raw=approval_id,
            channel=channel,
        )


@router.post("/im/callbacks/{channel}")
@api_endpoint(
    entity="ImApprovalCard",
    action="ImApprovalCard.invoke",
    permission="signature",
    risk_tier="critical",
    idempotency="none",
)
def post_im_callbacks_route(
    request: Request,
    channel: str = Path(...),
    body: ImCallbackRequestBody = Body(...),
    x_im_signature: str | None = Header(default=None, alias="X-IM-Signature"),
    x_im_timestamp: str | None = Header(default=None, alias="X-IM-Timestamp"),
    permission_service: PermissionService = Depends(get_permission_service),
) -> dict[str, Any]:
    """外部 IM 审批卡片回调入口（不使用 Cookie CSRF，执行五重安全门控与统一审批）。"""
    return handle_im_callback(
        _engine(request),
        permission_service=permission_service,
        channel=channel,
        body=body,
        signature_header=x_im_signature,
        timestamp_header=x_im_timestamp,
        ip=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.state.request_id,
    )


__all__ = ["router"]
