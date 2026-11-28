"""P4-01b 智能体工具注册表与外部 HTTP MCP 服务器业务服务。"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

from pydantic import Field, StrictBool, StrictInt, StrictStr
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from crosserp.agent.crypto import (
    SecretKeyRing,
    mask_secret_fingerprint,
    reject_masked_secret_input,
)
from crosserp.agent.guard import ToolRegistryValidator, get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import AgentToolReg, McpServerRecord
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

AGENT_TOOL_SECRET_AAD = b"crosserp:agent_tool:v1"
MCP_SERVER_SECRET_AAD = b"crosserp:mcp_server:v1"
_BUILTIN_EPOCH = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9]+")


@dataclass(frozen=True)
class BuiltinToolSpec:
    """内置进程内 crosserp_* 工具元数据定义。"""

    id: UUID
    name: str
    kind: str
    execution_mode: str
    side_effect: str
    max_autonomy_level: str
    rate_limit_per_minute: int
    config_ref: str
    description: str


def _builtin_id(name: str) -> UUID:
    return uuid5(NAMESPACE_DNS, f"crosserp.builtin.agent_tool.{name}")


BUILTIN_ERP_TOOL_SPECS: tuple[BuiltinToolSpec, ...] = (
    BuiltinToolSpec(
        id=_builtin_id("crosserp_describe"),
        name="crosserp_describe",
        kind="erp",
        execution_mode="in_process",
        side_effect="none",
        max_autonomy_level="L1",
        rate_limit_per_minute=120,
        config_ref="builtin://crosserp_describe",
        description="查询本体实体定义与可用动作目录",
    ),
    BuiltinToolSpec(
        id=_builtin_id("crosserp_query"),
        name="crosserp_query",
        kind="erp",
        execution_mode="in_process",
        side_effect="none",
        max_autonomy_level="L1",
        rate_limit_per_minute=120,
        config_ref="builtin://crosserp_query",
        description="按当前登录人权限与范围查询只读业务数据",
    ),
    BuiltinToolSpec(
        id=_builtin_id("crosserp_dry_run"),
        name="crosserp_dry_run",
        kind="erp",
        execution_mode="in_process",
        side_effect="none",
        max_autonomy_level="L1",
        rate_limit_per_minute=60,
        config_ref="builtin://crosserp_dry_run",
        description="预演实体动作影响、权限与审批路径（不落库）",
    ),
    BuiltinToolSpec(
        id=_builtin_id("crosserp_execute"),
        name="crosserp_execute",
        kind="erp",
        execution_mode="in_process",
        side_effect="propose",
        max_autonomy_level="L2",
        rate_limit_per_minute=30,
        config_ref="builtin://crosserp_execute",
        description="提交受控实体动作提案（高风险进审批、中低风险受控执行）",
    ),
    BuiltinToolSpec(
        id=_builtin_id("crosserp_lineage"),
        name="crosserp_lineage",
        kind="erp",
        execution_mode="in_process",
        side_effect="none",
        max_autonomy_level="L1",
        rate_limit_per_minute=120,
        config_ref="builtin://crosserp_lineage",
        description="追溯业务记录与指标的原始导入及审计血缘",
    ),
)
BUILTIN_ERP_TOOL_BY_NAME: dict[str, BuiltinToolSpec] = {
    spec.name: spec for spec in BUILTIN_ERP_TOOL_SPECS
}
BUILTIN_ERP_TOOL_BY_ID: dict[UUID, BuiltinToolSpec] = {
    spec.id: spec for spec in BUILTIN_ERP_TOOL_SPECS
}


class AgentToolCreateBody(CamelModel):
    """新增智能体工具请求体（对齐 AgentToolInput）。"""

    name: StrictStr = Field(min_length=1, max_length=128)
    kind: Literal["erp", "web", "mcp", "http"]
    side_effect: Literal["none", "propose", "execute_l3"] = Field(alias="sideEffect")
    enabled: StrictBool = Field(default=True)
    allowed_roles: list[StrictStr] = Field(default_factory=list, alias="allowedRoles")
    rate_limit_per_minute: StrictInt = Field(default=60, ge=1, le=10000, alias="rateLimitPerMinute")
    max_autonomy_level: Literal["L0", "L1", "L2", "L3"] = Field(
        default="L1", alias="maxAutonomyLevel"
    )
    config_ref: StrictStr | None = Field(default=None, max_length=128, alias="configRef")
    execution_mode: StrictStr = Field(default="in_process", max_length=24, alias="executionMode")
    subagent_type: StrictStr = Field(default="general-purpose", max_length=64, alias="subagentType")
    secret: StrictStr | None = Field(default=None, max_length=2048)


class AgentToolUpdateBody(CamelModel):
    """更新智能体工具配置请求体。"""

    name: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    kind: Literal["erp", "web", "mcp", "http"] | None = Field(default=None)
    side_effect: Literal["none", "propose", "execute_l3"] | None = Field(
        default=None, alias="sideEffect"
    )
    enabled: StrictBool | None = Field(default=None)
    allowed_roles: list[StrictStr] | None = Field(default=None, alias="allowedRoles")
    rate_limit_per_minute: StrictInt | None = Field(
        default=None, ge=1, le=10000, alias="rateLimitPerMinute"
    )
    max_autonomy_level: Literal["L0", "L1", "L2", "L3"] | None = Field(
        default=None, alias="maxAutonomyLevel"
    )
    config_ref: StrictStr | None = Field(default=None, max_length=128, alias="configRef")
    execution_mode: StrictStr | None = Field(default=None, max_length=24, alias="executionMode")
    subagent_type: StrictStr | None = Field(default=None, max_length=64, alias="subagentType")
    secret: StrictStr | None = Field(default=None, max_length=2048)
    expected_version: StrictInt | None = Field(default=None, ge=0, alias="expectedVersion")


class AgentToolTestBody(CamelModel):
    """进程内 dry-run 测试工具可用性请求体（兼容 ActionInput）。"""

    input: dict[str, Any] | None = Field(default=None)
    params: dict[str, Any] | None = Field(default=None)
    note: StrictStr | None = Field(default=None, max_length=1000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, ge=0, alias="expectedVersion")


class McpServerCreateBody(CamelModel):
    """登记外部 HTTP MCP 服务器请求体。"""

    name: StrictStr = Field(min_length=1, max_length=128)
    transport: StrictStr = Field(default="http", max_length=24)
    endpoint_url: StrictStr | None = Field(
        default=None, min_length=1, max_length=512, alias="endpointUrl"
    )
    endpoint: StrictStr | None = Field(default=None, min_length=1, max_length=512)
    auth_header: StrictStr | None = Field(default=None, max_length=2048, alias="authHeader")
    token: StrictStr | None = Field(default=None, max_length=2048)
    enabled: StrictBool = Field(default=False)


class McpImportToolSpec(CamelModel):
    """MCP 服务器导入的单个工具定义。"""

    name: StrictStr = Field(min_length=1, max_length=128)
    side_effect: Literal["none", "propose", "execute_l3"] = Field(
        default="none", alias="sideEffect"
    )
    execution_mode: StrictStr | None = Field(default=None, max_length=24, alias="executionMode")
    allowed_roles: list[StrictStr] = Field(default_factory=list, alias="allowedRoles")
    rate_limit_per_minute: StrictInt = Field(default=60, ge=1, le=10000, alias="rateLimitPerMinute")
    max_autonomy_level: Literal["L0", "L1", "L2", "L3"] = Field(
        default="L1", alias="maxAutonomyLevel"
    )
    config_ref: StrictStr | None = Field(default=None, max_length=128, alias="configRef")
    subagent_type: StrictStr = Field(default="general-purpose", max_length=64, alias="subagentType")
    enabled: StrictBool | None = Field(default=None)


class McpServerImportBody(CamelModel):
    """发现并导入 MCP 工具请求体（兼容 ActionInput）。"""

    tools: list[McpImportToolSpec | StrictStr] | None = Field(default=None)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, ge=0, alias="expectedVersion")


def _build_dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    dispatcher.ai_mode = db_mode
    dispatcher.ai_enabled = db_mode == "normal"
    return dispatcher


def _parse_uuid(raw_id: str, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _secret_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _encrypt_secret(raw_secret: str, *, aad: bytes) -> tuple[str, str]:
    cleaned = reject_masked_secret_input(raw_secret)
    keyring = SecretKeyRing.from_env()
    _, ciphertext = keyring.encrypt(cleaned, aad=aad)
    return ciphertext, mask_secret_fingerprint(cleaned)


def _tool_snapshot(row: AgentToolReg, *, is_builtin: bool) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "kind": row.kind,
        "executionMode": row.execution_mode,
        "sideEffect": row.side_effect,
        "enabled": bool(row.enabled),
        "status": "enabled" if row.enabled else "disabled",
        "allowedRoles": [str(role) for role in row.allowed_roles_json],
        "rateLimitPerMinute": int(row.rate_limit_per_minute),
        "maxAutonomyLevel": row.max_autonomy_level,
        "configRef": row.config_ref,
        "hasSecret": row.secret_ciphertext is not None,
        "mcpServerId": None if row.mcp_server_id is None else str(row.mcp_server_id),
        "lastTestAt": None if row.last_test_at is None else row.last_test_at.isoformat(),
        "lastTestOk": row.last_test_ok,
        "builtin": is_builtin,
        "version": int(row.version),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _builtin_snapshot(spec: BuiltinToolSpec) -> dict[str, Any]:
    return {
        "id": str(spec.id),
        "name": spec.name,
        "kind": spec.kind,
        "executionMode": spec.execution_mode,
        "sideEffect": spec.side_effect,
        "enabled": True,
        "status": "enabled",
        "allowedRoles": [],
        "rateLimitPerMinute": int(spec.rate_limit_per_minute),
        "maxAutonomyLevel": spec.max_autonomy_level,
        "configRef": spec.config_ref,
        "hasSecret": False,
        "mcpServerId": None,
        "lastTestAt": None,
        "lastTestOk": None,
        "builtin": True,
        "description": spec.description,
        "version": 1,
        "createdAt": _BUILTIN_EPOCH.isoformat(),
        "updatedAt": _BUILTIN_EPOCH.isoformat(),
    }


def _mcp_server_snapshot(row: McpServerRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "transport": row.transport,
        "endpointUrl": row.endpoint_url,
        "hasAuth": row.auth_ciphertext is not None,
        "maskedAuth": row.masked_auth,
        "enabled": bool(row.enabled),
        "status": "enabled" if row.enabled else "disabled",
        "importedTools": list(row.imported_tools_json),
        "version": int(row.version),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _materialize_builtin_tool(session: Session, spec: BuiltinToolSpec) -> AgentToolReg:
    now = datetime.now(UTC)
    row = AgentToolReg(
        id=spec.id,
        name=spec.name,
        kind=spec.kind,
        execution_mode=spec.execution_mode,
        side_effect=spec.side_effect,
        enabled=True,
        allowed_roles_json=[],
        rate_limit_per_minute=spec.rate_limit_per_minute,
        max_autonomy_level=spec.max_autonomy_level,
        config_ref=spec.config_ref,
        secret_ciphertext=None,
        mcp_server_id=None,
        last_test_at=None,
        last_test_ok=None,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _resolve_tool_for_read(
    session: Session, tool_id_raw: str
) -> tuple[AgentToolReg | None, BuiltinToolSpec | None]:
    if tool_id_raw in BUILTIN_ERP_TOOL_BY_NAME:
        spec = BUILTIN_ERP_TOOL_BY_NAME[tool_id_raw]
        existing = session.scalar(select(AgentToolReg).where(AgentToolReg.name == spec.name))
        return existing, spec
    tool_uuid = _parse_uuid(tool_id_raw, "工具不存在")
    row = session.scalar(select(AgentToolReg).where(AgentToolReg.id == tool_uuid))
    if row is not None:
        return row, BUILTIN_ERP_TOOL_BY_NAME.get(row.name)
    if tool_uuid in BUILTIN_ERP_TOOL_BY_ID:
        spec = BUILTIN_ERP_TOOL_BY_ID[tool_uuid]
        by_name = session.scalar(select(AgentToolReg).where(AgentToolReg.name == spec.name))
        return by_name, spec
    raise not_found(message="工具不存在")


def _resolve_tool_for_write(session: Session, tool_id_raw: str) -> AgentToolReg:
    row, spec = _resolve_tool_for_read(session, tool_id_raw)
    if row is not None:
        return row
    assert spec is not None
    return _materialize_builtin_tool(session, spec)


def _sort_key_tool(field: str) -> Callable[[dict[str, Any]], Any]:
    mapping: dict[str, Callable[[dict[str, Any]], Any]] = {
        "id": lambda item: str(item["id"]),
        "name": lambda item: str(item["name"]).casefold(),
        "kind": lambda item: str(item["kind"]),
        "sideEffect": lambda item: str(item["sideEffect"]),
        "enabled": lambda item: bool(item["enabled"]),
        "rateLimitPerMinute": lambda item: int(item["rateLimitPerMinute"]),
        "maxAutonomyLevel": lambda item: str(item["maxAutonomyLevel"]),
        "createdAt": lambda item: str(item["createdAt"]),
        "updatedAt": lambda item: str(item["updatedAt"]),
    }
    if field not in mapping:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"不支持的排序字段: {field}",
            status_code=422,
        )
    return mapping[field]


def _sort_items(items: list[dict[str, Any]], sort: str | None) -> list[dict[str, Any]]:
    if sort is None or sort.strip() == "":
        return sorted(items, key=lambda item: (not bool(item["builtin"]), str(item["name"])))
    ordered = list(items)
    parts = [part.strip() for part in sort.split(",") if part.strip()]
    if not parts:
        return sorted(items, key=lambda item: (not bool(item["builtin"]), str(item["name"])))
    for part in reversed(parts):
        desc = part.startswith("-")
        field = part[1:] if desc else part
        key_fn = _sort_key_tool(field)
        ordered.sort(key=key_fn, reverse=desc)
    return ordered


def list_agent_tools(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询工具注册表（自动补全展示内置 5 个进程内 crosserp_* 工具，永不回显密钥）。"""
    permission_service.require(principal, "agent_tool:read")
    db_rows = list(session.scalars(select(AgentToolReg)))
    by_name: dict[str, AgentToolReg] = {row.name: row for row in db_rows}

    merged: list[dict[str, Any]] = []
    for spec in BUILTIN_ERP_TOOL_SPECS:
        if spec.name in by_name:
            merged.append(_tool_snapshot(by_name[spec.name], is_builtin=True))
        else:
            merged.append(_builtin_snapshot(spec))

    for row in db_rows:
        if row.name not in BUILTIN_ERP_TOOL_BY_NAME:
            merged.append(_tool_snapshot(row, is_builtin=False))

    if q is not None and q.strip() != "":
        needle = q.strip().casefold()
        merged = [
            item
            for item in merged
            if needle in str(item["id"]).casefold()
            or needle in str(item["name"]).casefold()
            or needle in str(item["kind"]).casefold()
            or needle in str(item["sideEffect"]).casefold()
            or needle in str(item["status"]).casefold()
        ]

    ordered = _sort_items(merged, sort)
    total = len(ordered)
    start = (page - 1) * page_size
    page_items = ordered[start : start + page_size]
    serialized = [permission_service.serialize(principal, item, {}) for item in page_items]
    return {"items": serialized, "page": page, "pageSize": page_size, "total": total}


def get_agent_tool(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    tool_id: str,
) -> dict[str, Any]:
    """查询工具详情与配置（仅回 configRef，永不返回 secret_ciphertext）。"""
    permission_service.require(principal, "agent_tool:read")
    row, spec = _resolve_tool_for_read(session, tool_id)
    if row is not None:
        snapshot = _tool_snapshot(row, is_builtin=spec is not None)
    else:
        assert spec is not None
        snapshot = _builtin_snapshot(spec)
    return permission_service.serialize(principal, snapshot, {})


def create_agent_tool(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: AgentToolCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """新建注册工具，严格执行 ToolRegistryValidator 校验与加密入库。"""
    permission_service.require(principal, "agent_tool:create")
    cleaned_name = body.name.strip()
    ToolRegistryValidator.validate_tool(
        name=cleaned_name,
        kind=body.kind,
        execution_mode=body.execution_mode.strip(),
        side_effect=body.side_effect,
        subagent_type=body.subagent_type.strip(),
    )

    payload_for_idempotency = body.model_dump(
        by_alias=True, mode="json", exclude={"secret"}, exclude_unset=True
    )
    if body.secret is not None:
        payload_for_idempotency["secretDigest"] = _secret_digest(body.secret)

    dispatcher = _build_dispatcher(session, permission_service)

    def _work() -> dict[str, Any]:
        if cleaned_name in BUILTIN_ERP_TOOL_BY_NAME:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                f"工具名称与系统内置工具冲突: {cleaned_name}",
                status_code=409,
            )
        existing = session.scalar(select(AgentToolReg).where(AgentToolReg.name == cleaned_name))
        if existing is not None:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                f"工具名称已存在: {cleaned_name}",
                status_code=409,
            )

        ciphertext = cast(str | None, None)
        if body.secret is not None:
            ciphertext, _ = _encrypt_secret(body.secret, aad=AGENT_TOOL_SECRET_AAD)

        now = datetime.now(UTC)
        row = AgentToolReg(
            id=uuid4(),
            name=cleaned_name,
            kind=body.kind,
            execution_mode=body.execution_mode.strip(),
            side_effect=body.side_effect,
            enabled=bool(body.enabled),
            allowed_roles_json=[role.strip() for role in body.allowed_roles if role.strip()],
            rate_limit_per_minute=int(body.rate_limit_per_minute),
            max_autonomy_level=body.max_autonomy_level,
            config_ref=None if body.config_ref is None else body.config_ref.strip(),
            secret_ciphertext=ciphertext,
            mcp_server_id=None,
            last_test_at=None,
            last_test_ok=None,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()

        snapshot = _tool_snapshot(row, is_builtin=False)
        audit_row = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="AgentTool",
            action="AgentTool.create",
            diff={"before": None, "after": snapshot},
            request_id=request_id,
        )
        return {
            "id": str(row.id),
            "name": row.name,
            "status": "enabled" if row.enabled else "disabled",
            "version": int(row.version),
            "auditLogId": str(audit_row.id),
            "tool": snapshot,
        }

    result = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:create",
        risk_tier=RiskTier.CRITICAL,
        action="AgentTool.create",
        entity="AgentTool",
        entity_id=None,
        payload=payload_for_idempotency,
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=_work,
    )
    return dict(result)


def update_agent_tool(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    tool_id: str,
    body: AgentToolUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """更新智能体工具配置；改名或改执行模式必须重过 ToolRegistryValidator。"""
    permission_service.require(principal, "agent_tool:write")
    payload_for_idempotency = body.model_dump(
        by_alias=True, mode="json", exclude={"secret"}, exclude_unset=True
    )
    payload_for_idempotency["toolId"] = tool_id
    if body.secret is not None:
        payload_for_idempotency["secretDigest"] = _secret_digest(body.secret)

    dispatcher = _build_dispatcher(session, permission_service)

    def _work() -> dict[str, Any]:
        row = _resolve_tool_for_write(session, tool_id)
        if body.expected_version is not None and body.expected_version != int(row.version):
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "工具版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(row.version),
                },
                status_code=409,
            )

        before = _tool_snapshot(row, is_builtin=row.name in BUILTIN_ERP_TOOL_BY_NAME)
        next_name = row.name if body.name is None else body.name.strip()
        next_kind = row.kind if body.kind is None else body.kind
        next_mode = (
            row.execution_mode if body.execution_mode is None else body.execution_mode.strip()
        )
        next_side_effect = row.side_effect if body.side_effect is None else body.side_effect
        next_subagent_type = (
            "general-purpose" if body.subagent_type is None else body.subagent_type.strip()
        )

        ToolRegistryValidator.validate_tool(
            name=next_name,
            kind=next_kind,
            execution_mode=next_mode,
            side_effect=next_side_effect,
            subagent_type=next_subagent_type,
        )

        if next_name != row.name:
            if next_name in BUILTIN_ERP_TOOL_BY_NAME:
                raise APIError(
                    ErrorCode.CONFLICT_VERSION,
                    f"工具名称与系统内置工具冲突: {next_name}",
                    status_code=409,
                )
            dup = session.scalar(
                select(AgentToolReg).where(
                    AgentToolReg.name == next_name,
                    AgentToolReg.id != row.id,
                )
            )
            if dup is not None:
                raise APIError(
                    ErrorCode.CONFLICT_VERSION,
                    f"工具名称已存在: {next_name}",
                    status_code=409,
                )

        if body.secret is not None:
            ciphertext, _ = _encrypt_secret(body.secret, aad=AGENT_TOOL_SECRET_AAD)
            row.secret_ciphertext = ciphertext

        row.name = next_name
        row.kind = next_kind
        row.execution_mode = next_mode
        row.side_effect = next_side_effect
        if body.enabled is not None:
            row.enabled = bool(body.enabled)
        if body.allowed_roles is not None:
            row.allowed_roles_json = [role.strip() for role in body.allowed_roles if role.strip()]
        if body.rate_limit_per_minute is not None:
            row.rate_limit_per_minute = int(body.rate_limit_per_minute)
        if body.max_autonomy_level is not None:
            row.max_autonomy_level = body.max_autonomy_level
        if "config_ref" in body.model_fields_set:
            row.config_ref = None if body.config_ref is None else body.config_ref.strip()

        row.version = int(row.version) + 1
        row.updated_at = datetime.now(UTC)
        session.flush()

        after = _tool_snapshot(row, is_builtin=row.name in BUILTIN_ERP_TOOL_BY_NAME)
        audit_row = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="AgentTool",
            action="AgentTool.update",
            diff={"before": before, "after": after},
            request_id=request_id,
        )
        return {
            "id": str(row.id),
            "name": row.name,
            "status": "enabled" if row.enabled else "disabled",
            "version": int(row.version),
            "auditLogId": str(audit_row.id),
            "tool": after,
        }

    result = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="AgentTool.update",
        entity="AgentTool",
        entity_id=None,
        payload=payload_for_idempotency,
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=_work,
    )
    return dict(result)


def test_agent_tool(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    tool_id: str,
    body: AgentToolTestBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """进程内 dry-run 测试工具可用性并更新 last_test_at/last_test_ok。"""
    permission_service.require(principal, "agent_tool:write")
    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    payload["toolId"] = tool_id

    dispatcher = _build_dispatcher(session, permission_service)

    def _work() -> dict[str, Any]:
        row = _resolve_tool_for_write(session, tool_id)
        if body.expected_version is not None and body.expected_version != int(row.version):
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "工具版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(row.version),
                },
                status_code=409,
            )

        ToolRegistryValidator.validate_tool(
            name=row.name,
            kind=row.kind,
            execution_mode=row.execution_mode,
            side_effect=row.side_effect,
            subagent_type="general-purpose",
        )
        before = _tool_snapshot(row, is_builtin=row.name in BUILTIN_ERP_TOOL_BY_NAME)
        now = datetime.now(UTC)
        test_ok = bool(row.enabled)
        row.last_test_at = now
        row.last_test_ok = test_ok
        row.version = int(row.version) + 1
        row.updated_at = now
        session.flush()

        after = _tool_snapshot(row, is_builtin=row.name in BUILTIN_ERP_TOOL_BY_NAME)
        audit_row = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="AgentTool",
            action="AgentTool.test",
            diff={"before": before, "after": after},
            request_id=request_id,
            reason=body.reason,
        )
        return {
            "id": str(row.id),
            "name": row.name,
            "status": "ok" if test_ok else "disabled",
            "ok": test_ok,
            "dryRun": True,
            "lastTestAt": now.isoformat(),
            "lastTestOk": test_ok,
            "version": int(row.version),
            "auditLogId": str(audit_row.id),
        }

    result = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.LOW,
        action="AgentTool.test",
        entity="AgentTool",
        entity_id=None,
        payload=payload,
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=_work,
    )
    return dict(result)


_MCP_SORT_COLUMNS: dict[str, Any] = {
    "id": McpServerRecord.id,
    "name": McpServerRecord.name,
    "transport": McpServerRecord.transport,
    "enabled": McpServerRecord.enabled,
    "createdAt": McpServerRecord.created_at,
    "updatedAt": McpServerRecord.updated_at,
}


def _resolve_mcp_ordering(sort: str | None) -> list[Any]:
    default_order = [McpServerRecord.created_at.desc(), McpServerRecord.id.desc()]
    if sort is None or sort.strip() == "":
        return default_order
    clauses: list[Any] = []
    for raw_part in sort.split(","):
        part = raw_part.strip()
        if not part:
            continue
        desc = part.startswith("-")
        field = part[1:] if desc else part
        if field not in _MCP_SORT_COLUMNS:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        col = _MCP_SORT_COLUMNS[field]
        clauses.append(col.desc() if desc else col.asc())
    if not clauses:
        return default_order
    return clauses


def list_mcp_servers(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询外部 MCP 服务器列表（仅回显 hasAuth/maskedAuth）。"""
    permission_service.require(principal, "agent_tool:read")
    stmt = select(McpServerRecord)
    if q is not None and q.strip() != "":
        needle = q.strip()
        pattern = f"%{needle}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(McpServerRecord.id, needle),
                McpServerRecord.name.ilike(pattern),
                McpServerRecord.transport.ilike(pattern),
                McpServerRecord.endpoint_url.ilike(pattern),
            )
        )
    stmt = stmt.order_by(*_resolve_mcp_ordering(sort))
    rows = list(session.scalars(stmt))
    total = len(rows)
    start = (page - 1) * page_size
    page_rows = rows[start : start + page_size]
    items = [
        permission_service.serialize(principal, _mcp_server_snapshot(row), {}) for row in page_rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def _resolve_mcp_endpoint_url(body: McpServerCreateBody) -> str:
    if body.endpoint_url is not None and body.endpoint_url.strip():
        return body.endpoint_url.strip()
    if body.endpoint is not None and body.endpoint.strip():
        return body.endpoint.strip()
    raise APIError(
        ErrorCode.VALIDATION_FAILED,
        "MCP endpointUrl 不能为空",
        status_code=422,
    )


def _resolve_mcp_auth_input(body: McpServerCreateBody) -> str | None:
    if body.auth_header is not None and body.token is not None:
        if body.auth_header.strip() != body.token.strip():
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "不能同时传入不一致的 authHeader 与 token",
                status_code=422,
            )
        return body.auth_header
    if body.auth_header is not None:
        return body.auth_header
    if body.token is not None:
        return body.token
    return None


def create_mcp_server(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: McpServerCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """登记外部 HTTP MCP 服务器（强制拒绝 stdio、凭据 AEAD 加密、默认停用）。"""
    permission_service.require(principal, "agent_tool:write")
    cleaned_name = body.name.strip()
    if not cleaned_name:
        raise APIError(ErrorCode.VALIDATION_FAILED, "MCP 服务器名称不能为空", status_code=422)
    transport = body.transport.strip()
    endpoint_url = _resolve_mcp_endpoint_url(body)

    ToolRegistryValidator.validate_mcp_server(
        name=cleaned_name,
        transport=transport,
        endpoint_url=endpoint_url,
    )

    raw_auth = _resolve_mcp_auth_input(body)
    payload_for_idempotency = body.model_dump(
        by_alias=True, mode="json", exclude={"auth_header", "token"}, exclude_unset=True
    )
    payload_for_idempotency["endpointUrl"] = endpoint_url
    if raw_auth is not None:
        payload_for_idempotency["authDigest"] = _secret_digest(raw_auth)

    dispatcher = _build_dispatcher(session, permission_service)

    def _work() -> dict[str, Any]:
        existing = session.scalar(
            select(McpServerRecord).where(McpServerRecord.name == cleaned_name)
        )
        if existing is not None:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                f"MCP 服务器已登记: {cleaned_name}",
                status_code=409,
            )

        ciphertext = cast(str | None, None)
        masked_auth = cast(str | None, None)
        if raw_auth is not None:
            ciphertext, masked_auth = _encrypt_secret(raw_auth, aad=MCP_SERVER_SECRET_AAD)

        now = datetime.now(UTC)
        row = McpServerRecord(
            id=uuid4(),
            name=cleaned_name,
            transport=transport,
            endpoint_url=endpoint_url,
            auth_ciphertext=ciphertext,
            masked_auth=masked_auth,
            enabled=bool(body.enabled),
            imported_tools_json=[],
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()

        snapshot = _mcp_server_snapshot(row)
        audit_row = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="McpServer",
            action="McpServer.create",
            diff={"before": None, "after": snapshot},
            request_id=request_id,
        )
        return {
            "id": str(row.id),
            "name": row.name,
            "status": "enabled" if row.enabled else "disabled",
            "enabled": bool(row.enabled),
            "hasAuth": row.auth_ciphertext is not None,
            "maskedAuth": row.masked_auth,
            "version": int(row.version),
            "auditLogId": str(audit_row.id),
            "mcpServer": snapshot,
        }

    result = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="McpServer.create",
        entity="McpServer",
        entity_id=None,
        payload=payload_for_idempotency,
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=_work,
    )
    return dict(result)


def _default_probe_tool_name(server: McpServerRecord) -> str:
    slug = _SLUG_RE.sub("_", server.name.strip().casefold()).strip("_")
    if not slug:
        slug = server.id.hex[:8]
    return f"mcp_{slug[:48]}_probe"


def _normalize_import_tools(
    server: McpServerRecord, body: McpServerImportBody
) -> list[McpImportToolSpec]:
    if body.tools is None or len(body.tools) == 0:
        return [
            McpImportToolSpec(
                name=_default_probe_tool_name(server),
                sideEffect="none",
                executionMode=server.transport,
                allowedRoles=[],
                rateLimitPerMinute=60,
                maxAutonomyLevel="L1",
                configRef=f"mcp://{server.id}",
                subagentType="general-purpose",
            )
        ]

    normalized: list[McpImportToolSpec] = []
    for item in body.tools:
        if isinstance(item, McpImportToolSpec):
            normalized.append(item)
        else:
            normalized.append(
                McpImportToolSpec(
                    name=str(item),
                    sideEffect="none",
                    executionMode=server.transport,
                    allowedRoles=[],
                    rateLimitPerMinute=60,
                    maxAutonomyLevel="L1",
                    configRef=f"mcp://{server.id}",
                    subagentType="general-purpose",
                )
            )
    return normalized


def import_mcp_server_tools(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    server_id: str,
    body: McpServerImportBody,
    idempotency_key: str | None,
    request_id: str | None,
) -> dict[str, Any]:
    """发现并导入 MCP 工具（全部过 ToolRegistryValidator，导入工具默认 enabled=False）。"""
    permission_service.require(principal, "agent_tool:write")
    payload = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    payload["serverId"] = server_id

    dispatcher = _build_dispatcher(session, permission_service)

    def _work() -> dict[str, Any]:
        server_uuid = _parse_uuid(server_id, "MCP 服务器不存在")
        server = session.scalar(select(McpServerRecord).where(McpServerRecord.id == server_uuid))
        if server is None:
            raise not_found(message="MCP 服务器不存在")

        if body.expected_version is not None and body.expected_version != int(server.version):
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "MCP 服务器版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(server.version),
                },
                status_code=409,
            )

        ToolRegistryValidator.validate_mcp_server(
            name=server.name,
            transport=server.transport,
            endpoint_url=server.endpoint_url,
        )

        before = _mcp_server_snapshot(server)
        specs = _normalize_import_tools(server, body)
        seen_names: set[str] = set()
        for spec in specs:
            cleaned_tool_name = spec.name.strip()
            exec_mode = (
                server.transport if spec.execution_mode is None else spec.execution_mode.strip()
            )
            ToolRegistryValidator.validate_tool(
                name=cleaned_tool_name,
                kind="mcp",
                execution_mode=exec_mode,
                side_effect=spec.side_effect,
                subagent_type=spec.subagent_type.strip(),
            )
            if cleaned_tool_name in seen_names:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    f"导入清单包含重复工具名称: {cleaned_tool_name}",
                    status_code=422,
                )
            seen_names.add(cleaned_tool_name)

        now = datetime.now(UTC)
        imported_snapshots: list[dict[str, Any]] = []
        imported_names = list(server.imported_tools_json)

        for spec in specs:
            cleaned_tool_name = spec.name.strip()
            if cleaned_tool_name in BUILTIN_ERP_TOOL_BY_NAME:
                raise APIError(
                    ErrorCode.CONFLICT_VERSION,
                    f"导入工具名称与系统内置工具冲突: {cleaned_tool_name}",
                    status_code=409,
                )
            exec_mode = (
                server.transport if spec.execution_mode is None else spec.execution_mode.strip()
            )
            cfg_ref = (
                f"mcp://{server.id}/{cleaned_tool_name}"
                if spec.config_ref is None
                else spec.config_ref.strip()
            )
            existing = session.scalar(
                select(AgentToolReg).where(AgentToolReg.name == cleaned_tool_name)
            )
            if existing is not None:
                if existing.mcp_server_id != server.id:
                    raise APIError(
                        ErrorCode.CONFLICT_VERSION,
                        f"工具名称已被其他来源占用: {cleaned_tool_name}",
                        status_code=409,
                    )
                existing.execution_mode = exec_mode
                existing.side_effect = spec.side_effect
                existing.enabled = False
                existing.allowed_roles_json = [
                    role.strip() for role in spec.allowed_roles if role.strip()
                ]
                existing.rate_limit_per_minute = int(spec.rate_limit_per_minute)
                existing.max_autonomy_level = spec.max_autonomy_level
                existing.config_ref = cfg_ref
                existing.version = int(existing.version) + 1
                existing.updated_at = now
                tool_row = existing
            else:
                tool_row = AgentToolReg(
                    id=uuid4(),
                    name=cleaned_tool_name,
                    kind="mcp",
                    execution_mode=exec_mode,
                    side_effect=spec.side_effect,
                    enabled=False,
                    allowed_roles_json=[
                        role.strip() for role in spec.allowed_roles if role.strip()
                    ],
                    rate_limit_per_minute=int(spec.rate_limit_per_minute),
                    max_autonomy_level=spec.max_autonomy_level,
                    config_ref=cfg_ref,
                    secret_ciphertext=None,
                    mcp_server_id=server.id,
                    last_test_at=None,
                    last_test_ok=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(tool_row)
            session.flush()
            imported_snapshots.append(_tool_snapshot(tool_row, is_builtin=False))
            if cleaned_tool_name not in imported_names:
                imported_names.append(cleaned_tool_name)

        server.imported_tools_json = imported_names
        server.version = int(server.version) + 1
        server.updated_at = now
        session.flush()

        after = _mcp_server_snapshot(server)
        audit_row = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="McpServer",
            action="McpServer.import",
            diff={"before": before, "after": after},
            request_id=request_id,
            reason=body.reason,
        )
        return {
            "id": str(server.id),
            "name": server.name,
            "status": "imported",
            "importedCount": len(imported_snapshots),
            "importedTools": imported_snapshots,
            "version": int(server.version),
            "auditLogId": str(audit_row.id),
        }

    result = dispatcher.dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="McpServer.import",
        entity="McpServer",
        entity_id=None,
        payload=payload,
        idempotency_key=idempotency_key,
        request_id=request_id,
        business_action=_work,
    )
    return dict(result)


__all__ = [
    "AGENT_TOOL_SECRET_AAD",
    "BUILTIN_ERP_TOOL_BY_ID",
    "BUILTIN_ERP_TOOL_BY_NAME",
    "BUILTIN_ERP_TOOL_SPECS",
    "MCP_SERVER_SECRET_AAD",
    "AgentToolCreateBody",
    "AgentToolTestBody",
    "AgentToolUpdateBody",
    "BuiltinToolSpec",
    "McpImportToolSpec",
    "McpServerCreateBody",
    "McpServerImportBody",
    "create_agent_tool",
    "create_mcp_server",
    "get_agent_tool",
    "import_mcp_server_tools",
    "list_agent_tools",
    "list_mcp_servers",
    "test_agent_tool",
    "update_agent_tool",
]
