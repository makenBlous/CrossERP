"""统一实体动作执行器：所有入口共用同一套检查和事务边界。"""

# 统一错误消息和审计说明沿用项目中文口径。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, TypedDict, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode
from crosserp.audit.diff import diff_json
from crosserp.db.dialects import lock_for_update
from crosserp.db.schema import ActionExecution, AgentUndo, Approval, EntityEvent, EntityVersion
from crosserp.iam.scope import AllStores, AllWarehouses
from crosserp.ontology.catalog import load_catalog
from crosserp.platform.approval import ApprovalGateway, ApprovalSubmission
from crosserp.platform.approval_effect import (
    build_effect,
    has_effect,
    lookup_binding,
    principal_from_effect,
)
from crosserp.platform.audit import AuditRecorder
from crosserp.platform.idempotency import execution_scope, find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.platform.undo import UndoRestoreRegistry

_CATALOG = load_catalog()


def _event_type(action: str) -> str:
    """事件名只来自实体目录 emits。查询动作不产生事件。"""
    action_def = _CATALOG.action_by_id.get(action)
    if action_def is None or not action_def.emits:
        raise APIError(ErrorCode.VALIDATION_FAILED, "实体目录未声明事件名")
    return action_def.emits[0]


def _has_store_dimension(entity: str) -> bool:
    entity_def = _CATALOG.entity_by_id.get(entity)
    if entity_def is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "该实体不支持撤销")
    return any(item.split(":", 1)[0].strip() == "storeId" for item in entity_def.properties)


_WAREHOUSE_DIMENSION_KEYS = (
    "warehouseId",
    "sourceWarehouseId",
    "destinationWarehouseId",
    "originWarehouseId",
)


def _warehouse_dimension_keys(entity: str) -> tuple[str, ...]:
    entity_def = _CATALOG.entity_by_id.get(entity)
    if entity_def is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "该实体不支持撤销")
    declared = {item.split(":", 1)[0].strip() for item in entity_def.properties}
    return tuple(key for key in _WAREHOUSE_DIMENSION_KEYS if key in declared)


class ActionAudit(TypedDict):
    """有实体 ID 的业务动作必须显式返回的审计契约。before 可以是 None。"""

    before: Any
    after: Any
    diff: Any


def action_audit(*, before: Any, after: Any) -> ActionAudit:
    """组装审计契约。不补缺键，before 的显式 None 表示新建没有前像。"""
    return {"before": before, "after": after, "diff": diff_json(before, after)}


def require_action_audit(result: dict[str, Any]) -> ActionAudit:
    """缺 before、after 或 diff 直接失败。显式 None 与缺键不是同一件事。"""
    missing = [name for name in ("before", "after", "diff") if name not in result]
    if missing:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "业务动作缺少审计字段",
            details={"missing": missing},
        )
    return {"before": result["before"], "after": result["after"], "diff": result["diff"]}


class UndoPayload(BaseModel):
    """撤销登记的非空 JSON 对象。"""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    entity: str
    entity_id: str = Field(alias="entityId")
    action: str
    permission: str
    before: dict[str, Any]
    actor_id: str | None = Field(alias="actorId")
    on_behalf_of: str | None = Field(alias="onBehalfOf")
    actor_type: str = Field(alias="actorType")
    reverse_action: str | None = Field(alias="reverseAction")
    reverse_payload: dict[str, Any] | None = Field(alias="reversePayload")
    reverse_permission: str | None = Field(alias="reversePermission")


class RiskTier(StrEnum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class AutonomyDecision(StrEnum):
    EXECUTE = "execute"
    DRAFT_OR_APPROVAL = "draft_or_approval"
    REJECT = "reject"


def can_ai_execute(risk_tier: RiskTier | str) -> AutonomyDecision:
    tier = RiskTier(risk_tier)
    if tier in {RiskTier.NONE, RiskTier.LOW, RiskTier.MEDIUM}:
        return AutonomyDecision.EXECUTE
    if tier is RiskTier.HIGH:
        return AutonomyDecision.DRAFT_OR_APPROVAL
    return AutonomyDecision.REJECT


class ActionDispatcher:
    """按固定顺序执行动作，并将版本、审计和事件写进同一事务。"""

    STAGES = (
        "identity_and_scope",
        "permission",
        "risk_and_ai_cap",
        "separation_of_duties",
        "idempotency_and_version",
        "business_action",
        "entity_version_and_audit",
    )

    def __init__(
        self,
        hooks: dict[str, Callable[..., Any]] | None = None,
        *,
        session: Session,
        permission_service: PermissionService,
        audit_recorder: AuditRecorder,
        approval_gateway: ApprovalGateway,
        undo_restore: UndoRestoreRegistry,
        ai_enabled: bool = True,
        ai_mode: str = "normal",
    ) -> None:
        self.hooks = {} if hooks is None else hooks
        self.session = session
        self.permission_service = permission_service
        self.audit_recorder = audit_recorder
        self.approval_gateway = approval_gateway
        self.undo_restore = undo_restore
        if ai_mode not in {"normal", "degraded", "off"}:
            raise ValueError("ai_mode 必须是 normal、degraded 或 off")
        self.ai_enabled = ai_enabled and ai_mode == "normal"
        self.ai_mode = ai_mode

    def dispatch(
        self,
        *,
        principal: Principal,
        permission: str,
        risk_tier: RiskTier | str,
        action: str,
        business_action: Callable[[], Any],
        hooks: dict[str, Callable[..., Any]] | None = None,
        entity: str | None = None,
        entity_id: UUID | str | None = None,
        payload: Any = None,
        expected_version: int | None = None,
        idempotency_key: str | None = None,
        source_batch_id: UUID | None = None,
        source_raw_row_id: int | None = None,
        source_file: str | None = None,
        source_rule_version: str | None = None,
        request_id: str | None = None,
        tool_call_id: str | None = None,
        parent_permissions: frozenset[str] | None = None,
        represented_permissions: frozenset[str] | None = None,
    ) -> Any:
        all_hooks = dict(self.hooks)
        if hooks is not None:
            all_hooks.update(hooks)
        context: dict[str, Any] = {
            "principal": principal,
            "permission": permission,
            "action": action,
            "entity": action.split(".", 1)[0] if entity is None else entity,
            "entity_id": str(entity_id) if entity_id is not None else None,
            "payload": payload,
            "expected_version": expected_version,
        }
        with self._transaction():
            self._hook(all_hooks, "identity_and_scope", context)
            self._identity_and_scope(
                principal, permission, parent_permissions, represented_permissions
            )
            context["data_scope"] = self.permission_service.data_scope_filter(
                principal, context["entity"]
            )
            self._hook(all_hooks, "permission", context)
            self.permission_service.require(principal, permission, entity_id)

            decision = can_ai_execute(risk_tier)
            context["autonomy_decision"] = decision
            self._hook(all_hooks, "risk_and_ai_cap", context)
            if (
                principal.is_agent
                and not self.ai_enabled
                and RiskTier(risk_tier) is not RiskTier.NONE
            ):
                raise APIError(ErrorCode.AI_MODE_OFF, "AI 已关闭，动作只能按只读路径执行")
            if principal.is_agent and decision is AutonomyDecision.REJECT:
                raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行高危动作")

            self._hook(all_hooks, "separation_of_duties", context)
            self._hook(all_hooks, "idempotency_and_version", context)
            replay = find_action_replay(
                self.session,
                principal,
                key=idempotency_key,
                payload=payload,
                action=action,
            )
            if replay is not None:
                return replay
            current_version = self._current_version(context["entity"], context["entity_id"])
            if expected_version is not None and expected_version != current_version:
                raise APIError(
                    ErrorCode.CONFLICT_VERSION,
                    "实体版本已变化",
                    details={"expectedVersion": expected_version, "actualVersion": current_version},
                )

            if has_effect(action) and RiskTier(risk_tier) is RiskTier.HIGH:
                deferred = self._defer_high_risk(
                    principal=principal,
                    action=action,
                    permission=permission,
                    risk_tier=RiskTier(risk_tier).value,
                    context=context,
                    payload=payload,
                    request_id=request_id,
                    tool_call_id=tool_call_id,
                    idempotency_key=idempotency_key,
                )
                if deferred is not None:
                    return deferred

            if principal.is_agent and decision is AutonomyDecision.DRAFT_OR_APPROVAL:
                # 未绑定生效目标时缺实体 ID 仍只提交审批, 不执行业务.
                bound_entity_id = context["entity_id"]
                if bound_entity_id is None:
                    target_id = action
                    effect: dict[str, Any] = {"action": action, "executed": False}
                else:
                    target_id = str(bound_entity_id)
                    effect = build_effect(
                        action=action,
                        entity=context["entity"],
                        entity_id=target_id,
                        permission=permission,
                        payload=payload,
                        bound_version=current_version,
                        risk_tier=RiskTier(risk_tier).value,
                        principal=principal,
                        request_id=request_id,
                    )
                approval = self.approval_gateway.submit(
                    principal=principal,
                    entity=context["entity"],
                    action=action,
                    payload=payload,
                    risk_tier=RiskTier(risk_tier).value,
                    approval_type=context["entity"].lower(),
                    request_id=request_id,
                    target_id=target_id,
                    effect=effect,
                )
                result = {**approval.to_payload(), "applied": False}
                approval_id = approval.approval_id
                self.audit_recorder.record(
                    principal=principal,
                    entity=context["entity"],
                    action=action,
                    diff={"before": None, "after": _jsonable(result)},
                    approval_id=approval_id,
                    request_id=request_id,
                    tool_call_id=tool_call_id,
                )
                self._save_execution(
                    principal=principal,
                    action=action,
                    entity=context["entity"],
                    entity_id=context["entity_id"],
                    status="awaiting_approval",
                    result=result,
                    idempotency_key=idempotency_key,
                    request_payload=payload,
                    approval_id=approval_id,
                )
                return result

            result = _call_business_action(business_action)
            if "granted_approval" in context:
                result = _attach_granted(result, context["granted_approval"])
            context["result"] = result
            context["version"] = self._write_version_and_audit(
                principal=principal,
                action=action,
                entity=context["entity"],
                entity_id=context["entity_id"],
                result=result,
                expected_version=expected_version,
                source_batch_id=source_batch_id,
                source_raw_row_id=source_raw_row_id,
                source_file=source_file,
                source_rule_version=source_rule_version,
                request_id=request_id,
                tool_call_id=tool_call_id,
                payload=payload,
            )
            undo = self._create_undo(
                principal=principal,
                action=action,
                permission=permission,
                entity=context["entity"],
                entity_id=context["entity_id"],
                result=result,
                version=context.get("version"),
                risk_tier=risk_tier,
            )
            self._emit_events(context, action, result, risk_tier, undo)
            returned = _with_undo(
                result
                if context.get("version") is None
                else _with_version(result, context["version"]),
                undo,
            )
            self._save_execution(
                principal=principal,
                action=action,
                entity=context["entity"],
                entity_id=context["entity_id"],
                status="succeeded",
                result=returned,
                idempotency_key=idempotency_key,
                request_payload=payload,
                approval_id=None,
            )
            self._hook(all_hooks, "entity_version_and_audit", context)
            return returned

    def complete_approval(self, approval: Approval, *, request_id: str | None) -> dict[str, Any]:
        """审批终态后执行已绑定的业务动作。失败必须和审批状态同一事务回滚。"""
        resolution = approval.resolution
        assert resolution is not None
        decision = _approval_decision(approval.state)
        if "effect" not in resolution or approval.state == "rejected":
            self._emit_decided(approval, decision=decision, applied=False)
            return {"applied": False}
        effect = resolution["effect"]
        binding = lookup_binding(effect["action"])
        if binding is None:
            self._emit_decided(approval, decision=decision, applied=False)
            return {"applied": False}
        if effect["executed"] is True:
            return {"applied": False, "reason": "already_executed"}
        initiator = principal_from_effect(effect["principal"])
        self.permission_service.require(initiator, effect["permission"], effect["entityId"])
        actual = binding.version_of(self.session, effect["entityId"])
        if actual != effect["boundVersion"]:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={"expectedVersion": effect["boundVersion"], "actualVersion": actual},
            )
        result = binding.apply(self.session, initiator, self.permission_service, effect)
        audited = require_action_audit(result)
        audit = self.audit_recorder.record(
            principal=initiator,
            entity=effect["entity"],
            action=effect["action"],
            diff=audited["diff"],
            approval_id=approval.id,
            request_id=request_id,
        )
        current_version = self._locked_current_version(effect["entity"], effect["entityId"])
        if current_version != effect["boundVersion"]:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": effect["boundVersion"],
                    "actualVersion": current_version,
                },
            )
        row = EntityVersion(
            id=uuid4(),
            entity_type=effect["entity"],
            entity_id=effect["entityId"],
            version=current_version + 1,
            changed_at=datetime.now(UTC),
            actor_type="agent" if initiator.is_agent else "human",
            actor_id=initiator.user_id,
            on_behalf_of=initiator.on_behalf_of,
            delegation_id=initiator.delegation_id,
            run_id=initiator.run_id,
            is_subagent=initiator.is_subagent,
            channel=initiator.channel,
            action_id=effect["action"],
            before_json=audited["before"],
            after_json=audited["after"],
            diff_json=audited["diff"],
            audit_log_id=audit.id,
        )
        self.session.add(row)
        self._emit_events(
            {
                "entity": effect["entity"],
                "entity_id": effect["entityId"],
                "principal": initiator,
            },
            effect["action"],
            result,
            effect["riskTier"],
        )
        updated = dict(resolution)
        updated_effect = dict(effect)
        updated_effect["executed"] = True
        updated["effect"] = updated_effect
        approval.resolution = updated
        flag_modified(approval, "resolution")
        self.session.flush()
        self._emit_decided(approval, decision=decision, applied=True)
        return {"applied": True, "version": row.version}

    def _defer_high_risk(
        self,
        *,
        principal: Principal,
        action: str,
        permission: str,
        risk_tier: str,
        context: dict[str, Any],
        payload: Any,
        request_id: str | None,
        tool_call_id: str | None,
        idempotency_key: str | None,
    ) -> dict[str, Any] | None:
        if context["entity_id"] is None:
            raise APIError(ErrorCode.VALIDATION_FAILED, "高风险动作缺少实体 ID")
        binding = lookup_binding(action)
        assert binding is not None
        bound_version = binding.version_of(self.session, context["entity_id"])
        if (
            "expectedVersion" in payload
            and payload["expectedVersion"] is not None
            and payload["expectedVersion"] != bound_version
        ):
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": payload["expectedVersion"],
                    "actualVersion": bound_version,
                },
            )
        effect = build_effect(
            action=action,
            entity=context["entity"],
            entity_id=context["entity_id"],
            permission=permission,
            payload=payload,
            bound_version=bound_version,
            risk_tier=risk_tier,
            principal=principal,
            request_id=request_id,
        )
        approval = self.approval_gateway.submit(
            principal=principal,
            entity=context["entity"],
            action=action,
            payload=payload,
            risk_tier=risk_tier,
            approval_type=context["entity"].lower(),
            request_id=request_id,
            target_id=context["entity_id"],
            effect=effect,
        )
        if approval.state == "auto_effective":
            context["granted_approval"] = approval
            return None
        result = {**approval.to_payload(), "applied": False}
        self.audit_recorder.record(
            principal=principal,
            entity=context["entity"],
            action=action,
            diff={"before": None, "after": _jsonable(result)},
            approval_id=approval.approval_id,
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        self._save_execution(
            principal=principal,
            action=action,
            entity=context["entity"],
            entity_id=context["entity_id"],
            status="awaiting_approval",
            result=result,
            idempotency_key=idempotency_key,
            request_payload=payload,
            approval_id=approval.approval_id,
        )
        return result

    def _emit_decided(self, approval: Approval, *, decision: str, applied: bool) -> None:
        self.session.add(
            EntityEvent(
                id=uuid4(),
                event_type="approval.decided",
                entity_type=approval.target_type,
                entity_id=approval.target_id,
                action_id="Approval.decide",
                payload_json={
                    "approvalId": str(approval.id),
                    "decision": decision,
                    "applied": applied,
                    "state": approval.state,
                },
                created_at=datetime.now(UTC),
            )
        )
        self.session.flush()

    def undo(
        self,
        undo_id: UUID | str,
        *,
        principal: Principal,
        idempotency_key: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """以同一执行器撤销中风险动作，并重新校验写权限和店铺范围。"""
        if principal.user_id is None:
            raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
        try:
            key = UUID(str(undo_id))
        except ValueError as exc:
            raise APIError(ErrorCode.NOT_FOUND, "撤销记录不存在") from exc
        row = self.session.get(AgentUndo, key)
        if row is None or not self._can_undo(row, principal):
            raise APIError(ErrorCode.NOT_FOUND, "撤销记录不存在")
        payload = UndoPayload.model_validate(row.undo_payload_json)
        if not self.undo_restore.supports(payload.entity):
            raise APIError(ErrorCode.VALIDATION_FAILED, "该实体不支持撤销")
        self._require_undo_target_access(row, principal, payload)
        request_payload = {"undoId": str(row.id)}
        replay = find_action_replay(
            self.session,
            principal,
            key=idempotency_key,
            payload=request_payload,
            action="AgentSuggestion.undo",
        )
        if replay is not None:
            return _as_mapping(replay)
        if row.undone_at is not None:
            raise APIError(ErrorCode.UNDO_ALREADY_APPLIED, "动作已经撤销")
        if datetime.now(UTC) > row.deadline_at:
            raise APIError(ErrorCode.UNDO_EXPIRED, "撤销期限已过")
        current_version = self._current_version(row.entity_type, row.entity_id)
        if current_version != row.action_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体已被后续动作修改，无法撤销",
                details={"expectedVersion": row.action_version, "actualVersion": current_version},
            )
        version_row = self.session.scalar(
            select(EntityVersion).where(
                EntityVersion.entity_type == row.entity_type,
                EntityVersion.entity_id == row.entity_id,
                EntityVersion.version == row.action_version,
            )
        )
        if version_row is None:
            raise APIError(ErrorCode.CONFLICT_VERSION, "撤销版本不存在")

        fields = self.undo_restore.restorable_fields(payload.entity)
        has_restorable = any(name in payload.before for name in fields)
        use_reverse = payload.reverse_action is not None and not has_restorable
        if use_reverse:
            if (
                payload.reverse_action is None
                or payload.reverse_payload is None
                or payload.reverse_permission is None
            ):
                raise APIError(ErrorCode.VALIDATION_FAILED, "撤销反向动作未声明权限")
            self.permission_service.require(principal, payload.reverse_permission, row.entity_id)
            reverse_action = payload.reverse_action
            reverse_payload = payload.reverse_payload

            def restore() -> dict[str, Any]:
                return self.undo_restore.apply_reverse(
                    self.session,
                    action=reverse_action,
                    entity_id=row.entity_id,
                    payload=reverse_payload,
                    principal=principal,
                    permission_service=self.permission_service,
                )
        else:
            if not has_restorable:
                raise APIError(ErrorCode.VALIDATION_FAILED, "撤销前快照没有可回退字段")

            def restore() -> dict[str, Any]:
                self.undo_restore.restore(
                    self.session, row.entity_type, row.entity_id, payload.before
                )
                return dict(action_audit(before=version_row.after_json, after=payload.before))

        result = self.dispatch(
            principal=principal,
            permission=payload.permission,
            risk_tier=RiskTier.CRITICAL,
            action="AgentSuggestion.undo",
            entity=row.entity_type,
            entity_id=row.entity_id,
            payload=request_payload,
            expected_version=row.action_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            business_action=restore,
        )
        row.undone_by = principal.effective_user_id or principal.user_id
        row.undone_at = datetime.now(UTC)
        self.session.flush()
        return {**_as_mapping(result), "undone": True, "undoId": str(row.id)}

    def _transaction(self) -> AbstractContextManager[Any]:
        if self.session.in_transaction():
            return nullcontext()
        return self.session.begin()

    def _identity_and_scope(
        self,
        principal: Principal,
        permission: str,
        parent_permissions: frozenset[str] | None,
        represented_permissions: frozenset[str] | None,
    ) -> None:
        if principal.user_id is None and permission not in {"public", "authenticated"}:
            raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
        current_permissions = self.permission_service.current_permissions(principal)
        effective = principal.represented_permissions
        if effective is None and principal.is_agent and principal.on_behalf_of is not None:
            effective = current_permissions
        represented = effective if represented_permissions is None else represented_permissions
        if represented is not None and not current_permissions.issubset(represented):
            raise APIError(ErrorCode.DELEGATION_SCOPE_EXCEEDED, "智能体不能扩展被代表人权限")
        if (
            parent_permissions is not None
            and represented is not None
            and not parent_permissions.issubset(represented)
        ):
            raise APIError(ErrorCode.DELEGATION_SCOPE_EXCEEDED, "主智能体不能扩展被代表人权限")
        if (
            principal.is_subagent
            and parent_permissions is not None
            and not current_permissions.issubset(parent_permissions)
        ):
            raise APIError(ErrorCode.DELEGATION_SCOPE_EXCEEDED, "子智能体不能扩展主智能体权限")
        if (
            represented is not None
            and principal.is_agent
            and principal.on_behalf_of is not None
            and permission not in {"public", "authenticated"}
            and permission not in represented
        ):
            raise APIError(ErrorCode.PERMISSIONS_CHANGED, "被代表人的权限已变化")

    def _hook(
        self, hooks: dict[str, Callable[..., Any]], name: str, context: dict[str, Any]
    ) -> None:
        hook = hooks.get(name)
        if hook is not None:
            hook(**context)

    def _current_version(self, entity: str, entity_id: str | None) -> int:
        if entity_id is None:
            return 0
        value = self.session.scalar(
            select(func.max(EntityVersion.version)).where(
                EntityVersion.entity_type == entity, EntityVersion.entity_id == entity_id
            )
        )
        if value is not None:
            return int(value)
        return 0

    def _locked_current_version(self, entity: str, entity_id: str | None) -> int:
        """在写锁保护下按降序取最新版本号，绕过 MVCC 快照避免并发写版本撞车。"""
        if entity_id is None:
            return 0
        statement = lock_for_update(
            self.session,
            select(EntityVersion.version)
            .where(EntityVersion.entity_type == entity, EntityVersion.entity_id == entity_id)
            .order_by(EntityVersion.version.desc())
            .limit(1),
        )
        value = self.session.scalar(statement)
        if value is not None:
            return int(value)
        return 0

    def _write_version_and_audit(
        self,
        *,
        principal: Principal,
        action: str,
        entity: str,
        entity_id: str | None,
        result: Any,
        expected_version: int | None,
        source_batch_id: UUID | None,
        source_raw_row_id: int | None,
        source_file: str | None,
        source_rule_version: str | None,
        request_id: str | None,
        tool_call_id: str | None,
        payload: Any,
    ) -> int | None:
        if entity_id is None:
            return None
        audited = require_action_audit(result)
        before = audited["before"]
        after = audited["after"]
        diff = audited["diff"]
        audit = self.audit_recorder.record(
            principal=principal,
            entity=entity,
            action=action,
            diff=diff,
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        latest_version = self._locked_current_version(entity, entity_id)
        if expected_version is not None and expected_version != latest_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={"expectedVersion": expected_version, "actualVersion": latest_version},
            )
        row = EntityVersion(
            id=uuid4(),
            entity_type=entity,
            entity_id=entity_id,
            version=latest_version + 1,
            changed_at=datetime.now(UTC),
            actor_type="agent" if principal.is_agent else "human",
            actor_id=principal.user_id,
            on_behalf_of=principal.on_behalf_of,
            delegation_id=principal.delegation_id,
            run_id=principal.run_id,
            is_subagent=principal.is_subagent,
            channel=principal.channel,
            action_id=action,
            source_batch_id=source_batch_id,
            source_raw_row_id=source_raw_row_id,
            source_file=source_file,
            source_rule_version=source_rule_version,
            before_json=before,
            after_json=after,
            diff_json=diff,
            audit_log_id=audit.id,
        )
        self.session.add(row)
        self.session.flush()
        return row.version

    def _create_undo(
        self,
        *,
        principal: Principal,
        action: str,
        permission: str,
        entity: str,
        entity_id: str | None,
        result: Any,
        version: int | None,
        risk_tier: RiskTier | str,
    ) -> AgentUndo | None:
        tier = RiskTier(risk_tier)
        if tier not in {RiskTier.LOW, RiskTier.MEDIUM}:
            return None
        if tier is RiskTier.MEDIUM and (entity_id is None or version is None):
            raise APIError(ErrorCode.VALIDATION_FAILED, "中风险动作必须提供实体 ID 和版本")
        if entity_id is None or version is None:
            return None
        if not self.undo_restore.supports(entity):
            raise APIError(ErrorCode.VALIDATION_FAILED, "该实体不支持撤销")
        if (
            not isinstance(result, dict)
            or "before" not in result
            or not isinstance(result["before"], dict)
        ):
            raise APIError(ErrorCode.VALIDATION_FAILED, "可撤销动作必须返回 before 对象")
        before = result["before"]
        reverse_action, reverse_payload, reverse_permission = _reverse_declaration(result)
        # 目录外动作仍由事件名校验失败. 权限解析不能改写这条文案, 也不能静默放行.
        if _CATALOG.action_by_id.get(action) is None:
            _event_type(action)
        payload = UndoPayload(
            entity=entity,
            entityId=entity_id,
            action=action,
            permission=_catalog_permission(action, permission),
            before=before,
            actorId=str(principal.user_id) if principal.user_id else None,
            onBehalfOf=str(principal.on_behalf_of) if principal.on_behalf_of else None,
            actorType="agent" if principal.is_agent else "human",
            reverseAction=reverse_action,
            reversePayload=reverse_payload,
            reversePermission=reverse_permission,
        )
        row = AgentUndo(
            id=uuid4(),
            entity_type=entity,
            entity_id=entity_id,
            action_version=version,
            undo_payload_json=payload.model_dump(by_alias=True),
            deadline_at=datetime.now(UTC) + timedelta(hours=24),
        )
        self.session.add(row)
        self.session.flush()
        return row

    def _can_undo(self, row: AgentUndo, principal: Principal) -> bool:
        UndoPayload.model_validate(row.undo_payload_json)
        return "agent_suggestion:create" in self.permission_service.current_permissions(principal)

    def _require_undo_target_access(
        self, row: AgentUndo, principal: Principal, payload: UndoPayload
    ) -> None:
        self.permission_service.require(principal, payload.permission, row.entity_id)
        if _has_store_dimension(payload.entity):
            if "storeId" not in payload.before:
                raise APIError(ErrorCode.VALIDATION_FAILED, "店铺维度实体撤销缺少 storeId")
            scope = self.permission_service.store_scope(principal, row.entity_type)
            if isinstance(scope, AllStores):
                pass
            elif UUID(str(payload.before["storeId"])) not in scope:
                raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围")
        warehouse_keys = _warehouse_dimension_keys(payload.entity)
        if payload.entity == "Warehouse" or warehouse_keys:
            wh_scope = self.permission_service.warehouse_scope(principal, row.entity_type)
            if isinstance(wh_scope, AllWarehouses):
                return
            if payload.entity == "Warehouse":
                if UUID(row.entity_id) not in wh_scope:
                    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")
                return
            for key in warehouse_keys:
                if (
                    key in payload.before
                    and payload.before[key] is not None
                    and UUID(str(payload.before[key])) not in wh_scope
                ):
                    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")

    def _emit_events(
        self,
        context: dict[str, Any],
        action: str,
        result: Any,
        risk_tier: RiskTier | str,
        undo: AgentUndo | None = None,
    ) -> None:
        if context.get("entity_id") is None:
            return
        action_def = _CATALOG.action_by_id.get(action)
        if action_def is not None and action_def.kind == "查询":
            return
        event_type = _event_type(action)
        self.session.add(
            EntityEvent(
                id=uuid4(),
                event_type=event_type,
                entity_type=context["entity"],
                entity_id=context["entity_id"],
                action_id=action,
                payload_json={"result": _jsonable(result), "riskTier": RiskTier(risk_tier).value},
                created_at=datetime.now(UTC),
            )
        )
        if RiskTier(risk_tier) is RiskTier.MEDIUM:
            principal = context["principal"]
            reversible_until = datetime.now(UTC) + timedelta(hours=24)
            self.session.add(
                EntityEvent(
                    id=uuid4(),
                    event_type="notification.daily_summary",
                    entity_type=context["entity"],
                    entity_id=context["entity_id"],
                    action_id=action,
                    payload_json={
                        "action": action,
                        "notificationKind": "daily_summary",
                        "riskTier": RiskTier(risk_tier).value,
                        "onBehalfOf": None
                        if principal.on_behalf_of is None
                        else str(principal.on_behalf_of),
                        "actorUserId": None
                        if principal.user_id is None
                        else str(principal.user_id),
                        "reversibleUntil": reversible_until.isoformat(),
                        "undoId": None if undo is None else str(undo.id),
                    },
                    created_at=datetime.now(UTC),
                )
            )

    def _save_execution(
        self,
        *,
        principal: Principal,
        action: str,
        entity: str,
        entity_id: str | None,
        status: str,
        result: Any,
        idempotency_key: str | None,
        request_payload: Any,
        approval_id: UUID | None,
    ) -> None:
        identity, http, digest = execution_scope(principal, key=idempotency_key, action=action)
        self.session.add(
            ActionExecution(
                id=uuid4(),
                idempotency_key=idempotency_key,
                caller_identity=None if identity is None else identity.caller_identity,
                represented_user_id=None if identity is None else identity.represented_user_id,
                actor_key=None if identity is None else identity.actor_key,
                http_method=http.method,
                route_template=http.route_template,
                idempotency_scope_hash=digest,
                request_hash=_request_hash(request_payload),
                entity_type=entity,
                entity_id=entity_id,
                action_id=action,
                actor_type="agent" if principal.is_agent else "human",
                status=status,
                result_json=_jsonable(result),
                approval_id=approval_id,
                version=result.get("version") if isinstance(result, dict) else None,
                created_at=datetime.now(UTC),
            )
        )


def _call_business_action(action: Callable[[], Any]) -> Any:
    try:
        return action()
    except TypeError as exc:
        raise APIError(ErrorCode.INTERNAL_ERROR, "业务动作必须是无参可调用对象") from exc


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {"value": value}


def _approval_decision(state: str) -> str:
    if state == "rejected":
        return "reject"
    if state == "initiator_confirmed":
        return "initiator_confirm"
    return "approve"


def _attach_granted(result: Any, approval: ApprovalSubmission) -> dict[str, Any]:
    """把已生效的审批字段并进业务结果，不覆盖业务自己的 state/status。"""
    body = _as_mapping(result)
    payload = approval.to_payload()
    body["approvalId"] = payload["approvalId"]
    body["resolution"] = payload["resolution"]
    body["applied"] = True
    if "state" not in body:
        body["state"] = payload["state"]
    if "status" not in body:
        body["status"] = payload["status"]
    return body


def _reverse_declaration(
    result: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None, str | None]:
    if "undo" in result:
        spec = result["undo"]
    elif "undoPayload" in result:
        spec = result["undoPayload"]
    else:
        return None, None, None
    if "action" not in spec:
        raise APIError(ErrorCode.VALIDATION_FAILED, "撤销声明缺少动作")
    action = spec["action"]
    if "payload" in spec:
        payload = spec["payload"]
    else:
        payload = {key: value for key, value in spec.items() if key != "action"}
    if action in _CATALOG.action_by_id:
        declared = _CATALOG.action_by_id[action].permission
        if type(declared) is tuple:
            if "permission" not in payload:
                raise APIError(ErrorCode.VALIDATION_FAILED, "撤销反向动作未声明目录权限")
            chosen = payload["permission"]
            if type(chosen) is not str or chosen not in declared:
                raise APIError(ErrorCode.VALIDATION_FAILED, "撤销反向动作未声明目录权限")
            return action, payload, chosen
        return action, payload, cast(str, declared)
    if "permission" not in payload:
        raise APIError(ErrorCode.VALIDATION_FAILED, "撤销反向动作未声明权限")
    return action, payload, payload["permission"]


def _catalog_permission(action: str, endpoint_permission: str) -> str:
    action_def = _CATALOG.action_by_id.get(action)
    if action_def is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "动作不在实体目录",
            details={"action": action, "permission": endpoint_permission},
        )
    declared = action_def.permission
    if type(declared) is tuple:
        if endpoint_permission not in declared:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "接口权限不是目录集合成员",
                details={"action": action, "permission": endpoint_permission},
            )
        return endpoint_permission
    return cast(str, declared)


def _with_undo(value: Any, undo: AgentUndo | None) -> Any:
    if undo is None:
        return value
    if isinstance(value, dict):
        return {**value, "undoId": str(undo.id)}
    return {"result": value, "undoId": str(undo.id)}


def _with_version(value: Any, version: int) -> Any:
    return (
        {**value, "version": version}
        if isinstance(value, dict)
        else {"result": value, "version": version}
    )


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return str(value)


def _request_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


__all__ = [
    "ActionAudit",
    "ActionDispatcher",
    "AutonomyDecision",
    "RiskTier",
    "action_audit",
    "can_ai_execute",
    "require_action_audit",
]
