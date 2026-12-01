"""P4 智能体治理与模型设置业务服务。"""

# 统一错误消息和审计说明沿用项目中文口径。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    SecretStr,
    StrictBool,
    StrictInt,
    TypeAdapter,
    ValidationError,
    field_validator,
)
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import (
    DEFAULT_MODEL_CONFIG_AAD,
    SecretKeyRing,
    mask_secret_fingerprint,
    reject_masked_secret_input,
)
from crosserp.agent.guard import (
    ALLOWED_SUBAGENT_TYPES,
    AUTONOMY_ORDER,
    BUILTIN_INPROCESS_TOOLS,
    ToolRegistryValidator,
    get_ai_mode,
    set_ai_mode,
)
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    AgentDefinitionRecord,
    AgentStoreScope,
    AgentToolReg,
    AgentWarehouseScope,
    AppSetting,
    AutonomyPolicyRecord,
    Delegation,
    ModelConfigRecord,
    PromptVersion,
    Store,
    Warehouse,
)
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

DEFAULT_MODEL_BASE_URL = "offline://deterministic"
DEFAULT_MODEL_NAME = "deterministic-worker-v1"
_ALLOWED_MODEL_SCHEMES = ("http://", "https://", "offline://")
_STR_LIST_ADAPTER = TypeAdapter(list[str])
_AVAILABLE_MODELS_SETTING_KEY = "agent_available_models"
_NON_CHAT_MODEL_TOKENS = (
    "image",
    "video",
    "wan2",
    "wan3",
    "-asr",
    "-tts",
    "realtime",
    "embedding",
    "rerank",
    "whisper",
    "paraformer",
    "cosyvoice",
    "sambert",
)


class _AvailableModelsPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    models: list[str] = Field(default_factory=list)


def _is_chat_capable_model(model_id: str) -> bool:
    folded = model_id.strip().casefold()
    if not folded:
        return False
    return not any(tok in folded for tok in _NON_CHAT_MODEL_TOKENS)


def _load_available_models(session: Session, *, base_url: str, current_model: str) -> list[str]:
    if base_url.strip().startswith("offline://"):
        return [DEFAULT_MODEL_NAME]
    row = session.get(AppSetting, _AVAILABLE_MODELS_SETTING_KEY)
    models: list[str] = []
    if row is not None and row.value_json is not None:
        try:
            parsed = _AvailableModelsPayload.model_validate(row.value_json)
            models = [m.strip() for m in parsed.models if m.strip()]
        except ValidationError:
            models = []
    cleaned_current = current_model.strip()
    if cleaned_current and cleaned_current not in models:
        return [cleaned_current, *models]
    return models


def _save_available_models(
    session: Session, *, models: list[str], updated_by: UUID | None
) -> None:
    now = _utc_now()
    row = session.get(AppSetting, _AVAILABLE_MODELS_SETTING_KEY)
    if row is None:
        session.add(
            AppSetting(
                key=_AVAILABLE_MODELS_SETTING_KEY,
                value_json={"models": models},
                updated_by=updated_by,
                updated_at=now,
            )
        )
    else:
        row.value_json = {"models": models}
        row.updated_by = updated_by
        row.updated_at = now
    session.flush()


def _serialize_temperature(value: Decimal | None) -> Any:
    return None if value is None else json.loads(str(value))


TemperatureOut = Annotated[
    Decimal | None,
    PlainSerializer(_serialize_temperature, return_type=Any),
]


class _AiModeValuePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    mode: str
    reason: str = ""


class AgentModeUpdateBody(CamelModel):
    """切换 AI 总开关请求体。"""

    mode: str = Field(min_length=1, max_length=16)
    reason: str | None = Field(default=None, max_length=500)


class ModelConfigOut(CamelModel):
    """模型设置响应结构（严禁回显密钥明文或密文）。"""

    base_url: str = Field(alias="baseUrl")
    model: str
    has_api_key: bool = Field(alias="hasApiKey")
    masked_api_key: str | None = Field(default=None, alias="maskedApiKey")
    temperature: TemperatureOut = Field(default=None)
    max_tokens: int | None = Field(default=None, alias="maxTokens")
    revision: int
    last_test_at: str | None = Field(default=None, alias="lastTestAt")
    last_test_ok: bool | None = Field(default=None, alias="lastTestOk")
    available_models: list[str] = Field(default_factory=list, alias="availableModels")


class ModelConfigUpdateBody(CamelModel):
    """更新模型设置请求体。"""

    base_url: str = Field(alias="baseUrl", min_length=1, max_length=512)
    model: str = Field(min_length=1, max_length=200)
    api_key: SecretStr | None = Field(default=None, alias="apiKey")
    temperature: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("2"))
    max_tokens: StrictInt | None = Field(default=None, alias="maxTokens", ge=1, le=2000000)
    expected_revision: StrictInt | None = Field(default=None, alias="expectedRevision", ge=0)

    @field_validator("temperature", mode="before")
    @classmethod
    def _parse_temperature(cls, raw: Any) -> Decimal | None:
        if raw is not None:
            if isinstance(raw, bool):
                raise ValueError("temperature 不能为布尔值")
            text = str(raw).strip()
            if text:
                try:
                    return Decimal(text)
                except InvalidOperation as exc:
                    raise ValueError("temperature 必须是有效数值") from exc
        return None


class _RemoteModelEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str


class _RemoteModelsPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    data: list[_RemoteModelEntry] = Field(default_factory=list)


class ModelConfigTestBody(CamelModel):
    """测试模型连通性或拉取远端模型列表请求体（兼容空体 ActionInput）。"""

    reason: str | None = Field(default=None, max_length=500)
    fetch_models: StrictBool = Field(default=False, alias="fetchModels")
    base_url: str = Field(default="", alias="baseUrl", max_length=512)
    model: str = Field(default="", max_length=200)
    api_key: str = Field(default="", alias="apiKey", max_length=2048)


class AutonomyPolicyUpdateBody(CamelModel):
    """更新自主等级策略请求体。"""

    configured_level: str | None = Field(default=None, alias="configuredLevel", max_length=8)
    level: str | None = Field(default=None, max_length=8)
    requires_human_confirm: StrictBool | None = Field(default=None, alias="requiresHumanConfirm")
    description: str | None = Field(default=None, max_length=255)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class ScopeNarrowingUpdateBody(CamelModel):
    """保存智能体范围收窄请求体。"""

    agent_id: str = Field(alias="agentId", min_length=1, max_length=128)
    store_ids: list[UUID] = Field(default_factory=list, alias="storeIds")
    warehouse_ids: list[UUID] = Field(default_factory=list, alias="warehouseIds")


class AgentDefinitionCreateBody(CamelModel):
    """新建智能体档案请求体。"""

    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    role_kind: str = Field(default="general-purpose", alias="roleKind", max_length=32)
    description: str = Field(default="", max_length=512)
    model_override: str | None = Field(default=None, alias="modelOverride", max_length=128)
    prompt_version_id: UUID | None = Field(default=None, alias="promptVersionId")
    kb_space_ids: list[str] = Field(default_factory=list, alias="kbSpaceIds")
    tool_ids: list[str] = Field(default_factory=list, alias="toolIds")
    max_autonomy: str = Field(default="L1", alias="maxAutonomy", max_length=8)
    enabled: StrictBool = Field(default=True)


class AgentDefinitionUpdateBody(CamelModel):
    """修改智能体档案请求体。"""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    role_kind: str | None = Field(default=None, alias="roleKind", max_length=32)
    description: str | None = Field(default=None, max_length=512)
    model_override: str | None = Field(default=None, alias="modelOverride", max_length=128)
    prompt_version_id: UUID | None = Field(default=None, alias="promptVersionId")
    kb_space_ids: list[str] | None = Field(default=None, alias="kbSpaceIds")
    tool_ids: list[str] | None = Field(default=None, alias="toolIds")
    max_autonomy: str | None = Field(default=None, alias="maxAutonomy", max_length=8)
    enabled: StrictBool | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class AgentDefinitionToolsBody(CamelModel):
    """设置智能体可用工具请求体。"""

    tool_ids: list[str] = Field(alias="toolIds")
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


_DEFAULT_AUTONOMY_POLICIES: tuple[dict[str, Any], ...] = (
    {
        "id": uuid5(NAMESPACE_DNS, "crosserp.autonomy.issues.tag_issue"),
        "action_pattern": "issues.tag_issue",
        "module": "issues",
        "configured_level": "L3",
        "hard_cap_level": "L3",
        "requires_human_confirm": False,
        "description": "白名单低风险动作，可撤销且不涉及金额",
        "version": 1,
    },
    {
        "id": uuid5(NAMESPACE_DNS, "crosserp.autonomy.expense.remind_missing_receipt"),
        "action_pattern": "expense.remind_missing_receipt",
        "module": "expense",
        "configured_level": "L3",
        "hard_cap_level": "L3",
        "requires_human_confirm": False,
        "description": "内部提醒白名单动作",
        "version": 1,
    },
    {
        "id": uuid5(NAMESPACE_DNS, "crosserp.autonomy.finance.draft_voucher"),
        "action_pattern": "finance.draft_voucher",
        "module": "finance",
        "configured_level": "L2",
        "hard_cap_level": "L2",
        "requires_human_confirm": True,
        "description": "涉及凭证草稿，硬上限 L2",
        "version": 1,
    },
    {
        "id": uuid5(NAMESPACE_DNS, "crosserp.autonomy.finance.post_voucher"),
        "action_pattern": "finance.post_voucher",
        "module": "finance",
        "configured_level": "L0",
        "hard_cap_level": "L1",
        "requires_human_confirm": True,
        "description": "凭证过账只允许真人或严格降级审批",
        "version": 1,
    },
)

_DELEGATION_SORT_COLUMNS: dict[str, Any] = {
    "createdAt": Delegation.created_at,
    "expiresAt": Delegation.expires_at,
    "lastSeenAt": Delegation.last_seen_at,
    "status": Delegation.status,
    "maxAutonomy": Delegation.max_autonomy,
}

_AUTONOMY_SORT_COLUMNS: dict[str, Any] = {
    "actionPattern": AutonomyPolicyRecord.action_pattern,
    "module": AutonomyPolicyRecord.module,
    "configuredLevel": AutonomyPolicyRecord.configured_level,
    "hardCapLevel": AutonomyPolicyRecord.hard_cap_level,
    "updatedAt": AutonomyPolicyRecord.updated_at,
}

_DEFINITION_SORT_COLUMNS: dict[str, Any] = {
    "code": AgentDefinitionRecord.code,
    "name": AgentDefinitionRecord.name,
    "enabled": AgentDefinitionRecord.enabled,
    "maxAutonomy": AgentDefinitionRecord.max_autonomy,
    "createdAt": AgentDefinitionRecord.created_at,
    "updatedAt": AgentDefinitionRecord.updated_at,
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is not None:
        aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        return aware.isoformat()
    return None


def _parse_uuid(raw_id: str, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _str_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    return _STR_LIST_ADAPTER.validate_python(raw)


def _dedup_str_list(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in items:
        cleaned = raw.strip()
        if not cleaned:
            raise APIError(ErrorCode.VALIDATION_FAILED, "列表元素不能为空白字符串", status_code=422)
        if cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _dedup_uuid_list(items: list[UUID]) -> list[UUID]:
    seen: set[UUID] = set()
    ordered: list[UUID] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _build_dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _record_audit(
    dispatcher: ActionDispatcher,
    *,
    principal: Principal,
    entity: str,
    action: str,
    before: Any,
    after: Any,
    request_id: str | None,
    reason: str | None,
) -> str:
    diff = action_audit(before=before, after=after)["diff"]
    audit_row = dispatcher.audit_recorder.record(
        principal=principal,
        entity=entity,
        action=action,
        diff=diff,
        request_id=request_id,
        reason=reason,
    )
    return str(audit_row.id)


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    default_order: list[Any],
) -> list[Any]:
    if sort is None or sort.strip() == "":
        return default_order
    clauses: list[Any] = []
    for raw_part in sort.split(","):
        part = raw_part.strip()
        if not part:
            continue
        desc = part.startswith("-")
        field = part[1:] if desc else part
        if field not in columns:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        col = columns[field]
        clauses.append(col.desc() if desc else col.asc())
    return clauses if clauses else default_order


def _read_ai_mode_reason(raw_json: Any) -> str:
    if raw_json is None:
        return ""
    try:
        parsed = _AiModeValuePayload.model_validate(raw_json)
        return parsed.reason
    except ValidationError:
        return ""


def get_agent_mode(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询 AI 运行状态（normal/degraded/off）。"""
    permission_service.require(principal, "authenticated")
    mode = get_ai_mode(session)
    row = session.get(AppSetting, "ai_mode")
    changed_at: str | None
    changed_by: str | None
    reason: str
    if row is None:
        changed_at = None
        changed_by = None
        reason = ""
    else:
        changed_at = _iso_utc(row.updated_at)
        changed_by = str(row.updated_by) if row.updated_by is not None else None
        reason = _read_ai_mode_reason(row.value_json)
    return {
        "mode": mode,
        "changedAt": changed_at,
        "changedBy": changed_by,
        "reason": reason,
    }


def update_agent_mode(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: AgentModeUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """切换 AI 总开关；设 off 撤销全部活跃委托；恢复 normal 只允许真人。"""
    normalized = body.mode.strip().casefold()
    if normalized not in {"normal", "degraded", "off"}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "mode 必须是 normal、degraded 或 off",
            status_code=422,
        )
    reason_text = "" if body.reason is None else body.reason.strip()
    dispatcher = _build_dispatcher(session, permission_service)

    def _guard_restore_normal(**_context: Any) -> None:
        if principal.is_agent and normalized == "normal":
            raise APIError(
                ErrorCode.AI_AUTONOMY_CAPPED,
                "恢复正常模式仅允许真人操作",
                status_code=403,
            )

    def work() -> dict[str, Any]:
        previous_mode = get_ai_mode(session)
        prev_row = session.get(AppSetting, "ai_mode")
        previous_reason = "" if prev_row is None else _read_ai_mode_reason(prev_row.value_json)

        active_before = 0
        if normalized == "off":
            active_before = int(
                session.scalar(
                    select(func.count())
                    .select_from(Delegation)
                    .where(Delegation.status == "active")
                )
                or 0
            )
        updated_mode = set_ai_mode(session, normalized, updated_by=principal.effective_user_id)
        setting = session.get(AppSetting, "ai_mode")
        if setting is not None and reason_text:
            setting.value_json = {"mode": updated_mode, "reason": reason_text}
            session.flush()

        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="AgentMode",
            action="AgentMode.update",
            before={"mode": previous_mode, "reason": previous_reason},
            after={
                "mode": updated_mode,
                "reason": reason_text,
                "revokedDelegations": active_before if updated_mode == "off" else 0,
            },
            request_id=request_id,
            reason=reason_text if reason_text else None,
        )
        return {
            "id": "ai_mode",
            "status": updated_mode,
            "version": 1,
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": None,
            "mode": updated_mode,
            "revokedDelegations": active_before if updated_mode == "off" else 0,
        }

    result: dict[str, Any] = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="AgentMode.update",
        entity="AgentMode",
        entity_id=None,
        payload={"mode": normalized, "reason": reason_text},
        idempotency_key=idempotency_key,
        request_id=request_id,
        hooks={"risk_and_ai_cap": _guard_restore_normal},
        business_action=work,
    )
    return result


def _model_config_to_out(
    row: ModelConfigRecord | None, available_models: list[str]
) -> dict[str, Any]:
    if row is None:
        out = ModelConfigOut(
            baseUrl=DEFAULT_MODEL_BASE_URL,
            model=DEFAULT_MODEL_NAME,
            hasApiKey=False,
            maskedApiKey=None,
            temperature=None,
            maxTokens=None,
            revision=0,
            lastTestAt=None,
            lastTestOk=None,
            availableModels=available_models,
        )
        return out.model_dump(by_alias=True)

    temp_val = Decimal(row.temperature_text) if row.temperature_text is not None else None
    out = ModelConfigOut(
        baseUrl=row.base_url,
        model=row.model,
        hasApiKey=row.api_key_ciphertext is not None,
        maskedApiKey=row.masked_api_key,
        temperature=temp_val,
        maxTokens=row.max_tokens,
        revision=int(row.revision),
        lastTestAt=_iso_utc(row.last_test_at),
        lastTestOk=row.last_test_ok,
        availableModels=available_models,
    )
    return out.model_dump(by_alias=True)


def _model_config_audit_snapshot(row: ModelConfigRecord | None) -> dict[str, Any] | None:
    if row is not None:
        return {
            "baseUrl": row.base_url,
            "model": row.model,
            "hasApiKey": row.api_key_ciphertext is not None,
            "maskedApiKey": row.masked_api_key,
            "temperature": row.temperature_text,
            "maxTokens": row.max_tokens,
            "revision": int(row.revision),
        }
    return None


def get_model_config(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """读取 OpenAI 兼容模型设置（永不回显 apiKey 明文/密文）。"""
    permission_service.require(principal, "agent_tool:read")
    row = session.scalar(select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default"))
    avail = (
        [DEFAULT_MODEL_NAME]
        if row is None
        else _load_available_models(session, base_url=row.base_url, current_model=row.model)
    )
    return _model_config_to_out(row, avail)


def update_model_config(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: ModelConfigUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """保存模型设置；apiKey 使用 AEAD 加密入库且审计彻底脱敏。"""
    cleaned_base_url = body.base_url.strip()
    lowered_url = cleaned_base_url.casefold()
    if not any(lowered_url.startswith(prefix) for prefix in _ALLOWED_MODEL_SCHEMES):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "baseUrl 必须使用 http://、https:// 或 offline:// 协议",
            status_code=422,
        )
    cleaned_model = body.model.strip()
    if not cleaned_model:
        raise APIError(ErrorCode.VALIDATION_FAILED, "model 不能为空", status_code=422)

    cleaned_api_key: str | None
    cleaned_api_key = None
    if body.api_key is not None:
        raw_secret = body.api_key.get_secret_value()
        if raw_secret != "":
            cleaned_api_key = reject_masked_secret_input(raw_secret)

    temp_text = str(body.temperature) if body.temperature is not None else None
    key_digest = (
        hashlib.sha256(cleaned_api_key.encode("utf-8")).hexdigest()
        if cleaned_api_key is not None
        else None
    )
    safe_payload: dict[str, Any] = {
        "baseUrl": cleaned_base_url,
        "model": cleaned_model,
        "apiKeyUpdated": cleaned_api_key is not None,
        "apiKeyDigest": key_digest,
        "temperature": temp_text,
        "maxTokens": body.max_tokens,
        "expectedRevision": body.expected_revision,
    }
    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        row = session.scalar(
            select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
        )
        current_revision = 0 if row is None else int(row.revision)
        if body.expected_revision is not None and body.expected_revision != current_revision:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "模型配置版本已变化",
                details={
                    "expectedRevision": body.expected_revision,
                    "actualRevision": current_revision,
                },
                status_code=409,
            )

        before_snapshot = _model_config_audit_snapshot(row)
        now = _utc_now()
        next_revision = current_revision + 1

        next_ciphertext: str | None
        next_masked: str | None
        next_key_ver: str | None
        if cleaned_api_key is not None:
            keyring = SecretKeyRing.from_env()
            next_key_ver, next_ciphertext = keyring.encrypt(
                cleaned_api_key, aad=DEFAULT_MODEL_CONFIG_AAD
            )
            next_masked = mask_secret_fingerprint(cleaned_api_key)
        elif row is not None:
            next_ciphertext = row.api_key_ciphertext
            next_masked = row.masked_api_key
            next_key_ver = row.key_version
        else:
            next_ciphertext = None
            next_masked = None
            next_key_ver = None

        if row is None:
            row = ModelConfigRecord(
                id=uuid4(),
                config_key="default",
                base_url=cleaned_base_url,
                model=cleaned_model,
                api_key_ciphertext=next_ciphertext,
                masked_api_key=next_masked,
                key_version=next_key_ver,
                temperature_text=temp_text,
                max_tokens=body.max_tokens,
                revision=next_revision,
                last_test_at=None,
                last_test_ok=None,
                updated_by=principal.effective_user_id,
                updated_at=now,
            )
            session.add(row)
        else:
            row.base_url = cleaned_base_url
            row.model = cleaned_model
            row.api_key_ciphertext = next_ciphertext
            row.masked_api_key = next_masked
            row.key_version = next_key_ver
            row.temperature_text = temp_text
            row.max_tokens = body.max_tokens
            row.revision = next_revision
            row.updated_by = principal.effective_user_id
            row.updated_at = now
        session.flush()

        after_snapshot = _model_config_audit_snapshot(row)
        if after_snapshot is not None and cleaned_api_key is not None:
            after_snapshot["apiKey"] = "***"
        _record_audit(
            dispatcher,
            principal=principal,
            entity="ModelConfig",
            action="ModelConfig.update",
            before=before_snapshot,
            after=after_snapshot,
            request_id=request_id,
            reason=None,
        )
        avail = _load_available_models(
            session, base_url=row.base_url, current_model=row.model
        )
        return _model_config_to_out(row, avail)

    result: dict[str, Any] = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="ModelConfig.update",
        entity="ModelConfig",
        entity_id=None,
        payload=safe_payload,
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=work,
    )
    return result


def _probe_openai_endpoint(*, base_url: str, model: str, api_key: str | None) -> tuple[bool, str]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers: dict[str, str] = {"Accept": "text/event-stream, application/json"}
    if api_key is not None and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key}"
    probe_payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
        "stream": True,
    }
    try:
        with (
            httpx.Client(timeout=10.0) as client,
            client.stream("POST", url, headers=headers, json=probe_payload) as resp,
        ):
            if resp.status_code >= 400:
                return False, f"模型端点返回异常状态: {resp.status_code}"
            received = False
            for line in resp.iter_lines():
                if line.strip():
                    received = True
                    if line.strip() == "data: [DONE]":
                        break
            if not received:
                return False, "模型端点返回空响应"
            return True, "模型连通性测试成功"
    except httpx.HTTPError as exc:
        return False, f"模型端点连接失败: {type(exc).__name__}"


def _fetch_remote_models(*, base_url: str, api_key: str) -> tuple[bool, str, list[str]]:
    cleaned_url = base_url.strip()
    if cleaned_url.startswith("offline://"):
        return True, "已加载本地内置模型", [DEFAULT_MODEL_NAME]
    if not cleaned_url.startswith(_ALLOWED_MODEL_SCHEMES):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "baseUrl 必须以 http://、https:// 或 offline:// 开头",
            status_code=422,
        )
    url = cleaned_url.rstrip("/") + "/models"
    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    error_text = ""
    raw_models: list[str] = []
    status_code = 200
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.request("GET", url, headers=headers)
        status_code = resp.status_code
        if status_code < 400:
            parsed = _RemoteModelsPayload.model_validate_json(resp.text)
            seen: set[str] = set()
            for entry in parsed.data:
                item_id = entry.id.strip()
                if item_id and item_id not in seen:
                    seen.add(item_id)
                    raw_models.append(item_id)
    except (httpx.HTTPError, ValidationError, ValueError) as exc:
        error_text = f"获取远端模型列表失败: {type(exc).__name__}"
    if error_text:
        return False, error_text, []
    if status_code >= 400:
        return (
            False,
            f"远端模型列表接口返回状态 {status_code}，可直接手动输入或选择推荐模型",
            [],
        )
    chat_models = [m for m in raw_models if _is_chat_capable_model(m)]
    models = sorted(chat_models if chat_models else raw_models)
    return True, f"已从远端获取 {len(models)} 个可用对话模型", models


def test_model_config(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: ModelConfigTestBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """测试模型连通性或拉取远端可用模型列表。"""
    dispatcher = _build_dispatcher(session, permission_service)
    reason_text = "" if body.reason is None else body.reason.strip()
    input_key = body.api_key.strip()
    validated_input_key = reject_masked_secret_input(input_key) if input_key else ""

    def work() -> dict[str, Any]:
        row = session.scalar(
            select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
        )
        now = _utc_now()
        custom_base = body.base_url.strip()
        custom_model = body.model.strip()
        target_base_url = (
            custom_base
            if custom_base
            else (row.base_url if row is not None else DEFAULT_MODEL_BASE_URL)
        )
        target_model = (
            custom_model if custom_model else (row.model if row is not None else DEFAULT_MODEL_NAME)
        )
        plain_key = ""
        if validated_input_key:
            plain_key = validated_input_key
        elif row is not None and row.api_key_ciphertext is not None:
            plain_key = SecretKeyRing.from_env().decrypt(
                row.api_key_ciphertext, aad=DEFAULT_MODEL_CONFIG_AAD
            )

        test_ok: bool
        message: str
        models: list[str] = []
        target_id = "default" if row is None else str(row.id)

        if body.fetch_models:
            test_ok, message, models = _fetch_remote_models(
                base_url=target_base_url,
                api_key=plain_key,
            )
            if test_ok and models and not target_base_url.startswith("offline://"):
                _save_available_models(
                    session, models=models, updated_by=principal.effective_user_id
                )
        elif target_base_url.startswith("offline://"):
            test_ok = True
            message = "离线确定性模式自检通过"
            if row is not None and custom_base == "" and custom_model == "" and input_key == "":
                row.last_test_at = now
                row.last_test_ok = True
                row.updated_at = now
                session.flush()
        else:
            test_ok, message = _probe_openai_endpoint(
                base_url=target_base_url,
                model=target_model,
                api_key=plain_key if plain_key else None,
            )
            if row is not None and custom_base == "" and custom_model == "" and input_key == "":
                row.last_test_at = now
                row.last_test_ok = test_ok
                row.updated_at = now
                session.flush()

        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="ModelConfig",
            action="ModelConfig.test",
            before=None,
            after={
                "model": target_model,
                "fetchModels": body.fetch_models,
                "modelCount": len(models),
                "lastTestOk": test_ok,
                "lastTestAt": _iso_utc(now),
                "message": message,
            },
            request_id=request_id,
            reason=reason_text if reason_text else None,
        )
        return {
            "id": target_id,
            "status": "succeeded" if test_ok else "failed",
            "version": 0 if row is None else int(row.revision),
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": None,
            "ok": test_ok,
            "message": message,
            "lastTestAt": _iso_utc(now),
            "models": models,
        }

    result: dict[str, Any] = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.LOW,
        action="ModelConfig.test",
        entity="ModelConfig",
        entity_id=None,
        payload={"reason": reason_text, "fetchModels": body.fetch_models},
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=work,
    )
    return result


def list_delegations(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询委托通行证审计记录。"""
    permission_service.require(principal, "audit_log:read")
    stmt = select(Delegation)
    if q is not None and q.strip() != "":
        like_term = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(Delegation.id, like_term),
                uuid_text_match(Delegation.user_id, like_term),
                Delegation.session_id.ilike(like_term),
                Delegation.thread_id.ilike(like_term),
                Delegation.run_id.ilike(like_term),
                Delegation.status.ilike(like_term),
                Delegation.revoke_reason.ilike(like_term),
                Delegation.max_autonomy.ilike(like_term),
            )
        )
    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    ordering = _resolve_ordering(sort, _DELEGATION_SORT_COLUMNS, [Delegation.created_at.desc()])
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    items = [
        {
            "delegationId": str(row.id),
            "userId": str(row.user_id),
            "sessionId": row.session_id,
            "threadId": row.thread_id,
            "runId": row.run_id,
            "scopes": _str_list(row.scopes),
            "maxAutonomy": row.max_autonomy,
            "permissionsEpoch": int(row.permissions_epoch),
            "expiresAt": _iso_utc(row.expires_at),
            "status": row.status,
            "revokeReason": row.revoke_reason,
            "lastSeenAt": _iso_utc(row.last_seen_at),
        }
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def _policy_to_dict(row: AutonomyPolicyRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "actionPattern": row.action_pattern,
        "module": row.module,
        "moduleCode": row.module,
        "configuredLevel": row.configured_level,
        "level": row.configured_level,
        "hardCapLevel": row.hard_cap_level,
        "hardMaxLevel": row.hard_cap_level,
        "requiresHumanConfirm": bool(row.requires_human_confirm),
        "description": row.description,
        "version": int(row.version),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _default_policy_dicts() -> list[dict[str, Any]]:
    now_iso = _iso_utc(datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
    items: list[dict[str, Any]] = []
    for seed in _DEFAULT_AUTONOMY_POLICIES:
        items.append(
            {
                "id": str(seed["id"]),
                "actionPattern": str(seed["action_pattern"]),
                "module": str(seed["module"]),
                "moduleCode": str(seed["module"]),
                "configuredLevel": str(seed["configured_level"]),
                "level": str(seed["configured_level"]),
                "hardCapLevel": str(seed["hard_cap_level"]),
                "hardMaxLevel": str(seed["hard_cap_level"]),
                "requiresHumanConfirm": bool(seed["requires_human_confirm"]),
                "description": str(seed["description"]),
                "version": int(seed["version"]),
                "updatedAt": now_iso,
            }
        )
    return items


def _filter_sort_default_policies(
    items: list[dict[str, Any]],
    *,
    q: str | None,
    sort: str | None,
) -> list[dict[str, Any]]:
    filtered = items
    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        filtered = [
            item
            for item in filtered
            if needle in str(item["actionPattern"]).casefold()
            or needle in str(item["module"]).casefold()
            or needle in str(item["description"]).casefold()
            or needle in str(item["id"]).casefold()
        ]
    if sort is not None and sort.strip() != "":
        first = sort.split(",")[0].strip()
        desc = first.startswith("-")
        field = first[1:] if desc else first
        if field not in _AUTONOMY_SORT_COLUMNS:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        filtered = sorted(filtered, key=lambda item: str(item[field]), reverse=desc)
    return filtered


def list_autonomy_policies(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询自主等级策略；空库时返回内建默认策略。"""
    permission_service.require(principal, "agent_tool:read")
    existing_total = int(
        session.scalar(select(func.count()).select_from(AutonomyPolicyRecord)) or 0
    )
    if existing_total == 0:
        defaults = _filter_sort_default_policies(_default_policy_dicts(), q=q, sort=sort)
        start = (page - 1) * page_size
        return {
            "items": defaults[start : start + page_size],
            "page": page,
            "pageSize": page_size,
            "total": len(defaults),
        }

    stmt = select(AutonomyPolicyRecord)
    if q is not None and q.strip() != "":
        like_term = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(AutonomyPolicyRecord.id, like_term),
                AutonomyPolicyRecord.action_pattern.ilike(like_term),
                AutonomyPolicyRecord.module.ilike(like_term),
                AutonomyPolicyRecord.description.ilike(like_term),
            )
        )
    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    ordering = _resolve_ordering(
        sort,
        _AUTONOMY_SORT_COLUMNS,
        [AutonomyPolicyRecord.module.asc(), AutonomyPolicyRecord.action_pattern.asc()],
    )
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [_policy_to_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _materialize_default_policy(
    session: Session,
    *,
    policy_id: UUID,
    updated_by: UUID | None,
) -> AutonomyPolicyRecord | None:
    now = _utc_now()
    matched_seed: dict[str, Any] | None
    matched_seed = None
    for seed in _DEFAULT_AUTONOMY_POLICIES:
        if seed["id"] == policy_id:
            matched_seed = seed
            break
    if matched_seed is not None:
        for seed in _DEFAULT_AUTONOMY_POLICIES:
            existing = session.scalar(
                select(AutonomyPolicyRecord).where(
                    AutonomyPolicyRecord.action_pattern == str(seed["action_pattern"])
                )
            )
            if existing is None:
                session.add(
                    AutonomyPolicyRecord(
                        id=seed["id"],
                        action_pattern=str(seed["action_pattern"]),
                        module=str(seed["module"]),
                        configured_level=str(seed["configured_level"]),
                        hard_cap_level=str(seed["hard_cap_level"]),
                        requires_human_confirm=bool(seed["requires_human_confirm"]),
                        description=str(seed["description"]),
                        version=int(seed["version"]),
                        updated_by=updated_by,
                        updated_at=now,
                    )
                )
        session.flush()
        return session.get(AutonomyPolicyRecord, policy_id)
    return None


def update_autonomy_policy(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    policy_id_raw: str,
    body: AutonomyPolicyUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """调整自主等级策略；严格校验 configuredLevel <= hardCapLevel。"""
    policy_id = _parse_uuid(policy_id_raw, "自主策略不存在")
    if (
        body.configured_level is not None
        and body.level is not None
        and body.configured_level.strip().upper() != body.level.strip().upper()
    ):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "configuredLevel 与 level 不一致",
            status_code=422,
        )
    requested_level_raw = body.configured_level if body.configured_level is not None else body.level
    requested_level: str | None
    requested_level = None
    if requested_level_raw is not None:
        requested_level = requested_level_raw.strip().upper()
        if requested_level not in AUTONOMY_ORDER:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"无效自主等级: {requested_level_raw}",
                status_code=422,
            )

    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        row = session.get(AutonomyPolicyRecord, policy_id)
        if row is None:
            total_rows = int(
                session.scalar(select(func.count()).select_from(AutonomyPolicyRecord)) or 0
            )
            if total_rows == 0:
                row = _materialize_default_policy(
                    session, policy_id=policy_id, updated_by=principal.effective_user_id
                )
        if row is None:
            raise not_found(message="自主策略不存在")

        if body.expected_version is not None and body.expected_version != int(row.version):
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "自主策略版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(row.version),
                },
                status_code=409,
            )

        target_level = row.configured_level if requested_level is None else requested_level
        if row.hard_cap_level not in AUTONOMY_ORDER:
            raise APIError(ErrorCode.INTERNAL_ERROR, "策略硬上限配置异常")
        if AUTONOMY_ORDER[target_level] > AUTONOMY_ORDER[row.hard_cap_level]:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"配置等级 {target_level} 不得超过硬上限 {row.hard_cap_level}",
                status_code=422,
            )

        before_snapshot = _policy_to_dict(row)
        row.configured_level = target_level
        if body.requires_human_confirm is not None:
            row.requires_human_confirm = body.requires_human_confirm
        if body.description is not None:
            row.description = body.description.strip()
        row.version = int(row.version) + 1
        row.updated_by = principal.effective_user_id
        row.updated_at = _utc_now()
        session.flush()

        after_snapshot = _policy_to_dict(row)
        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="AutonomyPolicy",
            action="AutonomyPolicy.update",
            before=before_snapshot,
            after=after_snapshot,
            request_id=request_id,
            reason=None,
        )
        return {
            "id": str(row.id),
            "status": "updated",
            "version": int(row.version),
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": None,
            "configuredLevel": row.configured_level,
            "hardCapLevel": row.hard_cap_level,
        }

    result: dict[str, Any] = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="AutonomyPolicy.update",
        entity="AutonomyPolicy",
        entity_id=None,
        payload={
            "policyId": str(policy_id),
            "configuredLevel": requested_level,
            "requiresHumanConfirm": body.requires_human_confirm,
            "description": body.description,
            "expectedVersion": body.expected_version,
        },
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=work,
    )
    return result


def list_scope_narrowing(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    agent_id: str | None,
) -> dict[str, Any]:
    """查询智能体店铺/仓库范围收窄配置。"""
    permission_service.require(principal, "agent_tool:read")
    cleaned_agent = None if agent_id is None or not agent_id.strip() else agent_id.strip()

    store_stmt = select(AgentStoreScope).order_by(
        AgentStoreScope.agent_id.asc(), AgentStoreScope.store_id.asc()
    )
    wh_stmt = select(AgentWarehouseScope).order_by(
        AgentWarehouseScope.agent_id.asc(), AgentWarehouseScope.warehouse_id.asc()
    )
    if cleaned_agent is not None:
        store_stmt = store_stmt.where(AgentStoreScope.agent_id == cleaned_agent)
        wh_stmt = wh_stmt.where(AgentWarehouseScope.agent_id == cleaned_agent)

    store_rows = list(session.scalars(store_stmt))
    wh_rows = list(session.scalars(wh_stmt))

    grouped: dict[str, dict[str, Any]] = {}
    for store_row in store_rows:
        entry = grouped.get(store_row.agent_id)
        if entry is None:
            entry = {"agentId": store_row.agent_id, "storeIds": [], "warehouseIds": []}
            grouped[store_row.agent_id] = entry
        entry["storeIds"].append(str(store_row.store_id))
    for wh_row in wh_rows:
        entry = grouped.get(wh_row.agent_id)
        if entry is None:
            entry = {"agentId": wh_row.agent_id, "storeIds": [], "warehouseIds": []}
            grouped[wh_row.agent_id] = entry
        entry["warehouseIds"].append(str(wh_row.warehouse_id))

    items = [grouped[key] for key in sorted(grouped)]
    return {
        "items": items,
        "storeScopes": [
            {"agentId": s_row.agent_id, "storeId": str(s_row.store_id)} for s_row in store_rows
        ],
        "warehouseScopes": [
            {"agentId": w_row.agent_id, "warehouseId": str(w_row.warehouse_id)} for w_row in wh_rows
        ],
        "total": len(items),
    }


def update_scope_narrowing(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: ScopeNarrowingUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """按 agentId 替换 AgentStoreScope / AgentWarehouseScope 收窄规则。"""
    cleaned_agent = body.agent_id.strip()
    if not cleaned_agent:
        raise APIError(ErrorCode.VALIDATION_FAILED, "agentId 不能为空", status_code=422)
    unique_store_ids = _dedup_uuid_list(body.store_ids)
    unique_wh_ids = _dedup_uuid_list(body.warehouse_ids)
    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        for store_id in unique_store_ids:
            if session.get(Store, store_id) is None:
                raise not_found(message=f"店铺不存在: {store_id}")
        for warehouse_id in unique_wh_ids:
            if session.get(Warehouse, warehouse_id) is None:
                raise not_found(message=f"仓库不存在: {warehouse_id}")

        old_store_ids = [
            str(sid)
            for sid in session.scalars(
                select(AgentStoreScope.store_id)
                .where(AgentStoreScope.agent_id == cleaned_agent)
                .order_by(AgentStoreScope.store_id.asc())
            )
        ]
        old_wh_ids = [
            str(wid)
            for wid in session.scalars(
                select(AgentWarehouseScope.warehouse_id)
                .where(AgentWarehouseScope.agent_id == cleaned_agent)
                .order_by(AgentWarehouseScope.warehouse_id.asc())
            )
        ]

        session.execute(delete(AgentStoreScope).where(AgentStoreScope.agent_id == cleaned_agent))
        session.execute(
            delete(AgentWarehouseScope).where(AgentWarehouseScope.agent_id == cleaned_agent)
        )
        for store_id in unique_store_ids:
            session.add(AgentStoreScope(agent_id=cleaned_agent, store_id=store_id))
        for warehouse_id in unique_wh_ids:
            session.add(AgentWarehouseScope(agent_id=cleaned_agent, warehouse_id=warehouse_id))
        session.flush()

        new_store_strs = [str(sid) for sid in unique_store_ids]
        new_wh_strs = [str(wid) for wid in unique_wh_ids]
        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="ScopeNarrowing",
            action="ScopeNarrowing.update",
            before={
                "agentId": cleaned_agent,
                "storeIds": old_store_ids,
                "warehouseIds": old_wh_ids,
            },
            after={
                "agentId": cleaned_agent,
                "storeIds": new_store_strs,
                "warehouseIds": new_wh_strs,
            },
            request_id=request_id,
            reason=None,
        )
        return {
            "id": cleaned_agent,
            "status": "updated",
            "version": 1,
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": None,
            "agentId": cleaned_agent,
            "storeIds": new_store_strs,
            "warehouseIds": new_wh_strs,
        }

    result: dict[str, Any] = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="ScopeNarrowing.update",
        entity="ScopeNarrowing",
        entity_id=None,
        payload={
            "agentId": cleaned_agent,
            "storeIds": [str(sid) for sid in unique_store_ids],
            "warehouseIds": [str(wid) for wid in unique_wh_ids],
        },
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=work,
    )
    return result


def _validate_definition_tools(session: Session, tool_ids: list[str]) -> list[str]:
    cleaned = _dedup_str_list(tool_ids)
    for item in cleaned:
        ToolRegistryValidator.validate_tool(
            name=item,
            kind="erp",
            execution_mode="in_process",
            side_effect="none",
            subagent_type="general-purpose",
        )
        if item in BUILTIN_INPROCESS_TOOLS:
            continue
        reg: AgentToolReg | None
        reg = None
        try:
            reg = session.get(AgentToolReg, UUID(item))
        except ValueError:
            reg = session.scalar(select(AgentToolReg).where(AgentToolReg.name == item))
        if reg is not None:
            ToolRegistryValidator.validate_tool(
                name=reg.name,
                kind=reg.kind,
                execution_mode=reg.execution_mode,
                side_effect=reg.side_effect,
                subagent_type="general-purpose",
            )
    return cleaned


def _definition_to_dict(row: AgentDefinitionRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "code": row.code,
        "name": row.name,
        "roleKind": row.role_kind,
        "description": row.description,
        "modelOverride": row.model_override,
        "promptVersionId": str(row.prompt_version_id)
        if row.prompt_version_id is not None
        else None,
        "kbSpaceIds": _str_list(row.kb_space_ids_json),
        "toolIds": _str_list(row.tool_ids_json),
        "maxAutonomy": row.max_autonomy,
        "enabled": bool(row.enabled),
        "version": int(row.version),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def list_agent_definitions(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询智能体档案。"""
    permission_service.require(principal, "agent_tool:read")
    stmt = select(AgentDefinitionRecord)
    if q is not None and q.strip() != "":
        like_term = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(AgentDefinitionRecord.id, like_term),
                AgentDefinitionRecord.code.ilike(like_term),
                AgentDefinitionRecord.name.ilike(like_term),
                AgentDefinitionRecord.description.ilike(like_term),
                AgentDefinitionRecord.role_kind.ilike(like_term),
            )
        )
    total = int(session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    ordering = _resolve_ordering(
        sort,
        _DEFINITION_SORT_COLUMNS,
        [AgentDefinitionRecord.created_at.desc(), AgentDefinitionRecord.code.asc()],
    )
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [_definition_to_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_agent_definition(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    definition_id_raw: str,
) -> dict[str, Any]:
    """查询单个智能体档案详情。"""
    permission_service.require(principal, "agent_tool:read")
    def_id = _parse_uuid(definition_id_raw, "智能体档案不存在")
    row = session.get(AgentDefinitionRecord, def_id)
    if row is None:
        raise not_found(message="智能体档案不存在")
    return _definition_to_dict(row)


def create_agent_definition(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: AgentDefinitionCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """新建智能体档案；roleKind 必须为 general-purpose，toolIds 经 ToolRegistryValidator 校验。"""
    cleaned_code = body.code.strip()
    cleaned_name = body.name.strip()
    if not cleaned_code or not cleaned_name:
        raise APIError(ErrorCode.VALIDATION_FAILED, "code 和 name 不能为空", status_code=422)
    if body.role_kind not in ALLOWED_SUBAGENT_TYPES:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"roleKind 必须为 general-purpose，禁止: {body.role_kind}",
            status_code=422,
        )
    normalized_autonomy = body.max_autonomy.strip().upper()
    if normalized_autonomy not in AUTONOMY_ORDER:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"无效自主等级: {body.max_autonomy}",
            status_code=422,
        )
    cleaned_kb = _dedup_str_list(body.kb_space_ids)
    cleaned_tools = _validate_definition_tools(session, body.tool_ids)
    model_override = (
        None
        if body.model_override is None or not body.model_override.strip()
        else body.model_override.strip()
    )
    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        if session.scalar(
            select(AgentDefinitionRecord).where(AgentDefinitionRecord.code == cleaned_code)
        ):
            raise APIError(ErrorCode.CONFLICT_VERSION, "智能体编码已存在", status_code=409)
        if (
            body.prompt_version_id is not None
            and session.get(PromptVersion, body.prompt_version_id) is None
        ):
            raise not_found(message="提示词版本不存在")

        now = _utc_now()
        row = AgentDefinitionRecord(
            id=uuid4(),
            code=cleaned_code,
            name=cleaned_name,
            role_kind=body.role_kind,
            description=body.description.strip(),
            model_override=model_override,
            prompt_version_id=body.prompt_version_id,
            kb_space_ids_json=cleaned_kb,
            tool_ids_json=cleaned_tools,
            max_autonomy=normalized_autonomy,
            enabled=body.enabled,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()

        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="AgentDefinition",
            action="AgentDefinition.create",
            before=None,
            after=_definition_to_dict(row),
            request_id=request_id,
            reason=None,
        )
        return {
            "id": str(row.id),
            "status": "created",
            "version": int(row.version),
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": None,
            "code": row.code,
            "roleKind": row.role_kind,
            "toolIds": cleaned_tools,
        }

    result: dict[str, Any] = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:create",
        risk_tier=RiskTier.CRITICAL,
        action="AgentDefinition.create",
        entity="AgentDefinition",
        entity_id=None,
        payload={
            "code": cleaned_code,
            "name": cleaned_name,
            "roleKind": body.role_kind,
            "description": body.description.strip(),
            "modelOverride": model_override,
            "promptVersionId": str(body.prompt_version_id) if body.prompt_version_id else None,
            "kbSpaceIds": cleaned_kb,
            "toolIds": cleaned_tools,
            "maxAutonomy": normalized_autonomy,
            "enabled": body.enabled,
        },
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=work,
    )
    return result


def update_agent_definition(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    definition_id_raw: str,
    body: AgentDefinitionUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """修改智能体档案。"""
    def_id = _parse_uuid(definition_id_raw, "智能体档案不存在")
    if body.role_kind is not None and body.role_kind not in ALLOWED_SUBAGENT_TYPES:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"roleKind 必须为 general-purpose，禁止: {body.role_kind}",
            status_code=422,
        )
    normalized_autonomy: str | None
    normalized_autonomy = None
    if body.max_autonomy is not None:
        normalized_autonomy = body.max_autonomy.strip().upper()
        if normalized_autonomy not in AUTONOMY_ORDER:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"无效自主等级: {body.max_autonomy}",
                status_code=422,
            )
    cleaned_name: str | None
    cleaned_name = None
    if body.name is not None:
        cleaned_name = body.name.strip()
        if not cleaned_name:
            raise APIError(ErrorCode.VALIDATION_FAILED, "name 不能为空", status_code=422)

    cleaned_kb = _dedup_str_list(body.kb_space_ids) if body.kb_space_ids is not None else None
    cleaned_tools = (
        _validate_definition_tools(session, body.tool_ids) if body.tool_ids is not None else None
    )
    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        row = session.get(AgentDefinitionRecord, def_id)
        if row is None:
            raise not_found(message="智能体档案不存在")
        if body.expected_version is not None and body.expected_version != int(row.version):
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "智能体档案版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(row.version),
                },
                status_code=409,
            )

        before_snapshot = _definition_to_dict(row)
        fields_set = body.model_fields_set
        if cleaned_name is not None:
            row.name = cleaned_name
        if body.role_kind is not None:
            row.role_kind = body.role_kind
        if body.description is not None:
            row.description = body.description.strip()
        if "model_override" in fields_set:
            row.model_override = (
                None
                if body.model_override is None or not body.model_override.strip()
                else body.model_override.strip()
            )
        if "prompt_version_id" in fields_set:
            if (
                body.prompt_version_id is not None
                and session.get(PromptVersion, body.prompt_version_id) is None
            ):
                raise not_found(message="提示词版本不存在")
            row.prompt_version_id = body.prompt_version_id
        if cleaned_kb is not None:
            row.kb_space_ids_json = cleaned_kb
        if cleaned_tools is not None:
            row.tool_ids_json = cleaned_tools
        if normalized_autonomy is not None:
            row.max_autonomy = normalized_autonomy
        if body.enabled is not None:
            row.enabled = body.enabled

        row.version = int(row.version) + 1
        row.updated_at = _utc_now()
        session.flush()

        after_snapshot = _definition_to_dict(row)
        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="AgentDefinition",
            action="AgentDefinition.update",
            before=before_snapshot,
            after=after_snapshot,
            request_id=request_id,
            reason=None,
        )
        return {
            "id": str(row.id),
            "status": "updated",
            "version": int(row.version),
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": None,
        }

    result: dict[str, Any] = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="AgentDefinition.update",
        entity="AgentDefinition",
        entity_id=None,
        payload={
            "definitionId": str(def_id),
            "fields": sorted(body.model_fields_set),
            "name": cleaned_name,
            "roleKind": body.role_kind,
            "maxAutonomy": normalized_autonomy,
            "toolIds": cleaned_tools,
            "kbSpaceIds": cleaned_kb,
            "enabled": body.enabled,
            "expectedVersion": body.expected_version,
        },
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=work,
    )
    return result


def set_agent_definition_tools(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    definition_id_raw: str,
    body: AgentDefinitionToolsBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """设置智能体可用工具列表（经 ToolRegistryValidator 校验）。"""
    def_id = _parse_uuid(definition_id_raw, "智能体档案不存在")
    cleaned_tools = _validate_definition_tools(session, body.tool_ids)
    dispatcher = _build_dispatcher(session, permission_service)

    def work() -> dict[str, Any]:
        row = session.get(AgentDefinitionRecord, def_id)
        if row is None:
            raise not_found(message="智能体档案不存在")
        if body.expected_version is not None and body.expected_version != int(row.version):
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "智能体档案版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(row.version),
                },
                status_code=409,
            )

        before_tools = _str_list(row.tool_ids_json)
        row.tool_ids_json = cleaned_tools
        row.version = int(row.version) + 1
        row.updated_at = _utc_now()
        session.flush()

        audit_id = _record_audit(
            dispatcher,
            principal=principal,
            entity="AgentDefinition",
            action="AgentDefinition.set_tools",
            before={"id": str(row.id), "toolIds": before_tools, "version": int(row.version) - 1},
            after={"id": str(row.id), "toolIds": cleaned_tools, "version": int(row.version)},
            request_id=request_id,
            reason=None,
        )
        return {
            "id": str(row.id),
            "status": "updated",
            "version": int(row.version),
            "approvalId": None,
            "auditLogId": audit_id,
            "jobId": None,
            "toolIds": cleaned_tools,
        }

    result: dict[str, Any] = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="AgentDefinition.set_tools",
        entity="AgentDefinition",
        entity_id=None,
        payload={
            "definitionId": str(def_id),
            "toolIds": cleaned_tools,
            "expectedVersion": body.expected_version,
        },
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=work,
    )
    return result


__all__ = [
    "AgentDefinitionCreateBody",
    "AgentDefinitionToolsBody",
    "AgentDefinitionUpdateBody",
    "AgentModeUpdateBody",
    "AutonomyPolicyUpdateBody",
    "ModelConfigOut",
    "ModelConfigTestBody",
    "ModelConfigUpdateBody",
    "ScopeNarrowingUpdateBody",
    "create_agent_definition",
    "get_agent_definition",
    "get_agent_mode",
    "get_model_config",
    "list_agent_definitions",
    "list_autonomy_policies",
    "list_delegations",
    "list_scope_narrowing",
    "set_agent_definition_tools",
    "test_model_config",
    "update_agent_definition",
    "update_agent_mode",
    "update_autonomy_policy",
    "update_model_config",
    "update_scope_narrowing",
]
