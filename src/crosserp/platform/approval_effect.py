"""高风险审批通过后的可执行目标。批准时按发起人当前权限恢复动作。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import ActorType, Principal
from crosserp.platform.undo import UndoRestoreRegistry

EffectApply = Callable[[Session, Principal, PermissionService, dict[str, Any]], dict[str, Any]]
EffectVersion = Callable[[Session, str], int]


class EffectBinding:
    """一个高风险动作的生效函数和提交时绑定的版本读取。"""

    def __init__(self, apply: EffectApply, version_of: EffectVersion) -> None:
        self.apply = apply
        self.version_of = version_of


_BINDINGS: dict[str, EffectBinding] = {}
_UNDO_RESTORE: UndoRestoreRegistry | None = None


def register_effect(action: str, apply: EffectApply, version_of: EffectVersion) -> None:
    _BINDINGS[action] = EffectBinding(apply, version_of)


def bind_undo_restore(registry: UndoRestoreRegistry) -> None:
    """目录包登记撤销恢复表。平台不反向导入目录。"""
    global _UNDO_RESTORE
    _UNDO_RESTORE = registry


def has_effect(action: str) -> bool:
    return action in _BINDINGS


def lookup_binding(action: str) -> EffectBinding | None:
    if action not in _BINDINGS:
        return None
    return _BINDINGS[action]


def build_effect(
    *,
    action: str,
    entity: str,
    entity_id: str,
    permission: str,
    payload: Any,
    bound_version: int,
    risk_tier: str,
    principal: Principal,
    request_id: str | None,
) -> dict[str, Any]:
    """把批准后要恢复的动作写成审批单上的 effect。不补缺字段。"""
    return {
        "action": action,
        "entity": entity,
        "entityId": entity_id,
        "permission": permission,
        "payload": payload,
        "boundVersion": bound_version,
        "riskTier": risk_tier,
        "principal": {
            "userId": str(principal.user_id),
            "actorType": "agent" if principal.is_agent else "human",
            "agentId": principal.agent_id,
            "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
            "delegationId": principal.delegation_id,
            "runId": principal.run_id,
            "isSubagent": principal.is_subagent,
            "channel": principal.channel,
            "roles": sorted(principal.roles),
        },
        "requestId": request_id,
        "executed": False,
    }


def apply_approved(
    session: Session,
    approval: Any,
    permission_service: PermissionService,
    *,
    request_id: str | None,
) -> dict[str, Any]:
    """重复事件入口。已执行过的 effect 不再写业务。"""
    from crosserp.platform.factory import make_action_dispatcher

    if _UNDO_RESTORE is None:
        raise RuntimeError("撤销恢复注册表未绑定")
    dispatcher = make_action_dispatcher(session, permission_service, undo_restore=_UNDO_RESTORE)
    return dispatcher.complete_approval(approval, request_id=request_id)


def principal_from_effect(raw: dict[str, Any]) -> Principal:
    """只用提交时的身份恢复发起人，不带入审批人权限。"""  # noqa: RUF002
    on_behalf_of = raw["onBehalfOf"]
    return Principal(
        user_id=UUID(raw["userId"]),
        roles=frozenset(raw["roles"]),
        actor_type=ActorType.AGENT if raw["actorType"] == "agent" else ActorType.HUMAN,
        agent_id=raw["agentId"],
        on_behalf_of=None if on_behalf_of is None else UUID(on_behalf_of),
        delegation_id=raw["delegationId"],
        run_id=raw["runId"],
        is_subagent=raw["isSubagent"],
        channel=raw["channel"],
    )


__all__ = [
    "EffectBinding",
    "apply_approved",
    "bind_undo_restore",
    "build_effect",
    "has_effect",
    "lookup_binding",
    "principal_from_effect",
    "register_effect",
]
