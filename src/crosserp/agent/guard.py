"""P4 工具安全校验、委托通行证签发与零缓存实时守卫中间件。"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.auth.sessions import _digest as hash_session_token
from crosserp.db.schema import (
    AgentStoreScope,
    AgentWarehouseScope,
    AppSetting,
    AppUser,
    Delegation,
    UserRole,
    UserSession,
)
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import ActorType, Principal

_FORBIDDEN_WORDS = frozenset(
    {"bash", "shell", "exec", "subprocess", "sandbox", "filesystem", "docker", "code_exec"}
)
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_ALNUM = re.compile(r"[^a-zA-Z0-9]+")

BUILTIN_INPROCESS_TOOLS: frozenset[str] = frozenset(
    {
        "crosserp_describe",
        "crosserp_query",
        "crosserp_dry_run",
        "crosserp_execute",
        "crosserp_lineage",
        "crosserp_ui",
        "crosserp_upload_read",
        "write_todos",
        "task_note",
        "history_search",
        "history_read",
        "list_uploaded_files",
        "inspect_run_status",
        "ask_clarification",
        "present_files",
        "task",
    }
)
ALLOWED_SUBAGENT_TYPES: frozenset[str] = frozenset(
    {
        "general-purpose",
        "erp-data-entry",
        "erp-recon-auditor",
    }
)
_CUSTOM_SUBAGENT_RE = re.compile(r"^custom-[a-z0-9][a-z0-9_-]{0,47}$")
ALLOWED_MCP_TRANSPORTS: frozenset[str] = frozenset({"http", "streamable_http"})
AUTONOMY_ORDER: dict[str, int] = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}


def is_allowed_subagent_type(subagent_type: str) -> bool:
    """校验子智能体类型是否属于受控白名单且不含任何代码执行关键字。"""
    cleaned = subagent_type.strip()
    if not cleaned:
        return False
    if tokenize_identifier(cleaned) & _FORBIDDEN_WORDS:
        return False
    if cleaned in ALLOWED_SUBAGENT_TYPES:
        return True
    return bool(_CUSTOM_SUBAGENT_RE.fullmatch(cleaned))


def tokenize_identifier(value: str) -> set[str]:
    """按驼峰和分隔符分词，防止子串误杀 crosserp_execute 等合法名称。"""
    split_camel = _CAMEL_BOUNDARY.sub(" ", value)
    parts = _NON_ALNUM.split(split_camel)
    tokens: set[str] = set()
    for part in parts:
        cleaned = part.strip().casefold()
        if cleaned:
            tokens.add(cleaned)
    return tokens


class ToolRegistryValidator:
    """进程内工具与 HTTP MCP 注册表的双层安全校验器。"""

    @staticmethod
    def validate_tool(
        *,
        name: str,
        kind: str,
        execution_mode: str,
        side_effect: str,
        subagent_type: str,
    ) -> None:
        cleaned_name = name.strip()
        if not cleaned_name:
            raise APIError(ErrorCode.VALIDATION_FAILED, "工具名称不能为空", status_code=422)
        if not is_allowed_subagent_type(subagent_type):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"禁止的子智能体类型: {subagent_type}",
                status_code=422,
            )
        tokens = tokenize_identifier(cleaned_name)
        hit = sorted(tokens & _FORBIDDEN_WORDS)
        if hit:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"禁止注册含代码执行/沙箱关键字的工具: {', '.join(hit)}",
                status_code=422,
            )
        if kind == "mcp":
            if execution_mode not in {"in_process", "http", "streamable_http"}:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "MCP 工具仅允许 HTTP/in_process 传输，禁止 stdio 或本地命令执行",
                    status_code=422,
                )
        elif execution_mode != "in_process":
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"禁止的执行模式: {execution_mode}，必须为 in_process",
                status_code=422,
            )
        if side_effect not in {"none", "propose", "execute_l3"}:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"无效的 sideEffect: {side_effect}",
                status_code=422,
            )

    @staticmethod
    def validate_mcp_server(*, name: str, transport: str, endpoint_url: str) -> None:
        tokens = tokenize_identifier(name)
        hit = sorted(tokens & _FORBIDDEN_WORDS)
        if hit:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"禁止的 MCP 服务器名称关键字: {', '.join(hit)}",
                status_code=422,
            )
        if transport not in ALLOWED_MCP_TRANSPORTS:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"仅允许 http/streamable_http 传输，禁止 {transport}",
                status_code=422,
            )
        lowered_url = endpoint_url.strip().casefold()
        if not (lowered_url.startswith("http://") or lowered_url.startswith("https://")):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "MCP endpointUrl 必须使用 http:// 或 https:// 协议",
                status_code=422,
            )


class _AiModeSettingValue(BaseModel):
    mode: str


def get_ai_mode(session: Session) -> str:
    """零缓存读取数据库中的 AI 运行模式（normal/degraded/off）。"""
    row = session.get(AppSetting, "ai_mode")
    if row is None or row.value_json is None:
        return "normal"
    try:
        parsed = _AiModeSettingValue.model_validate(row.value_json)
        raw_val = parsed.mode
    except ValidationError:
        raw_val = str(row.value_json)
    mode = raw_val.strip().casefold()
    if mode not in {"normal", "degraded", "off"}:
        return "normal"
    return mode


def set_ai_mode(session: Session, mode: str, *, updated_by: UUID | None) -> str:
    """更新 AI 总开关；关闭时立即撤销所有活跃委托通行证。"""
    normalized = mode.strip().casefold()
    if normalized not in {"normal", "degraded", "off"}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED, "mode 必须是 normal、degraded 或 off", status_code=422
        )
    now = datetime.now(UTC)
    row = session.get(AppSetting, "ai_mode")
    if row is None:
        row = AppSetting(
            key="ai_mode",
            value_json={"mode": normalized},
            updated_at=now,
            updated_by=updated_by,
        )
        session.add(row)
    else:
        row.value_json = {"mode": normalized}
        row.updated_at = now
        row.updated_by = updated_by
    if normalized == "off":
        active_rows = list(session.scalars(select(Delegation).where(Delegation.status == "active")))
        for item in active_rows:
            item.status = "revoked"
            item.revoke_reason = "ai_off"
            item.updated_at = now
    session.flush()
    return normalized


def verify_initiator_match(principal: Principal, initiator_user_id: str) -> None:
    """校验前端传入的 initiator.userId 与服务端会话用户一致，否则 409。"""
    effective = principal.effective_user_id
    if effective is None or str(effective) != str(initiator_user_id).strip():
        raise APIError(
            ErrorCode.AI_INITIATOR_MISMATCH,
            "发起人快照与当前登录会话不一致",
            status_code=409,
        )


def resolve_session_id_for_principal(
    session: Session, principal: Principal, raw_cookie: str | None
) -> str:
    """把当前请求的会话哈希 ID 或 API Token ID 统一规范化用于 Delegation 绑定。"""
    if raw_cookie:
        return hash_session_token(raw_cookie)
    if principal.session_id:
        return principal.session_id
    return f"token:{principal.user_id}"


class DelegationManager:
    """无感委托通行证签发、静默续期与作废管理器。"""

    @staticmethod
    def issue_or_renew(
        session: Session,
        *,
        user: AppUser,
        session_id: str,
        thread_id: str | None,
        run_id: str | None,
        scopes: Sequence[str],
        max_autonomy: str,
        ttl_minutes: int,
    ) -> Delegation:
        now = datetime.now(UTC)
        if get_ai_mode(session) == "off":
            raise APIError(
                ErrorCode.AI_MODE_OFF, "AI 已关闭，禁止签发或续期委托通行证", status_code=409
            )
        if not user.is_active:
            raise APIError(ErrorCode.AUTH_REQUIRED, "用户已停用")
        if max_autonomy not in AUTONOMY_ORDER:
            raise APIError(
                ErrorCode.VALIDATION_FAILED, f"无效自主等级: {max_autonomy}", status_code=422
            )

        existing = session.scalar(
            select(Delegation)
            .where(
                Delegation.user_id == user.id,
                Delegation.session_id == session_id,
                Delegation.thread_id == thread_id,
                Delegation.status == "active",
            )
            .order_by(Delegation.created_at.desc())
        )
        sorted_scopes = sorted({str(item) for item in scopes})
        if (
            existing is not None
            and existing.permissions_epoch == int(user.permission_version)
            and existing.expires_at > now
        ):
            existing.run_id = run_id if run_id is not None else existing.run_id
            existing.last_seen_at = now
            existing.updated_at = now
            existing.expires_at = now + timedelta(minutes=ttl_minutes)
            session.flush()
            return existing

        if existing is not None and existing.permissions_epoch != int(user.permission_version):
            existing.status = "revoked"
            existing.revoke_reason = "permission_changed"
            existing.updated_at = now

        row = Delegation(
            id=uuid4(),
            user_id=user.id,
            session_id=session_id,
            thread_id=thread_id,
            run_id=run_id,
            scopes=sorted_scopes,
            permissions_epoch=int(user.permission_version),
            max_autonomy=max_autonomy,
            status="active",
            revoke_reason=None,
            last_seen_at=now,
            expires_at=now + timedelta(minutes=ttl_minutes),
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        return row

    @staticmethod
    def revoke_matching(
        session: Session,
        *,
        reason: str,
        user_id: UUID | None,
        session_id: str | None,
        run_id: str | None,
    ) -> int:
        now = datetime.now(UTC)
        stmt = select(Delegation).where(Delegation.status == "active")
        if user_id is not None:
            stmt = stmt.where(Delegation.user_id == user_id)
        if session_id is not None:
            stmt = stmt.where(Delegation.session_id == session_id)
        if run_id is not None:
            stmt = stmt.where(Delegation.run_id == run_id)
        rows = list(session.scalars(stmt))
        for row in rows:
            row.status = "revoked"
            row.revoke_reason = reason
            row.updated_at = now
        session.flush()
        return len(rows)


@dataclass(frozen=True)
class GuardCheckResult:
    """每次模型或工具调用前的实时守卫校验结果。"""

    delegation_id: str
    effective_permissions: frozenset[str]
    max_autonomy: str
    ai_mode: str


class CrossErpGuardMiddleware:
    """步骤间无缓存实时守卫与子智能体交集收窄校验。"""

    @staticmethod
    def check_before_call(
        session: Session,
        *,
        permission_service: PermissionService,
        principal: Principal,
        delegation_id: UUID,
        raw_session_token: str | None,
        required_permission: str | None,
    ) -> GuardCheckResult:
        now = datetime.now(UTC)
        ai_mode = get_ai_mode(session)
        if ai_mode == "off":
            DelegationManager.revoke_matching(
                session, reason="ai_off", user_id=None, session_id=None, run_id=None
            )
            raise APIError(ErrorCode.AI_MODE_OFF, "AI 已关闭，工具调用立即中断", status_code=409)

        delegation = session.get(Delegation, delegation_id)
        if delegation is None:
            raise APIError(ErrorCode.DELEGATION_INVALID, "委托通行证不存在", status_code=401)

        if delegation.status != "active":
            raise APIError(
                ErrorCode.DELEGATION_INVALID,
                f"委托通行证已失效: {delegation.revoke_reason or delegation.status}",
                status_code=401,
            )

        if delegation.expires_at <= now:
            delegation.status = "expired"
            delegation.revoke_reason = "session_expired"
            delegation.updated_at = now
            session.flush()
            raise APIError(ErrorCode.DELEGATION_INVALID, "委托通行证已过期", status_code=401)

        user = session.get(AppUser, delegation.user_id)
        if user is None or not user.is_active:
            delegation.status = "revoked"
            delegation.revoke_reason = "disabled"
            delegation.updated_at = now
            session.flush()
            raise APIError(ErrorCode.DELEGATION_INVALID, "被代表用户已停用", status_code=401)

        if int(user.permission_version) != int(delegation.permissions_epoch):
            delegation.status = "revoked"
            delegation.revoke_reason = "permission_changed"
            delegation.updated_at = now
            session.flush()
            raise APIError(
                ErrorCode.PERMISSIONS_CHANGED,
                "用户权限已变更，旧委托通行证已立即失效",
                status_code=404,
            )

        if raw_session_token:
            sess_row = session.get(UserSession, hash_session_token(raw_session_token))
            if sess_row is None or sess_row.revoked_at is not None or sess_row.expires_at <= now:
                delegation.status = "revoked"
                delegation.revoke_reason = "logout"
                delegation.updated_at = now
                session.flush()
                raise APIError(ErrorCode.SESSION_EXPIRED, "登录会话已注销或过期", status_code=401)

        if (
            principal.effective_user_id is not None
            and principal.effective_user_id != delegation.user_id
        ):
            delegation.status = "revoked"
            delegation.revoke_reason = "switch_account"
            delegation.updated_at = now
            session.flush()
            raise APIError(
                ErrorCode.DELEGATION_INVALID, "登录账号已切换，旧委托已作废", status_code=401
            )

        live_perms = permission_service.current_permissions(
            Principal(
                user_id=user.id,
                roles=frozenset(
                    session.scalars(select(UserRole.role).where(UserRole.user_id == user.id))
                ),
                session_id=delegation.session_id,
                actor_type=ActorType.AGENT,
                agent_id=principal.agent_id,
                on_behalf_of=user.id,
                delegation_id=str(delegation.id),
                run_id=delegation.run_id,
                is_subagent=principal.is_subagent,
                channel=principal.channel,
            )
        )
        delegated_scopes = frozenset(str(s) for s in delegation.scopes)
        effective_perms = live_perms & delegated_scopes if delegated_scopes else live_perms
        if (
            required_permission is not None
            and required_permission != "authenticated"
            and required_permission not in effective_perms
        ):
            raise APIError(ErrorCode.DELEGATION_SCOPE_EXCEEDED, "超出委托权限边界", status_code=404)

        delegation.last_seen_at = now
        session.flush()
        return GuardCheckResult(
            delegation_id=str(delegation.id),
            effective_permissions=effective_perms,
            max_autonomy=delegation.max_autonomy,
            ai_mode=ai_mode,
        )

    @staticmethod
    def narrow_subagent_principal(
        parent_principal: Principal,
        *,
        parent_permissions: frozenset[str],
        requested_scopes: Sequence[str],
        requested_autonomy: str,
        parent_max_autonomy: str,
        subagent_id: str,
        subagent_type: str,
    ) -> Principal:
        """子智能体只能做交集收窄，禁止扩权或请求父节点未持有的权限。"""
        if not is_allowed_subagent_type(subagent_type):
            raise APIError(
                ErrorCode.DELEGATION_SCOPE_EXCEEDED,
                f"禁止的子智能体类型: {subagent_type}",
                status_code=404,
            )
        if requested_autonomy not in AUTONOMY_ORDER or parent_max_autonomy not in AUTONOMY_ORDER:
            raise APIError(ErrorCode.VALIDATION_FAILED, "无效的自主等级", status_code=422)
        if AUTONOMY_ORDER[requested_autonomy] > AUTONOMY_ORDER[parent_max_autonomy]:
            raise APIError(
                ErrorCode.DELEGATION_SCOPE_EXCEEDED,
                "子智能体自主等级不得高于父委托上限",
                status_code=404,
            )
        req_set = frozenset(requested_scopes)
        if req_set and not req_set.issubset(parent_permissions):
            extra = sorted(req_set - parent_permissions)
            raise APIError(
                ErrorCode.DELEGATION_SCOPE_EXCEEDED,
                f"子智能体禁止申请超集权限: {', '.join(extra)}",
                status_code=404,
            )
        narrowed = parent_permissions & req_set if req_set else parent_permissions
        return Principal(
            user_id=parent_principal.user_id,
            roles=parent_principal.roles,
            session_id=parent_principal.session_id,
            actor_type=ActorType.AGENT,
            agent_id=subagent_id,
            on_behalf_of=parent_principal.effective_user_id,
            delegation_id=parent_principal.delegation_id,
            run_id=parent_principal.run_id,
            is_subagent=True,
            channel=parent_principal.channel,
            permissions=narrowed,
            represented_permissions=narrowed,
        )

    @staticmethod
    def agent_store_narrowing(session: Session, agent_id: str) -> frozenset[UUID] | None:
        """读取智能体额外店铺收窄集合；无行表示不额外收窄。"""
        rows = list(
            session.scalars(
                select(AgentStoreScope.store_id).where(AgentStoreScope.agent_id == agent_id)
            )
        )
        return frozenset(rows) if rows else None

    @staticmethod
    def agent_warehouse_narrowing(session: Session, agent_id: str) -> frozenset[UUID] | None:
        """读取智能体额外仓库收窄集合；无行表示不额外收窄。"""
        rows = list(
            session.scalars(
                select(AgentWarehouseScope.warehouse_id).where(
                    AgentWarehouseScope.agent_id == agent_id
                )
            )
        )
        return frozenset(rows) if rows else None


def serialize_tool_call_safe(raw: dict[str, Any]) -> dict[str, Any]:
    """裁剪工具入参/出参中潜在密钥字段，确保不落敏文。"""
    sanitized: dict[str, Any] = {}
    for k, v in raw.items():
        lowered = k.casefold()
        if "secret" in lowered or "apikey" in lowered or "api_key" in lowered or "token" in lowered:
            sanitized[k] = "***"
        else:
            sanitized[k] = v
    return sanitized


__all__ = [
    "ALLOWED_MCP_TRANSPORTS",
    "ALLOWED_SUBAGENT_TYPES",
    "AUTONOMY_ORDER",
    "BUILTIN_INPROCESS_TOOLS",
    "CrossErpGuardMiddleware",
    "DelegationManager",
    "GuardCheckResult",
    "ToolRegistryValidator",
    "get_ai_mode",
    "resolve_session_id_for_principal",
    "serialize_tool_call_safe",
    "set_ai_mode",
    "tokenize_identifier",
    "verify_initiator_match",
]
