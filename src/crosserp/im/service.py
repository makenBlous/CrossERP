"""P5-03a IM 审批绑定、加密配置、卡片预览与五重安全门控回调领域服务。"""

# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, cast
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

from pydantic import Field, StrictBool, StrictInt, StrictStr, TypeAdapter, field_validator
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crosserp.agent.crypto import (
    SecretKeyRing,
    mask_secret_fingerprint,
    reject_masked_secret_input,
)
from crosserp.agent.guard import get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.approval.state import ConcurrentModification
from crosserp.audit.security import SecurityEventName
from crosserp.audit.security import record as record_security
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.schema import (
    Approval,
    AppUser,
    ImApprovalSetting,
    ImBinding,
    ImCallbackReplay,
    UserRole,
)
from crosserp.im.channel_protocol import (
    SUPPORTED_IM_CHANNELS,
    ApprovalCardSummary,
    CallbackSecurityError,
    get_approval_channel,
    list_channel_manifests,
)
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import ActorType, Principal

IM_APPROVAL_SETTING_AAD = b"crosserp:im_approval_setting:v1"
_DEFAULT_SETTING_KEY = "default"
_DEFAULT_THRESHOLD = Decimal("50000.0000")
_DEFAULT_TTL_MINUTES = 1440
_MONEY_QUANTUM = Decimal("0.0001")
_MINOR_SCALE = Decimal(10000)

_STR_LIST_ADAPTER = TypeAdapter(list[str])
_STR_DICT_ADAPTER = TypeAdapter(dict[str, str])


class _SecurityRejection(Exception):
    """封装需先回滚业务事务并持久化 SecurityEvent 后再抛出的 APIError。"""

    def __init__(
        self,
        *,
        api_error: APIError,
        reason: str,
        channel: str,
        user_id: UUID | None,
        username: str | None,
        approval_id: str | None,
        extra_detail: dict[str, Any] | None,
    ) -> None:
        super().__init__(api_error.message)
        self.api_error = api_error
        self.reason = reason
        self.channel = channel
        self.user_id = user_id
        self.username = username
        self.approval_id = approval_id
        self.extra_detail = extra_detail


class ImBindingStartBody(CamelModel):
    """发起 IM 绑定请求模型。"""

    redirect_uri: StrictStr | None = Field(
        default=None, alias="redirectUri", min_length=1, max_length=500
    )
    comment: StrictStr | None = Field(default=None, max_length=500)
    reason: StrictStr | None = Field(default=None, max_length=500)


class ImApprovalSettingsUpdateBody(CamelModel):
    """保存 IM 审批设置请求模型（带乐观锁与密钥零回显掩码校验）。"""

    enabled: StrictBool
    allowed_types: list[StrictStr] = Field(default_factory=list, alias="allowedTypes")
    channels: list[StrictStr] = Field(default_factory=list)
    card_ttl_minutes: StrictInt = Field(
        default=_DEFAULT_TTL_MINUTES, alias="cardTtlMinutes", ge=1, le=43200
    )
    currency: StrictStr = Field(default="CNY", min_length=3, max_length=3)
    web_only_threshold_amount: Decimal | StrictStr | StrictInt = Field(
        alias="webOnlyThresholdAmount"
    )
    callback_secrets: dict[StrictStr, StrictStr] | None = Field(
        default=None, alias="callbackSecrets"
    )
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if len(cleaned) != 3 or not cleaned.isalpha():
            raise ValueError("currency 必须是 3 位 ISO 币种代码")
        return cleaned


class ImCallbackRequestBody(CamelModel):
    """IM 卡片回调请求体（对应 OpenAPI ImCallback）。"""

    channel: StrictStr | None = Field(default=None, min_length=1, max_length=32)
    raw: dict[str, Any]


def _utc_now() -> datetime:
    return datetime.now(UTC)


_DECIMAL_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")


def _iso_utc(value: datetime | None) -> str | None:
    return (
        None
        if value is None
        else (
            value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        ).isoformat()
    )


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _require_human_user_id(principal: Principal) -> UUID:
    if principal.is_agent:
        raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行此 IM 审批配置或绑定操作")
    user_id = principal.effective_user_id
    if user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    return user_id


def _require_active_user(session: Session, user_id: UUID) -> AppUser:
    user = session.get(AppUser, user_id)
    if user is None or not user.is_active:
        raise APIError(ErrorCode.AUTH_REQUIRED, "账号不存在或已停用", status_code=401)
    return user


def _im_binding_entity_id(user_id: UUID, channel: str) -> UUID:
    return uuid5(NAMESPACE_DNS, f"crosserp.im_binding.{user_id}.{channel}")


def _im_setting_entity_id() -> UUID:
    return uuid5(NAMESPACE_DNS, "crosserp.im_approval_setting.default")


def _parse_threshold_amount(raw: Decimal | str | int) -> Decimal:
    if isinstance(raw, (bool, float)):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "webOnlyThresholdAmount 不能为布尔值或浮点数",
            status_code=422,
        )
    try:
        amount = Decimal(str(raw).strip())
    except InvalidOperation as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "webOnlyThresholdAmount 金额格式无效",
            status_code=422,
        ) from exc
    if not amount.is_finite() or amount <= Decimal("0"):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "webOnlyThresholdAmount 必须大于 0",
            status_code=422,
        )
    return amount.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def _decimal_from_value(raw: Any) -> Decimal | None:
    parsed: Decimal | None
    parsed = None
    if isinstance(raw, Decimal):
        if raw.is_finite():
            parsed = raw
    elif raw is not None and not isinstance(raw, (bool, float)):
        text = str(raw).strip()
        if _DECIMAL_STR_RE.fullmatch(text) is not None:
            candidate = Decimal(text)
            if candidate.is_finite():
                parsed = candidate
    return parsed


def _extract_amount_from_mapping(container: Mapping[str, Any]) -> tuple[Decimal | None, str | None]:
    currency: str | None
    currency = None
    if "currency" in container and container["currency"] is not None:
        c_val = str(container["currency"]).strip().upper()
        if len(c_val) == 3:
            currency = c_val

    for money_key in ("amount", "totalAmount", "total", "paymentAmount"):
        if money_key not in container or container[money_key] is None:
            continue
        candidate = container[money_key]
        if isinstance(candidate, Mapping):
            nested_currency: str | None
            nested_currency = currency
            if "currency" in candidate and candidate["currency"] is not None:
                c_nested = str(candidate["currency"]).strip().upper()
                if len(c_nested) == 3:
                    nested_currency = c_nested
            if "amountMinor" in candidate and candidate["amountMinor"] is not None:
                minor = _decimal_from_value(candidate["amountMinor"])
                if minor is not None:
                    return (minor / _MINOR_SCALE).quantize(
                        _MONEY_QUANTUM, rounding=ROUND_HALF_UP
                    ), nested_currency
            if "amount_minor" in candidate and candidate["amount_minor"] is not None:
                minor = _decimal_from_value(candidate["amount_minor"])
                if minor is not None:
                    return (minor / _MINOR_SCALE).quantize(
                        _MONEY_QUANTUM, rounding=ROUND_HALF_UP
                    ), nested_currency
            if "amount" in candidate and candidate["amount"] is not None:
                dec = _decimal_from_value(candidate["amount"])
                if dec is not None:
                    return dec.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP), nested_currency
        else:
            dec = _decimal_from_value(candidate)
            if dec is not None:
                return dec.quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP), currency

    for minor_key in ("amountMinor", "amount_minor", "totalAmountMinor"):
        if minor_key in container and container[minor_key] is not None:
            minor = _decimal_from_value(container[minor_key])
            if minor is not None:
                return (minor / _MINOR_SCALE).quantize(
                    _MONEY_QUANTUM, rounding=ROUND_HALF_UP
                ), currency

    return None, currency


def _extract_approval_amount(
    approval: Approval, default_currency: str
) -> tuple[Decimal | None, str]:
    resolution = approval.resolution
    if isinstance(resolution, Mapping):
        candidates: list[Mapping[str, Any]] = []
        if "effect" in resolution and isinstance(resolution["effect"], Mapping):
            effect = resolution["effect"]
            if "payload" in effect and isinstance(effect["payload"], Mapping):
                candidates.append(effect["payload"])
            candidates.append(effect)
        if "payload" in resolution and isinstance(resolution["payload"], Mapping):
            candidates.append(resolution["payload"])
        candidates.append(resolution)

        for mapping in candidates:
            amount, found_currency = _extract_amount_from_mapping(mapping)
            if amount is not None:
                return amount, found_currency if found_currency is not None else default_currency
    return None, default_currency


def _binding_item_out(channel_key: str, channel_name: str, row: ImBinding | None) -> dict[str, Any]:
    if row is None:
        return {
            "channel": channel_key,
            "channelName": channel_name,
            "status": "unbound",
            "externalUserId": None,
            "boundAt": None,
            "unboundAt": None,
            "version": 0,
        }
    return {
        "id": str(row.id),
        "channel": row.channel,
        "channelName": channel_name,
        "status": row.status,
        "externalUserId": row.external_user_id,
        "boundAt": _iso_utc(row.bound_at),
        "unboundAt": _iso_utc(row.unbound_at),
        "version": int(row.version),
    }


def _decrypt_callback_secrets(row: ImApprovalSetting | None) -> dict[str, str]:
    if row is None or row.callback_secrets_ciphertext is None:
        return {}
    plaintext = SecretKeyRing.from_env().decrypt(
        row.callback_secrets_ciphertext,
        aad=IM_APPROVAL_SETTING_AAD,
    )
    loaded = json.loads(plaintext)
    return _STR_DICT_ADAPTER.validate_python(loaded)


def _setting_out(row: ImApprovalSetting | None) -> dict[str, Any]:
    if row is None:
        return {
            "id": str(_im_setting_entity_id()),
            "settingKey": _DEFAULT_SETTING_KEY,
            "enabled": False,
            "allowedTypes": [],
            "channels": [],
            "cardTtlMinutes": _DEFAULT_TTL_MINUTES,
            "currency": "CNY",
            "webOnlyThresholdAmount": str(_DEFAULT_THRESHOLD),
            "signatureConfigured": False,
            "maskedCallbackSecrets": {},
            "configuredChannels": [],
            "keyVersion": None,
            "version": 0,
            "updatedBy": None,
            "updatedAt": None,
            "plugins": list_channel_manifests(),
        }
    masked = _STR_DICT_ADAPTER.validate_python(row.masked_callback_secrets_json)
    return {
        "id": str(row.id),
        "settingKey": row.setting_key,
        "enabled": bool(row.enabled),
        "allowedTypes": _STR_LIST_ADAPTER.validate_python(row.allowed_types_json),
        "channels": _STR_LIST_ADAPTER.validate_python(row.channels_json),
        "cardTtlMinutes": int(row.card_ttl_minutes),
        "currency": row.currency,
        "webOnlyThresholdAmount": str(
            Decimal(row.web_only_threshold_amount).quantize(_MONEY_QUANTUM, rounding=ROUND_HALF_UP)
        ),
        "signatureConfigured": row.callback_secrets_ciphertext is not None and len(masked) > 0,
        "maskedCallbackSecrets": masked,
        "configuredChannels": sorted(masked.keys()),
        "keyVersion": row.key_version,
        "version": int(row.version),
        "updatedBy": None if row.updated_by is None else str(row.updated_by),
        "updatedAt": _iso_utc(row.updated_at),
        "plugins": list_channel_manifests(),
    }


def _persist_security_event(
    session: Session,
    *,
    rejection: _SecurityRejection,
    ip: str | None,
    user_agent: str | None,
    request_id: str | None,
) -> None:
    detail: dict[str, Any] = {
        "reason": rejection.reason,
        "channel": rejection.channel,
    }
    if rejection.approval_id is not None:
        detail["approvalId"] = rejection.approval_id
    if rejection.extra_detail is not None:
        detail.update(rejection.extra_detail)
    with session.begin():
        record_security(
            session,
            SecurityEventName.PERMISSION_DENIED,
            user_id=rejection.user_id,
            username=rejection.username,
            ip=ip,
            user_agent=user_agent,
            request_id=request_id,
            detail=detail,
        )


def get_my_im_bindings(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询当前登录用户的 IM 绑定列表（只读 L1，绝不返回 oauth_state）。"""
    permission_service.require(principal, "integration:read")
    user_id = principal.effective_user_id
    if user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    rows = {
        row.channel: row
        for row in session.scalars(select(ImBinding).where(ImBinding.user_id == user_id))
    }
    items: list[dict[str, Any]] = []
    for channel_key in SUPPORTED_IM_CHANNELS:
        adapter = get_approval_channel(channel_key)
        row = rows.get(channel_key)
        items.append(_binding_item_out(channel_key, adapter.manifest().name, row))
    return {
        "userId": str(user_id),
        "items": items,
        "channels": items,
    }


def start_im_binding(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    channel: str,
    body: ImBindingStartBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """发起 IM 账号绑定（critical 仅真人，签发高熵单次防伪 state）。"""
    adapter = get_approval_channel(channel)
    channel_key = adapter.manifest().key
    user_id = _require_human_user_id(principal)
    _require_active_user(session, user_id)

    existing = session.scalar(
        select(ImBinding).where(ImBinding.user_id == user_id, ImBinding.channel == channel_key)
    )
    target_id = existing.id if existing is not None else _im_binding_entity_id(user_id, channel_key)
    redirect_uri = (
        body.redirect_uri.strip()
        if body.redirect_uri is not None and body.redirect_uri.strip()
        else f"/api/v1/im/bindings/{channel_key}/oauth-callback"
    )
    dispatcher = _dispatcher(session, permission_service)

    safe_payload = {
        "channel": channel_key,
        "userId": str(user_id),
        "redirectUri": redirect_uri,
    }

    def work() -> dict[str, Any]:
        row = session.scalar(
            select(ImBinding).where(ImBinding.user_id == user_id, ImBinding.channel == channel_key)
        )
        before_snap = _binding_item_out(channel_key, adapter.manifest().name, row)
        state_token = secrets.token_urlsafe(32)
        now = _utc_now()
        if row is None:
            row = ImBinding(
                id=target_id,
                user_id=user_id,
                channel=channel_key,
                external_user_id=None,
                oauth_state=state_token,
                status="pending",
                bound_at=None,
                unbound_at=None,
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={
                    "actionId": "ImBinding.start",
                    "actorType": "human",
                    "actorId": str(user_id),
                },
            )
            session.add(row)
        else:
            row.oauth_state = state_token
            row.status = "pending"
            row.unbound_at = None
            row.version = int(row.version) + 1
            row.updated_at = now
        session.flush()
        authorize_url = adapter.build_oauth_authorize_url(
            state=state_token,
            redirect_uri=redirect_uri,
        )
        after_snap = _binding_item_out(channel_key, adapter.manifest().name, row)
        return {
            "id": str(row.id),
            "channel": channel_key,
            "status": row.status,
            "state": state_token,
            "authorizeUrl": authorize_url,
            "binding": after_snap,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:read",
            risk_tier=RiskTier.CRITICAL,
            action="ImBinding.start",
            entity="ImBinding",
            entity_id=target_id,
            payload=safe_payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def handle_im_oauth_callback(
    engine: Engine,
    *,
    channel: str,
    state: str,
    external_user_id: str | None,
    code: str | None,
    ip: str | None,
    user_agent: str | None,
    request_id: str | None,
) -> str:
    """校验防伪 state 并完成一对一绑定，成功返回跳转路径（失败记 SecurityEvent）。"""
    adapter = get_approval_channel(channel)
    channel_key = adapter.manifest().key

    session = Session(engine)
    try:
        with session.begin():
            try:
                cleaned_state, resolved_ext_id = adapter.parse_oauth_callback(
                    state=state,
                    external_user_id=external_user_id,
                    code=code,
                )
            except CallbackSecurityError as exc:
                raise _SecurityRejection(
                    api_error=APIError(ErrorCode.FORBIDDEN, exc.message, status_code=403),
                    reason=exc.reason,
                    channel=channel_key,
                    user_id=None,
                    username=None,
                    approval_id=None,
                    extra_detail=None,
                ) from exc

            binding = session.scalar(
                select(ImBinding).where(
                    ImBinding.channel == channel_key,
                    ImBinding.oauth_state == cleaned_state,
                    ImBinding.status == "pending",
                )
            )
            if binding is None:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, "OAuth state 无效或已失效", status_code=403
                    ),
                    reason="invalid_oauth_state",
                    channel=channel_key,
                    user_id=None,
                    username=None,
                    approval_id=None,
                    extra_detail={"externalUserId": resolved_ext_id},
                )

            user = session.get(AppUser, binding.user_id)
            if user is None or not user.is_active:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, "绑定账号不存在或已停用", status_code=403
                    ),
                    reason="inactive_binding_user",
                    channel=channel_key,
                    user_id=binding.user_id,
                    username=None if user is None else user.username,
                    approval_id=None,
                    extra_detail={"externalUserId": resolved_ext_id},
                )

            other_bindings = list(
                session.scalars(
                    select(ImBinding).where(
                        ImBinding.channel == channel_key,
                        ImBinding.external_user_id == resolved_ext_id,
                        ImBinding.status == "bound",
                        ImBinding.user_id != binding.user_id,
                    )
                )
            )
            now = _utc_now()
            for other in other_bindings:
                other_user = session.get(AppUser, other.user_id)
                if other_user is not None and other_user.is_active:
                    raise _SecurityRejection(
                        api_error=APIError(
                            ErrorCode.CONFLICT_VERSION,
                            "该外部 IM 账号已被其他在职用户绑定",
                            status_code=409,
                            details={"channel": channel_key, "externalUserId": resolved_ext_id},
                        ),
                        reason="external_user_already_bound",
                        channel=channel_key,
                        user_id=binding.user_id,
                        username=user.username,
                        approval_id=None,
                        extra_detail={
                            "externalUserId": resolved_ext_id,
                            "conflictUserId": str(other.user_id),
                        },
                    )
                # 离职/已停用账号的残留绑定自动解绑
                other.status = "unbound"
                other.external_user_id = None
                other.oauth_state = None
                other.unbound_at = now
                other.version = int(other.version) + 1
                other.updated_at = now

            before_snap = _binding_item_out(channel_key, adapter.manifest().name, binding)
            binding.external_user_id = resolved_ext_id
            binding.status = "bound"
            binding.bound_at = now
            binding.unbound_at = None
            binding.oauth_state = None
            binding.version = int(binding.version) + 1
            binding.updated_at = now
            session.flush()
            after_snap = _binding_item_out(channel_key, adapter.manifest().name, binding)

            roles = frozenset(
                session.scalars(select(UserRole.role).where(UserRole.user_id == user.id))
            )
            DefaultAuditRecorder(session).record(
                principal=Principal(
                    user_id=user.id,
                    roles=roles,
                    actor_type=ActorType.HUMAN,
                    channel=channel_key,
                ),
                entity="ImBinding",
                action="ImBinding.read_oauth_callback",
                diff={"before": before_snap, "after": after_snap},
                request_id=request_id,
            )
            return f"/settings/im-bindings?channel={channel_key}&status=bound"
    except _SecurityRejection as rejection:
        session.rollback()
        _persist_security_event(
            session,
            rejection=rejection,
            ip=ip,
            user_agent=user_agent,
            request_id=request_id,
        )
        raise rejection.api_error from None
    finally:
        session.close()


def delete_im_binding(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    channel: str,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """解绑当前用户的 IM 账号（critical 仅真人）。"""
    adapter = get_approval_channel(channel)
    channel_key = adapter.manifest().key
    user_id = _require_human_user_id(principal)

    existing = session.scalar(
        select(ImBinding).where(ImBinding.user_id == user_id, ImBinding.channel == channel_key)
    )
    if existing is None or existing.status == "unbound":
        raise not_found(message=f"未绑定 {channel_key} 账号")
    target_id = existing.id
    dispatcher = _dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        row = session.get(ImBinding, target_id)
        if row is None or row.status == "unbound":
            raise not_found(message=f"未绑定 {channel_key} 账号")
        before_snap = _binding_item_out(channel_key, adapter.manifest().name, row)
        now = _utc_now()
        row.status = "unbound"
        row.external_user_id = None
        row.oauth_state = None
        row.unbound_at = now
        row.version = int(row.version) + 1
        row.updated_at = now
        session.flush()
        after_snap = _binding_item_out(channel_key, adapter.manifest().name, row)
        return {
            "id": str(row.id),
            "channel": channel_key,
            "status": row.status,
            "unboundAt": _iso_utc(row.unbound_at),
            "binding": after_snap,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="integration:read",
            risk_tier=RiskTier.CRITICAL,
            action="ImBinding.delete",
            entity="ImBinding",
            entity_id=target_id,
            payload={"channel": channel_key, "userId": str(user_id)},
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def get_im_approval_settings(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询 IM 审批设置（脱敏返回，绝不回显明文或密文密钥）。"""
    permission_service.require(principal, "approval:write")
    row = session.scalar(
        select(ImApprovalSetting).where(ImApprovalSetting.setting_key == _DEFAULT_SETTING_KEY)
    )
    return _setting_out(row)


def update_im_approval_settings(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: ImApprovalSettingsUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """保存 IM 审批设置（critical 仅真人，AES-256-GCM 加密密钥，拒收 *** 掩码，乐观锁）。"""
    user_id = _require_human_user_id(principal)
    _require_active_user(session, user_id)

    threshold = _parse_threshold_amount(body.web_only_threshold_amount)
    cleaned_channels: list[str] = []
    for raw_ch in body.channels:
        adapter = get_approval_channel(raw_ch)
        key = adapter.manifest().key
        if key not in cleaned_channels:
            cleaned_channels.append(key)

    cleaned_types: list[str] = []
    for raw_type in body.allowed_types:
        cleaned = raw_type.strip()
        if cleaned and cleaned not in cleaned_types:
            cleaned_types.append(cleaned)

    incoming_secrets: dict[str, str] = {}
    if body.callback_secrets is not None:
        for raw_ch, raw_secret in body.callback_secrets.items():
            adapter = get_approval_channel(raw_ch)
            ch_key = adapter.manifest().key
            incoming_secrets[ch_key] = reject_masked_secret_input(raw_secret)

    setting_id = _im_setting_entity_id()
    dispatcher = _dispatcher(session, permission_service)

    safe_payload = {
        "enabled": body.enabled,
        "allowedTypes": cleaned_types,
        "channels": cleaned_channels,
        "cardTtlMinutes": body.card_ttl_minutes,
        "currency": body.currency,
        "webOnlyThresholdAmount": str(threshold),
        "updatedSecretChannels": sorted(incoming_secrets.keys()),
        "expectedVersion": body.expected_version,
    }

    def work() -> dict[str, Any]:
        row = session.scalar(
            select(ImApprovalSetting).where(ImApprovalSetting.setting_key == _DEFAULT_SETTING_KEY)
        )
        current_version = 0 if row is None else int(row.version)
        if body.expected_version is not None and body.expected_version != current_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "IM 审批设置已被其他管理员修改，请刷新后重试",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": current_version,
                },
                status_code=409,
            )

        before_snap = _setting_out(row)
        merged_secrets = _decrypt_callback_secrets(row)
        merged_secrets.update(incoming_secrets)
        masked_map = {
            ch_key: mask_secret_fingerprint(secret_val)
            for ch_key, secret_val in merged_secrets.items()
        }

        key_version: str | None
        ciphertext: str | None
        if merged_secrets:
            serialized = json.dumps(merged_secrets, ensure_ascii=False, sort_keys=True)
            key_version, ciphertext = SecretKeyRing.from_env().encrypt(
                serialized,
                aad=IM_APPROVAL_SETTING_AAD,
            )
        else:
            key_version = None
            ciphertext = None

        now = _utc_now()
        if row is None:
            row = ImApprovalSetting(
                id=setting_id,
                setting_key=_DEFAULT_SETTING_KEY,
                enabled=body.enabled,
                allowed_types_json=cleaned_types,
                channels_json=cleaned_channels,
                card_ttl_minutes=body.card_ttl_minutes,
                currency=body.currency,
                web_only_threshold_amount=threshold,
                callback_secrets_ciphertext=ciphertext,
                masked_callback_secrets_json=masked_map,
                key_version=key_version,
                version=1,
                updated_by=user_id,
                created_at=now,
                updated_at=now,
                provenance_json={
                    "actionId": "ImApprovalSetting.update",
                    "actorType": "human",
                    "actorId": str(user_id),
                },
            )
            session.add(row)
        else:
            row.enabled = body.enabled
            row.allowed_types_json = cleaned_types
            row.channels_json = cleaned_channels
            row.card_ttl_minutes = body.card_ttl_minutes
            row.currency = body.currency
            row.web_only_threshold_amount = threshold
            row.callback_secrets_ciphertext = ciphertext
            row.masked_callback_secrets_json = masked_map
            row.key_version = key_version
            row.version = current_version + 1
            row.updated_by = user_id
            row.updated_at = now
        session.flush()
        after_snap = _setting_out(row)
        return {
            **after_snap,
            **action_audit(before=before_snap, after=after_snap),
        }

    return cast(
        dict[str, Any],
        dispatcher.dispatch(
            principal=principal,
            permission="approval:write",
            risk_tier=RiskTier.CRITICAL,
            action="ImApprovalSetting.update",
            entity="ImApprovalSetting",
            entity_id=setting_id,
            payload=safe_payload,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=work,
        ),
    )


def preview_im_approval_card(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    approval_id_raw: str,
    channel: str,
) -> dict[str, Any]:
    """预览审批单的 IM 卡片，对比金额与 web_only_threshold_amount。"""
    permission_service.require(principal, "approval:approve")
    adapter = get_approval_channel(channel)
    channel_key = adapter.manifest().key

    try:
        approval_id = UUID(approval_id_raw)
    except ValueError:
        raise not_found(message="审批单不存在") from None

    approval = session.get(Approval, approval_id)
    if approval is None:
        raise not_found(message="审批单不存在")

    setting = session.scalar(
        select(ImApprovalSetting).where(ImApprovalSetting.setting_key == _DEFAULT_SETTING_KEY)
    )
    threshold = (
        _DEFAULT_THRESHOLD
        if setting is None
        else Decimal(setting.web_only_threshold_amount).quantize(
            _MONEY_QUANTUM, rounding=ROUND_HALF_UP
        )
    )
    default_currency = "CNY" if setting is None else setting.currency
    ttl_minutes = _DEFAULT_TTL_MINUTES if setting is None else int(setting.card_ttl_minutes)
    amount, currency = _extract_approval_amount(approval, default_currency)
    web_only = amount is not None and amount > threshold
    actions_enabled = approval.state == "pending" and not web_only
    content_hash = (
        approval.payload_hash
        if approval.payload_hash is not None
        else (approval.content_hash if approval.content_hash is not None else "")
    )
    expires_at = approval.requested_at + timedelta(minutes=ttl_minutes)

    summary = ApprovalCardSummary(
        approval_id=str(approval.id),
        channel=channel_key,
        title=f"{approval.target_type} ({approval.target_id})",
        target_type=approval.target_type,
        target_id=approval.target_id,
        approval_type=approval.approval_type if approval.approval_type is not None else "default",
        state=approval.state,
        amount=amount,
        currency=currency,
        web_only_threshold_amount=threshold,
        web_only=web_only,
        actions_enabled=actions_enabled,
        content_hash=content_hash,
        expires_at=expires_at,
        requested_by=approval.requested_by,
    )
    card = adapter.render_approval_card(summary)
    return {
        "approvalId": str(approval.id),
        "channel": channel_key,
        "state": approval.state,
        "targetType": approval.target_type,
        "targetId": approval.target_id,
        "amount": None if amount is None else str(amount),
        "amountMinor": None if amount is None else int(amount * _MINOR_SCALE),
        "currency": currency,
        "webOnlyThresholdAmount": str(threshold),
        "webOnly": web_only,
        "actionsEnabled": actions_enabled,
        "contentHash": content_hash,
        "payloadHash": approval.payload_hash,
        "card": card,
        "items": [card],
        "page": 1,
        "pageSize": 20,
        "total": 1,
    }


def _raw_approval_hint(raw: Mapping[str, Any]) -> str | None:
    if "approvalId" in raw and raw["approvalId"] is not None:
        return str(raw["approvalId"])
    return None


def _executed_flag(approval: Approval) -> bool:
    resolution = approval.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        if isinstance(effect, Mapping) and "executed" in effect:
            return bool(effect["executed"])
    return False


def handle_im_callback(
    engine: Engine,
    *,
    permission_service: PermissionService,
    channel: str,
    body: ImCallbackRequestBody,
    signature_header: str | None,
    timestamp_header: str | None,
    ip: str | None,
    user_agent: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """IM 审批卡片按钮签名回调：五重安全门控 + 统一审批网关。"""
    try:
        adapter = get_approval_channel(channel)
    except APIError as exc:
        with Session(engine) as sec_session, sec_session.begin():
            record_security(
                sec_session,
                SecurityEventName.PERMISSION_DENIED,
                ip=ip,
                user_agent=user_agent,
                request_id=request_id,
                detail={
                    "reason": "unsupported_channel",
                    "channel": channel,
                    "approvalId": _raw_approval_hint(body.raw),
                },
            )
        raise APIError(ErrorCode.FORBIDDEN, exc.message, status_code=403) from exc

    channel_key = adapter.manifest().key
    approval_hint = _raw_approval_hint(body.raw)
    session = Session(engine)
    try:
        with session.begin():
            if body.channel is not None and body.channel.strip().lower() != channel_key:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, "回调渠道标识与路径不一致", status_code=403
                    ),
                    reason="channel_mismatch",
                    channel=channel_key,
                    user_id=None,
                    username=None,
                    approval_id=approval_hint,
                    extra_detail={"bodyChannel": body.channel},
                )

            # 1. 校验渠道已启用、回调密钥配置存在 + HMAC-SHA256 验签 + ±300s 窗口
            setting = session.scalar(
                select(ImApprovalSetting).where(
                    ImApprovalSetting.setting_key == _DEFAULT_SETTING_KEY
                )
            )
            if setting is None or not setting.enabled:
                raise _SecurityRejection(
                    api_error=APIError(ErrorCode.FORBIDDEN, "IM 审批功能未启用", status_code=403),
                    reason="im_approval_disabled",
                    channel=channel_key,
                    user_id=None,
                    username=None,
                    approval_id=approval_hint,
                    extra_detail=None,
                )
            enabled_channels = _STR_LIST_ADAPTER.validate_python(setting.channels_json)
            if channel_key not in enabled_channels:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, f"IM 审批渠道 {channel_key} 未启用", status_code=403
                    ),
                    reason="channel_not_enabled",
                    channel=channel_key,
                    user_id=None,
                    username=None,
                    approval_id=approval_hint,
                    extra_detail=None,
                )
            secrets_map = _decrypt_callback_secrets(setting)
            if channel_key not in secrets_map or not secrets_map[channel_key]:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, "未配置渠道回调签名密钥", status_code=403
                    ),
                    reason="channel_secret_missing",
                    channel=channel_key,
                    user_id=None,
                    username=None,
                    approval_id=approval_hint,
                    extra_detail=None,
                )

            now_ts = int(_utc_now().timestamp())
            try:
                verified = adapter.verify_callback(
                    body.raw,
                    secret=secrets_map[channel_key],
                    signature_header=signature_header,
                    timestamp_header=timestamp_header,
                    now_ts=now_ts,
                )
                command = adapter.parse_decision(verified)
            except CallbackSecurityError as exc:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, exc.message, status_code=exc.status_code
                    ),
                    reason=exc.reason,
                    channel=channel_key,
                    user_id=None,
                    username=None,
                    approval_id=approval_hint,
                    extra_detail=None,
                ) from exc

            # 2. 防重放：查询 ImCallbackReplay(channel, nonce)；首次写入锁定 nonce
            existing_replay = session.scalar(
                select(ImCallbackReplay).where(
                    ImCallbackReplay.channel == channel_key,
                    ImCallbackReplay.nonce == command.nonce,
                )
            )
            if existing_replay is not None:
                if (
                    existing_replay.payload_hash != command.content_hash
                    or existing_replay.approval_id != command.approval_id
                    or existing_replay.decision != command.decision
                ):
                    raise _SecurityRejection(
                        api_error=APIError(
                            ErrorCode.IDEMPOTENCY_REPLAY_MISMATCH,
                            "IM 回调防重放校验冲突：同 nonce 参数不一致",
                            status_code=409,
                        ),
                        reason="replay_payload_mismatch",
                        channel=channel_key,
                        user_id=None,
                        username=None,
                        approval_id=str(command.approval_id),
                        extra_detail={"nonce": command.nonce},
                    )
                replayed_approval = session.get(Approval, command.approval_id)
                replayed_state = "unknown" if replayed_approval is None else replayed_approval.state
                return {
                    "replayed": True,
                    "channel": channel_key,
                    "nonce": command.nonce,
                    "approvalId": str(command.approval_id),
                    "decision": existing_replay.decision,
                    "status": replayed_state,
                    "applied": (
                        False if replayed_approval is None else _executed_flag(replayed_approval)
                    ),
                }

            now = _utc_now()
            replay_row = ImCallbackReplay(
                id=uuid4(),
                channel=channel_key,
                nonce=command.nonce,
                approval_id=command.approval_id,
                external_user_id=command.external_user_id,
                decision=command.decision,
                payload_hash=command.content_hash,
                received_at=now,
                version=1,
                created_at=now,
            )
            try:
                with session.begin_nested():
                    session.add(replay_row)
                    session.flush()
            except IntegrityError:
                concurrent_replay = session.scalar(
                    select(ImCallbackReplay).where(
                        ImCallbackReplay.channel == channel_key,
                        ImCallbackReplay.nonce == command.nonce,
                    )
                )
                if concurrent_replay is not None:
                    concurrent_approval = session.get(Approval, command.approval_id)
                    return {
                        "replayed": True,
                        "channel": channel_key,
                        "nonce": command.nonce,
                        "approvalId": str(command.approval_id),
                        "decision": concurrent_replay.decision,
                        "status": (
                            "unknown" if concurrent_approval is None else concurrent_approval.state
                        ),
                        "applied": (
                            False
                            if concurrent_approval is None
                            else _executed_flag(concurrent_approval)
                        ),
                    }
                raise

            # 3. 校验 externalUserId 绑定与在职状态
            binding = session.scalar(
                select(ImBinding).where(
                    ImBinding.channel == channel_key,
                    ImBinding.external_user_id == command.external_user_id,
                    ImBinding.status == "bound",
                )
            )
            if binding is None:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, "外部 IM 账号未绑定系统用户", status_code=403
                    ),
                    reason="im_binding_not_found",
                    channel=channel_key,
                    user_id=None,
                    username=None,
                    approval_id=str(command.approval_id),
                    extra_detail={"externalUserId": command.external_user_id},
                )
            user = session.get(AppUser, binding.user_id)
            if user is None or not user.is_active:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, "绑定用户已停用，禁止通过 IM 审批", status_code=403
                    ),
                    reason="bound_user_inactive",
                    channel=channel_key,
                    user_id=binding.user_id,
                    username=None if user is None else user.username,
                    approval_id=str(command.approval_id),
                    extra_detail={"externalUserId": command.external_user_id},
                )

            # 4. 校验审批单存在、类型允许与超额门槛
            approval = session.get(Approval, command.approval_id)
            if approval is None:
                raise _SecurityRejection(
                    api_error=APIError(ErrorCode.NOT_FOUND, "审批单不存在", status_code=404),
                    reason="approval_not_found",
                    channel=channel_key,
                    user_id=user.id,
                    username=user.username,
                    approval_id=str(command.approval_id),
                    extra_detail=None,
                )
            allowed_types = _STR_LIST_ADAPTER.validate_python(setting.allowed_types_json)
            if (
                allowed_types
                and approval.approval_type is not None
                and approval.approval_type not in allowed_types
            ):
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.FORBIDDEN, "该审批类型未开放 IM 审批", status_code=403
                    ),
                    reason="approval_type_not_allowed",
                    channel=channel_key,
                    user_id=user.id,
                    username=user.username,
                    approval_id=str(approval.id),
                    extra_detail={"approvalType": approval.approval_type},
                )

            threshold = Decimal(setting.web_only_threshold_amount).quantize(
                _MONEY_QUANTUM, rounding=ROUND_HALF_UP
            )
            amount, _currency = _extract_approval_amount(approval, setting.currency)
            if amount is not None and amount > threshold:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.AMOUNT_LIMIT_EXCEEDED,
                        "审批金额超过 IM 审批上限，请前往网页端完成审批",
                        status_code=403,
                        details={
                            "amount": str(amount),
                            "webOnlyThresholdAmount": str(threshold),
                            "webOnly": True,
                        },
                    ),
                    reason="web_only_threshold_exceeded",
                    channel=channel_key,
                    user_id=user.id,
                    username=user.username,
                    approval_id=str(approval.id),
                    extra_detail={"amount": str(amount), "threshold": str(threshold)},
                )

            # 5. 校验 contentHash == approval.payload_hash
            expected_payload_hash = approval.payload_hash
            if expected_payload_hash is None or command.content_hash != expected_payload_hash:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.PAYLOAD_HASH_MISMATCH, "审批内容哈希不一致", status_code=409
                    ),
                    reason="payload_hash_mismatch",
                    channel=channel_key,
                    user_id=user.id,
                    username=user.username,
                    approval_id=str(approval.id),
                    extra_detail={"providedHash": command.content_hash},
                )
            if approval.content_hash is not None and command.content_hash != approval.content_hash:
                raise _SecurityRejection(
                    api_error=APIError(
                        ErrorCode.PAYLOAD_HASH_MISMATCH, "审批内容哈希不一致", status_code=409
                    ),
                    reason="content_hash_mismatch",
                    channel=channel_key,
                    user_id=user.id,
                    username=user.username,
                    approval_id=str(approval.id),
                    extra_detail={"providedHash": command.content_hash},
                )

            # 6. 构造真实用户 Principal(..., channel=channel)，实时复核权限并调用统一审批网关
            roles = frozenset(
                session.scalars(select(UserRole.role).where(UserRole.user_id == user.id))
            )
            principal = Principal(
                user_id=user.id,
                roles=roles,
                actor_type=ActorType.HUMAN,
                channel=channel_key,
            )
            try:
                permission_service.require(principal, "approval:approve")
            except APIError as exc:
                raise _SecurityRejection(
                    api_error=exc,
                    reason="missing_approval_permission",
                    channel=channel_key,
                    user_id=user.id,
                    username=user.username,
                    approval_id=str(approval.id),
                    extra_detail={"requiredPermission": "approval:approve"},
                ) from exc

            before_state = approval.state
            content_hash_for_gateway: str | None
            content_hash_for_gateway = (
                command.content_hash if approval.content_hash is not None else None
            )
            try:
                decided = ApprovalGatewayImpl(session).decide(
                    command.approval_id,
                    principal=principal,
                    decision=command.decision,
                    comment=command.comment,
                    content_hash=content_hash_for_gateway,
                    request_id=request_id,
                )
            except ConcurrentModification as exc:
                raise _SecurityRejection(
                    api_error=APIError(ErrorCode.CONFLICT_VERSION, str(exc), status_code=409),
                    reason="concurrent_modification",
                    channel=channel_key,
                    user_id=user.id,
                    username=user.username,
                    approval_id=str(approval.id),
                    extra_detail=None,
                ) from exc
            except APIError as exc:
                raise _SecurityRejection(
                    api_error=exc,
                    reason=f"approval_decide_rejected:{exc.code.value}",
                    channel=channel_key,
                    user_id=user.id,
                    username=user.username,
                    approval_id=str(approval.id),
                    extra_detail=None,
                ) from exc

            applied = False
            if decided.state in {"approved", "rejected"}:
                completion = _dispatcher(session, permission_service).complete_approval(
                    decided,
                    request_id=request_id,
                )
                applied = bool(completion["applied"]) if "applied" in completion else False

            DefaultAuditRecorder(session).record(
                principal=principal,
                entity="ImApprovalCard",
                action="ImApprovalCard.invoke",
                approval_id=decided.id,
                diff={
                    "before": {"state": before_state},
                    "after": {
                        "state": decided.state,
                        "decision": command.decision,
                        "channel": channel_key,
                        "nonce": command.nonce,
                        "applied": applied,
                    },
                },
                request_id=request_id,
            )

            replay_row.version = 2
            session.flush()
            return {
                "replayed": False,
                "channel": channel_key,
                "nonce": command.nonce,
                "approvalId": str(decided.id),
                "decision": command.decision,
                "status": decided.state,
                "applied": applied,
                "approverId": str(user.id),
            }
    except _SecurityRejection as rejection:
        session.rollback()
        _persist_security_event(
            session,
            rejection=rejection,
            ip=ip,
            user_agent=user_agent,
            request_id=request_id,
        )
        raise rejection.api_error from None
    finally:
        session.close()


__all__ = [
    "IM_APPROVAL_SETTING_AAD",
    "ImApprovalSettingsUpdateBody",
    "ImBindingStartBody",
    "ImCallbackRequestBody",
    "delete_im_binding",
    "get_im_approval_settings",
    "get_my_im_bindings",
    "handle_im_callback",
    "handle_im_oauth_callback",
    "preview_im_approval_card",
    "start_im_binding",
    "update_im_approval_settings",
]
