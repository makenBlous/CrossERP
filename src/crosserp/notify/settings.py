"""通知订阅、规则、渠道插件与渠道配置领域服务及请求校验模型。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictBool, StrictInt, StrictStr, field_validator
from sqlalchemy import String, delete, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import (
    EntityVersion,
    Notification,
    NotifyChannel,
    NotifyRule,
    NotifySubscription,
    NotifySubscriptionSet,
)
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

CHANNEL_PLUGINS: tuple[dict[str, Any], ...] = (
    {
        "key": "feishu",
        "name": "飞书",
        "capabilities": ["send", "card", "binding", "callback"],
    },
    {
        "key": "wecom",
        "name": "企业微信",
        "capabilities": ["send", "card", "binding", "callback"],
    },
    {
        "key": "dingtalk",
        "name": "钉钉",
        "capabilities": ["send", "card", "binding", "callback"],
    },
    {
        "key": "email",
        "name": "邮件",
        "capabilities": ["send"],
    },
    {
        "key": "webhook",
        "name": "Webhook",
        "capabilities": ["send", "callback"],
    },
)

_SUBSCRIPTION_SORT_COLUMNS: dict[str, Any] = {
    "id": NotifySubscription.id,
    "eventType": NotifySubscription.event_type,
    "channel": NotifySubscription.channel,
    "createdAt": NotifySubscription.created_at,
    "updatedAt": NotifySubscription.updated_at,
}

_RULE_SORT_COLUMNS: dict[str, Any] = {
    "id": NotifyRule.id,
    "eventType": NotifyRule.event_type,
    "enabled": NotifyRule.enabled,
    "minSeverity": NotifyRule.min_severity,
    "version": NotifyRule.version,
    "createdAt": NotifyRule.created_at,
    "updatedAt": NotifyRule.updated_at,
}

_CHANNEL_SORT_COLUMNS: dict[str, Any] = {
    "id": NotifyChannel.id,
    "plugin": NotifyChannel.plugin,
    "name": NotifyChannel.name,
    "enabled": NotifyChannel.enabled,
    "version": NotifyChannel.version,
    "lastTestedAt": NotifyChannel.last_tested_at,
    "createdAt": NotifyChannel.created_at,
    "updatedAt": NotifyChannel.updated_at,
}

_PLUGIN_SORT_KEYS = frozenset({"key", "name"})


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional_non_empty(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_non_empty(value, field_name)


class SubscriptionItemInput(CamelModel):
    """订阅项请求模型 (channel 先允许任意字符串, 由领域校验抛 CHANNEL_NOT_IN_P2)."""

    event_type: StrictStr = Field(alias="eventType", min_length=1, max_length=128)
    channel: StrictStr = Field(min_length=1, max_length=32)

    @field_validator("event_type")
    @classmethod
    def validate_event_type(cls, value: str) -> str:
        return _strip_non_empty(value, "eventType")

    @field_validator("channel")
    @classmethod
    def validate_channel(cls, value: str) -> str:
        return _strip_non_empty(value, "channel")


class SubscriptionUpdateInput(CamelModel):
    """保存当前用户订阅请求模型 (对应 OpenAPI SubscriptionUpdateInput)."""

    list_version: StrictInt = Field(alias="listVersion", ge=0)
    items: list[SubscriptionItemInput] = Field(max_length=100)


class NotifyRuleUpdateInput(CamelModel):
    """修改通知规则请求模型 (对应 OpenAPI NotifyRuleUpdateInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    enabled: StrictBool
    event_type: StrictStr = Field(alias="eventType", min_length=1, max_length=128)
    min_severity: Literal["info", "warning"] | None = Field(default=None, alias="minSeverity")

    @field_validator("event_type")
    @classmethod
    def validate_event_type(cls, value: str) -> str:
        return _strip_non_empty(value, "eventType")


class NotifyChannelCreateInput(CamelModel):
    """新增通知渠道请求模型 (对应 OpenAPI NotifyChannelCreateInput)."""

    plugin: Literal["feishu", "wecom", "dingtalk", "email", "webhook"]
    name: StrictStr = Field(min_length=1, max_length=255)
    endpoint_url: StrictStr | None = Field(
        default=None, alias="endpointUrl", min_length=1, max_length=500
    )
    address: StrictStr | None = Field(default=None, min_length=1, max_length=320)
    app_id: StrictStr | None = Field(default=None, alias="appId", min_length=1, max_length=128)
    secret: StrictStr | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _strip_non_empty(value, "name")

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint_url(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "endpointUrl")

    @field_validator("address")
    @classmethod
    def validate_address(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "address")

    @field_validator("app_id")
    @classmethod
    def validate_app_id(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "appId")

    @field_validator("secret")
    @classmethod
    def validate_secret(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "secret")


class NotifyChannelUpdateInput(CamelModel):
    """修改通知渠道请求模型 (对应 OpenAPI NotifyChannelUpdateInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    name: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    enabled: StrictBool | None = Field(default=None)
    secret: StrictStr | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "name")

    @field_validator("secret")
    @classmethod
    def validate_secret(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "secret")


class NotifyChannelTestInput(CamelModel):
    """测试通知渠道连通请求模型 (兼容 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_notify_scopes(
    principal: Principal, permission_service: PermissionService, entity: str
) -> None:
    """触发店铺与仓库范围校验, 拦截未实现维度为 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    permission_service.store_scope(principal, entity)
    permission_service.warehouse_scope(principal, entity)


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


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _secret_status(secret_digest: str | None) -> str:
    if secret_digest is not None and secret_digest != "":
        return "已配置"
    return "未配置"


def _sanitize_channel_payload(payload_data: dict[str, Any]) -> dict[str, Any]:
    """将请求载荷中的明文 secret 替换为 SHA-256 摘要后再参与幂等哈希计算."""
    sanitized = dict(payload_data)
    if "secret" in sanitized:
        raw_secret = sanitized.pop("secret")
        sanitized["secretDigest"] = None if raw_secret is None else _hash_secret(str(raw_secret))
    return sanitized


def _resolve_ordering(
    sort: str | None,
    *,
    columns: dict[str, Any],
    default_ordering: tuple[Any, ...],
    id_column: Any,
) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return default_ordering
    descending = sort.startswith("-")
    sort_key = sort[1:] if descending else sort
    if sort_key not in columns:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = columns[sort_key]
    return (
        column.desc() if descending else column.asc(),
        id_column.desc() if descending else id_column.asc(),
    )


def _ensure_baseline_entity_version(
    session: Session,
    *,
    entity_type: str,
    entity_id: UUID,
    version: int,
    changed_at: datetime,
    action_id: str,
    after_json: dict[str, Any],
) -> None:
    if version <= 0:
        return
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == entity_type,
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type=entity_type,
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
                action_id=action_id,
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _attach_action_meta(
    session: Session,
    *,
    entity_type: str,
    entity_id: UUID,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == entity_type,
            EntityVersion.entity_id == str(entity_id),
            EntityVersion.version == version_num,
        )
    )
    enriched = dict(dispatched)
    enriched["approvalId"] = None
    enriched["jobId"] = None
    if audit_log_uuid is not None:
        enriched["auditLogId"] = str(audit_log_uuid)
    return enriched


def subscription_dict(row: NotifySubscription) -> dict[str, Any]:
    """序列化订阅记录为 camelCase 字典."""
    return {
        "id": str(row.id),
        "userId": str(row.user_id),
        "eventType": row.event_type,
        "channel": row.channel,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def notify_rule_dict(row: NotifyRule) -> dict[str, Any]:
    """序列化通知规则记录为 camelCase 字典."""
    return {
        "id": str(row.id),
        "ruleId": str(row.id),
        "eventType": row.event_type,
        "enabled": bool(row.enabled),
        "minSeverity": row.min_severity,
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def notify_channel_dict(row: NotifyChannel) -> dict[str, Any]:
    """序列化通知渠道记录为 camelCase 字典, 严禁输出任何明文或摘要密钥字段."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "plugin": row.plugin,
        "name": row.name,
        "enabled": bool(row.enabled),
        "status": "enabled" if row.enabled else "disabled",
        "secretStatus": _secret_status(row.secret_digest),
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.endpoint_url is not None:
        record["endpointUrl"] = row.endpoint_url
    if row.address is not None:
        record["address"] = row.address
    if row.app_id is not None:
        record["appId"] = row.app_id
    if row.last_tested_at is not None:
        record["lastTestedAt"] = row.last_tested_at.astimezone(UTC).isoformat()
    if row.last_test_delivery is not None:
        record["lastTestDelivery"] = row.last_test_delivery
    return record


def list_subscriptions(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前调用人名下的订阅配置及集合版本."""
    permission_service.require(principal, "notification:read")
    _check_notify_scopes(principal, permission_service, "Subscription")
    user_id = _require_effective_user_id(principal)
    ordering = _resolve_ordering(
        sort,
        columns=_SUBSCRIPTION_SORT_COLUMNS,
        default_ordering=(NotifySubscription.created_at.asc(), NotifySubscription.id.asc()),
        id_column=NotifySubscription.id,
    )

    set_row = session.get(NotifySubscriptionSet, user_id)
    list_version = 0 if set_row is None else int(set_row.list_version)

    statement = select(NotifySubscription).where(NotifySubscription.user_id == user_id)
    if q:
        needle = f"%{q.strip().casefold()}%"
        statement = statement.where(
            or_(
                func.lower(NotifySubscription.event_type).like(needle),
                func.lower(NotifySubscription.channel).like(needle),
                func.lower(sa_cast(NotifySubscription.__table__.c.id, String(36))).like(needle),
            )
        )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [subscription_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "listVersion": list_version,
    }


def _validate_subscription_items(items: list[SubscriptionItemInput]) -> None:
    seen: set[tuple[str, str]] = set()
    for item in items:
        if item.channel != "in_app":
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "P2 阶段订阅仅支持站内渠道 in_app",
                details={"rule": "CHANNEL_NOT_IN_P2", "channel": item.channel},
                status_code=422,
            )
        pair = (item.event_type, item.channel)
        if pair in seen:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "订阅项不能重复",
                details={"eventType": item.event_type, "channel": item.channel},
                status_code=422,
            )
        seen.add(pair)


def update_subscriptions(
    session: Session,
    principal: Principal,
    payload: SubscriptionUpdateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """整体替换当前调用人订阅列表 (critical 风险, listVersion 乐观锁)."""
    permission_service.require(principal, "notification:write")
    _check_notify_scopes(principal, permission_service, "Subscription")
    user_id = _require_effective_user_id(principal)

    _validate_subscription_items(payload.items)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Subscription.update",
        )
        if replay is not None:
            replay_dict = cast(dict[str, Any], replay)
            return _attach_action_meta(
                session,
                entity_type="Subscription",
                entity_id=user_id,
                dispatched=replay_dict,
            )

    set_stmt = select(NotifySubscriptionSet).where(NotifySubscriptionSet.user_id == user_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        set_stmt = set_stmt.with_for_update()
    set_row = session.scalar(set_stmt)
    current_list_version = 0 if set_row is None else int(set_row.list_version)

    if set_row is not None:
        existing_rows = list(
            session.scalars(
                select(NotifySubscription)
                .where(NotifySubscription.user_id == user_id)
                .order_by(NotifySubscription.event_type.asc(), NotifySubscription.channel.asc())
            )
        )
        _ensure_baseline_entity_version(
            session,
            entity_type="Subscription",
            entity_id=user_id,
            version=current_list_version,
            changed_at=set_row.updated_at,
            action_id="Subscription.update",
            after_json={
                "listVersion": current_list_version,
                "items": [subscription_dict(r) for r in existing_rows],
            },
        )

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        locked_set = session.scalar(set_stmt)
        actual_version = 0 if locked_set is None else int(locked_set.list_version)
        if payload.list_version != actual_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "订阅列表版本已变化",
                details={"expectedVersion": payload.list_version, "actualVersion": actual_version},
                status_code=409,
            )

        prev_rows = list(
            session.scalars(
                select(NotifySubscription)
                .where(NotifySubscription.user_id == user_id)
                .order_by(NotifySubscription.event_type.asc(), NotifySubscription.channel.asc())
            )
        )
        before = {
            "listVersion": actual_version,
            "items": [{"eventType": row.event_type, "channel": row.channel} for row in prev_rows],
        }

        session.execute(delete(NotifySubscription).where(NotifySubscription.user_id == user_id))
        new_rows: list[NotifySubscription] = []
        for item in payload.items:
            sub = NotifySubscription(
                id=uuid4(),
                user_id=user_id,
                event_type=item.event_type,
                channel=item.channel,
                created_at=now,
                updated_at=now,
            )
            session.add(sub)
            new_rows.append(sub)

        new_version = actual_version + 1
        provenance = _provenance(principal, "Subscription.update")
        if locked_set is None:
            locked_set = NotifySubscriptionSet(
                user_id=user_id,
                list_version=new_version,
                provenance_json=provenance,
                updated_at=now,
            )
            session.add(locked_set)
        else:
            locked_set.list_version = new_version
            locked_set.provenance_json = provenance
            locked_set.updated_at = now

        session.flush()
        after = {
            "listVersion": new_version,
            "items": [{"eventType": row.event_type, "channel": row.channel} for row in new_rows],
        }
        return {
            "id": str(user_id),
            "status": "updated",
            "listVersion": new_version,
            "items": [subscription_dict(row) for row in new_rows],
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:write",
            risk_tier=RiskTier.CRITICAL,
            action="Subscription.update",
            entity="Subscription",
            entity_id=user_id,
            payload=payload_data,
            expected_version=payload.list_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _attach_action_meta(
        session,
        entity_type="Subscription",
        entity_id=user_id,
        dispatched=dispatched,
    )


def list_notify_rules(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询系统通知规则列表."""
    permission_service.require(principal, "notification:read")
    _check_notify_scopes(principal, permission_service, "NotifyRule")
    ordering = _resolve_ordering(
        sort,
        columns=_RULE_SORT_COLUMNS,
        default_ordering=(NotifyRule.event_type.asc(), NotifyRule.id.asc()),
        id_column=NotifyRule.id,
    )

    statement = select(NotifyRule)
    if q:
        needle = f"%{q.strip().casefold()}%"
        statement = statement.where(
            or_(
                func.lower(NotifyRule.event_type).like(needle),
                func.lower(func.coalesce(NotifyRule.min_severity, "")).like(needle),
                func.lower(sa_cast(NotifyRule.__table__.c.id, String(36))).like(needle),
            )
        )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [notify_rule_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def update_notify_rule(
    session: Session,
    principal: Principal,
    rule_id_raw: str,
    payload: NotifyRuleUpdateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """修改通知规则 (critical 风险, expectedVersion 乐观锁)."""
    permission_service.require(principal, "notification:write")
    _check_notify_scopes(principal, permission_service, "NotifyRule")

    rule_id = _parse_uuid(rule_id_raw, message="通知规则不存在")
    stmt = select(NotifyRule).where(NotifyRule.id == rule_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="通知规则不存在")

    conflict_id = session.scalar(
        select(NotifyRule.id).where(
            NotifyRule.event_type == payload.event_type,
            NotifyRule.id != row.id,
        )
    )
    if conflict_id is not None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "通知规则事件名已存在", status_code=422)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="NotifyRule.update",
        )
        if replay is not None:
            replay_dict = cast(dict[str, Any], replay)
            return _attach_action_meta(
                session,
                entity_type="NotifyRule",
                entity_id=row.id,
                dispatched=replay_dict,
            )

    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "通知规则版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
            status_code=409,
        )

    _ensure_baseline_entity_version(
        session,
        entity_type="NotifyRule",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="NotifyRule.seed",
        after_json=notify_rule_dict(row),
    )

    def business_action() -> dict[str, Any]:
        before = notify_rule_dict(row)
        row.enabled = payload.enabled
        row.event_type = payload.event_type
        if "min_severity" in payload.model_fields_set:
            row.min_severity = payload.min_severity
        row.version += 1
        row.updated_at = _utc_now()
        row.provenance_json = _provenance(principal, "NotifyRule.update")
        session.flush()
        after = notify_rule_dict(row)
        return {
            **after,
            "status": "enabled" if row.enabled else "disabled",
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:write",
            risk_tier=RiskTier.CRITICAL,
            action="NotifyRule.update",
            entity="NotifyRule",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _attach_action_meta(
        session,
        entity_type="NotifyRule",
        entity_id=row.id,
        dispatched=dispatched,
    )


def list_channel_plugins(
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询内置通知渠道插件及其能力清单."""
    permission_service.require(principal, "notification:read")
    _check_notify_scopes(principal, permission_service, "ChannelPlugin")

    items = [dict(item) for item in CHANNEL_PLUGINS]
    if q:
        needle = q.strip().casefold()
        items = [
            item
            for item in items
            if needle in str(item["key"]).casefold()
            or needle in str(item["name"]).casefold()
            or any(needle in str(cap).casefold() for cap in item["capabilities"])
        ]

    if sort is not None and sort != "":
        descending = sort.startswith("-")
        sort_key = sort[1:] if descending else sort
        if sort_key not in _PLUGIN_SORT_KEYS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
        items.sort(key=lambda item: str(item[sort_key]), reverse=descending)

    total = len(items)
    start = (page - 1) * page_size
    return {
        "items": items[start : start + page_size],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def list_notify_channels(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询已配置的通知渠道 (密钥仅返回 secretStatus, 严禁回显)."""
    permission_service.require(principal, "notification:read")
    _check_notify_scopes(principal, permission_service, "NotifyChannel")
    ordering = _resolve_ordering(
        sort,
        columns=_CHANNEL_SORT_COLUMNS,
        default_ordering=(NotifyChannel.created_at.desc(), NotifyChannel.id.desc()),
        id_column=NotifyChannel.id,
    )

    statement = select(NotifyChannel)
    if q:
        needle = f"%{q.strip().casefold()}%"
        statement = statement.where(
            or_(
                func.lower(NotifyChannel.plugin).like(needle),
                func.lower(NotifyChannel.name).like(needle),
                func.lower(func.coalesce(NotifyChannel.endpoint_url, "")).like(needle),
                func.lower(func.coalesce(NotifyChannel.address, "")).like(needle),
                func.lower(func.coalesce(NotifyChannel.app_id, "")).like(needle),
                func.lower(sa_cast(NotifyChannel.__table__.c.id, String(36))).like(needle),
            )
        )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [notify_channel_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_notify_channel(
    session: Session,
    principal: Principal,
    payload: NotifyChannelCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新增通知渠道配置 (critical 风险, secret 仅存 SHA-256 摘要)."""
    permission_service.require(principal, "notification:create")
    _check_notify_scopes(principal, permission_service, "NotifyChannel")

    raw_payload = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    sanitized_payload = _sanitize_channel_payload(raw_payload)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=sanitized_payload,
            action="NotifyChannel.create",
        )
        if replay is not None:
            replay_dict = cast(dict[str, Any], replay)
            return _attach_action_meta(
                session,
                entity_type="NotifyChannel",
                entity_id=UUID(str(replay_dict["id"])),
                dispatched=replay_dict,
            )

    channel_id = uuid4()
    secret_digest = None if payload.secret is None else _hash_secret(payload.secret)

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        row = NotifyChannel(
            id=channel_id,
            plugin=payload.plugin,
            name=payload.name,
            enabled=True,
            endpoint_url=payload.endpoint_url,
            address=payload.address,
            app_id=payload.app_id,
            secret_digest=secret_digest,
            last_tested_at=None,
            last_test_delivery=None,
            provenance_json=_provenance(principal, "NotifyChannel.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        after = notify_channel_dict(row)
        return {
            **after,
            **action_audit(before=None, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:create",
            risk_tier=RiskTier.CRITICAL,
            action="NotifyChannel.create",
            entity="NotifyChannel",
            entity_id=channel_id,
            payload=sanitized_payload,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _attach_action_meta(
        session,
        entity_type="NotifyChannel",
        entity_id=channel_id,
        dispatched=dispatched,
    )


def update_notify_channel(
    session: Session,
    principal: Principal,
    channel_id_raw: str,
    payload: NotifyChannelUpdateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """启用/停用或修改通知渠道配置 (critical 风险, 禁止空更新)."""
    permission_service.require(principal, "notification:write")
    _check_notify_scopes(principal, permission_service, "NotifyChannel")

    channel_id = _parse_uuid(channel_id_raw, message="通知渠道不存在")
    stmt = select(NotifyChannel).where(NotifyChannel.id == channel_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="通知渠道不存在")

    changed_fields = payload.model_fields_set - {"expected_version"}
    if payload.name is None and payload.enabled is None and payload.secret is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "除 expectedVersion 外至少需要修改一个字段",
            details={"rule": "EMPTY_UPDATE"},
            status_code=422,
        )
    if "name" in changed_fields and payload.name is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "name 不能为空", status_code=422)
    if "enabled" in changed_fields and payload.enabled is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "enabled 不能为空", status_code=422)
    if "secret" in changed_fields and payload.secret is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "secret 不能为空", status_code=422)

    raw_payload = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    sanitized_payload = _sanitize_channel_payload(raw_payload)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=sanitized_payload,
            action="NotifyChannel.update",
        )
        if replay is not None:
            replay_dict = cast(dict[str, Any], replay)
            return _attach_action_meta(
                session,
                entity_type="NotifyChannel",
                entity_id=row.id,
                dispatched=replay_dict,
            )

    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "通知渠道版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
            status_code=409,
        )

    _ensure_baseline_entity_version(
        session,
        entity_type="NotifyChannel",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="NotifyChannel.create",
        after_json=notify_channel_dict(row),
    )

    new_secret_digest = None if payload.secret is None else _hash_secret(payload.secret)

    def business_action() -> dict[str, Any]:
        before = notify_channel_dict(row)
        if payload.name is not None:
            row.name = payload.name
        if payload.enabled is not None:
            row.enabled = payload.enabled
        if new_secret_digest is not None:
            row.secret_digest = new_secret_digest
        row.version += 1
        row.updated_at = _utc_now()
        row.provenance_json = _provenance(principal, "NotifyChannel.update")
        session.flush()
        after = notify_channel_dict(row)
        return {
            **after,
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:write",
            risk_tier=RiskTier.CRITICAL,
            action="NotifyChannel.update",
            entity="NotifyChannel",
            entity_id=row.id,
            payload=sanitized_payload,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _attach_action_meta(
        session,
        entity_type="NotifyChannel",
        entity_id=row.id,
        dispatched=dispatched,
    )


def test_notify_channel(
    session: Session,
    principal: Principal,
    channel_id_raw: str,
    payload: NotifyChannelTestInput | None,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """测试通知渠道连通性 (low 风险, P2 不发外部请求, 写入站内 channel_test 通知)."""
    permission_service.require(principal, "notification:write")
    _check_notify_scopes(principal, permission_service, "NotifyChannel")
    caller_user_id = _require_effective_user_id(principal)

    channel_id = _parse_uuid(channel_id_raw, message="通知渠道不存在")
    stmt = select(NotifyChannel).where(NotifyChannel.id == channel_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="通知渠道不存在")

    resolved_payload = NotifyChannelTestInput() if payload is None else payload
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
            action="NotifyChannel.test",
        )
        if replay is not None:
            replay_dict = cast(dict[str, Any], replay)
            return _attach_action_meta(
                session,
                entity_type="NotifyChannel",
                entity_id=row.id,
                dispatched=replay_dict,
            )

    if (
        resolved_payload.expected_version is not None
        and row.version != resolved_payload.expected_version
    ):
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "通知渠道版本已变化",
            details={
                "expectedVersion": resolved_payload.expected_version,
                "actualVersion": row.version,
            },
            status_code=409,
        )

    _ensure_baseline_entity_version(
        session,
        entity_type="NotifyChannel",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="NotifyChannel.create",
        after_json=notify_channel_dict(row),
    )

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        before = notify_channel_dict(row)
        row.last_tested_at = now
        row.last_test_delivery = "not_sent"
        row.version += 1
        row.updated_at = now
        row.provenance_json = _provenance(principal, "NotifyChannel.test")

        test_message = Notification(
            id=uuid4(),
            recipient_user_id=caller_user_id,
            kind="channel_test",
            status="unread",
            ref_entity="NotifyChannel",
            ref_id=str(row.id),
            payload_json={
                "channelId": str(row.id),
                "plugin": row.plugin,
                "channelName": row.name,
                "delivery": "not_sent",
                "reason": "EXTERNAL_CHANNEL_NOT_IN_P2",
                "testedAt": now.isoformat(),
            },
            read_at=None,
            created_at=now,
        )
        session.add(test_message)
        session.flush()

        after = notify_channel_dict(row)
        return {
            **after,
            "delivery": "not_sent",
            "reason": "EXTERNAL_CHANNEL_NOT_IN_P2",
            "lastTestedAt": now.isoformat(),
            "messageId": str(test_message.id),
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:write",
            risk_tier=RiskTier.LOW,
            action="NotifyChannel.test",
            entity="NotifyChannel",
            entity_id=row.id,
            payload=payload_data,
            expected_version=resolved_payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _attach_action_meta(
        session,
        entity_type="NotifyChannel",
        entity_id=row.id,
        dispatched=dispatched,
    )


__all__ = [
    "CHANNEL_PLUGINS",
    "NotifyChannelCreateInput",
    "NotifyChannelTestInput",
    "NotifyChannelUpdateInput",
    "NotifyRuleUpdateInput",
    "SubscriptionItemInput",
    "SubscriptionUpdateInput",
    "create_notify_channel",
    "list_channel_plugins",
    "list_notify_channels",
    "list_notify_rules",
    "list_subscriptions",
    "notify_channel_dict",
    "notify_rule_dict",
    "subscription_dict",
    "test_notify_channel",
    "update_notify_channel",
    "update_notify_rule",
    "update_subscriptions",
]
