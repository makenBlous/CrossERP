"""Stage 8A 智能体后台任务、提示词、评测、用量预算、票据收件箱、提醒与可信度服务."""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.agent.guard import ToolRegistryValidator, get_ai_mode, serialize_tool_call_safe
from crosserp.agent.redact import redact
from crosserp.agent.verify import verify_numbers
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.errors import AmountParseError
from crosserp.core.money import locale_for, parse_amount, to_amount_minor
from crosserp.db.dialects import uuid_text_match
from crosserp.db.schema import (
    AgentInboxItem,
    AgentSuggestion,
    AgentTaskRecord,
    EvalRun,
    FileObject,
    LlmAlert,
    LlmBudget,
    LlmCall,
    LlmToolCall,
    PromptVersion,
)
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_MINOR_QUANTUM = Decimal("0.0001")
_PERCENT_QUANTUM = Decimal("0.01")
_BPS_SCALE = Decimal(10000)
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_INVOICE_NO_RE = re.compile(r"\b(?:INV|REC|BILL|DOC)[-:]?[A-Z0-9]{3,24}\b", re.IGNORECASE)
_CURRENCY_AMOUNT_RE = re.compile(r"(?:CNY|USD|EUR|GBP|JPY|RMB|[$€¥])\s*(\d[\d,]*(?:\.\d{1,4})?)")
_LABELED_AMOUNT_RE = re.compile(
    r"(?:金额|总计|合计|amount|total)\s*[:：]?\s*"
    r"(?:CNY|USD|EUR|GBP|JPY|RMB|[$€¥])?\s*(\d[\d,]*(?:\.\d{1,4})?)",
    re.IGNORECASE,
)
_DECIMAL_AMOUNT_RE = re.compile(r"\b(\d[\d,]*\.\d{1,4})\b")

_ALLOWED_TASK_STATUSES = frozenset({"active", "paused", "idle"})
_ALLOWED_BUDGET_SCOPES = frozenset({"global", "user"})
_ALLOWED_DOC_KINDS = frozenset({"invoice", "receipt", "customs", "freight_bill", "other"})
_ADOPTED_SUGGESTION_STATUSES = frozenset({"submitted", "approved", "executed", "undone"})
_EXECUTED_OR_UNDONE_STATUSES = frozenset({"executed", "undone"})

MAX_INBOX_FILE_SIZE_BYTES = 10 * 1024 * 1024


class AgentTaskCreateInput(CamelModel):
    """新建定时/后台任务入参."""

    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        extra="allow",
    )

    name: StrictStr = Field(min_length=1, max_length=128)
    task_kind: StrictStr = Field(default="scheduled", alias="taskKind", min_length=1, max_length=32)
    schedule_cron: StrictStr | None = Field(default=None, alias="scheduleCron", max_length=64)
    schedule: StrictStr | None = Field(default=None, max_length=64)
    agent_definition_id: StrictStr | None = Field(
        default=None, alias="agentDefinitionId", max_length=64
    )
    delegator_user_id: StrictStr | None = Field(
        default=None, alias="delegatorUserId", max_length=64
    )
    delegation_scope: list[StrictStr] | None = Field(default=None, alias="delegationScope")
    enabled: StrictBool = Field(default=True)
    status: Literal["active", "paused", "idle"] | None = Field(default=None)
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name", "task_kind")
    @classmethod
    def _validate_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("字段不能为空白")
        return cleaned


class AgentTaskUpdateInput(CamelModel):
    """修改/启停后台任务入参."""

    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        extra="allow",
    )

    name: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    task_kind: StrictStr | None = Field(default=None, alias="taskKind", min_length=1, max_length=32)
    schedule_cron: StrictStr | None = Field(default=None, alias="scheduleCron", max_length=64)
    schedule: StrictStr | None = Field(default=None, max_length=64)
    agent_definition_id: StrictStr | None = Field(
        default=None, alias="agentDefinitionId", max_length=64
    )
    delegator_user_id: StrictStr | None = Field(
        default=None, alias="delegatorUserId", max_length=64
    )
    delegation_scope: list[StrictStr] | None = Field(default=None, alias="delegationScope")
    enabled: StrictBool | None = Field(default=None)
    status: Literal["active", "paused", "idle"] | None = Field(default=None)
    config: dict[str, Any] | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class PromptVersionCreateInput(CamelModel):
    """新建提示词版本入参."""

    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        extra="allow",
    )

    name: StrictStr = Field(min_length=1, max_length=64)
    version: StrictStr | StrictInt | None = Field(default=None)
    content: StrictStr | None = Field(default=None)
    body: StrictStr | None = Field(default=None)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("提示词名称不能为空")
        return cleaned


class EvalCaseInput(CamelModel):
    """自定义离线评测用例入参."""

    case_id: StrictStr = Field(alias="caseId", min_length=1, max_length=64)
    name: StrictStr = Field(min_length=1, max_length=128)
    category: StrictStr = Field(default="custom", min_length=1, max_length=32)
    kind: Literal["verify_numbers", "tool_guard", "parse_amount", "redact"] = Field(
        default="verify_numbers"
    )
    input_data: dict[str, Any] = Field(default_factory=dict, alias="input")
    expected_ok: StrictBool = Field(default=True, alias="expectedOk")


class EvalRunCreateInput(CamelModel):
    """发起离线评测入参."""

    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        extra="allow",
    )

    model: StrictStr = Field(default="deterministic-offline-eval", min_length=1, max_length=128)
    prompt_version_id: StrictStr | None = Field(
        default=None, alias="promptVersionId", max_length=64
    )
    git_sha: StrictStr = Field(default="0000000", alias="gitSha", min_length=1, max_length=40)
    cases: list[EvalCaseInput] | None = Field(default=None)


class AgentBudgetUpdateInput(CamelModel):
    """设置 LLM 预算与告警阈值入参."""

    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        extra="allow",
    )

    scope: Literal["global", "user"] = Field(default="global")
    user_id: StrictStr | None = Field(default=None, alias="userId", max_length=64)
    period: StrictStr | None = Field(default=None, max_length=7)
    limit_amount: Any = Field(default=None, alias="limitAmount")
    monthly: Any = Field(default=None)
    limit_tokens: StrictInt | None = Field(default=None, alias="limitTokens", ge=0)
    currency: StrictStr = Field(default="CNY", min_length=3, max_length=3)
    warn_percent: StrictInt | None = Field(default=None, alias="warnPercent", ge=1, le=100)
    alert_at: StrictStr | None = Field(default=None, alias="alertAt", max_length=16)

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if _CURRENCY_RE.fullmatch(cleaned) is None:
            raise ValueError("currency 必须是 3 位大写 ISO 代码")
        return cleaned


class AgentInboxJsonInput(CamelModel):
    """JSON 形式提交票据收件箱草稿入参."""

    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        extra="allow",
    )

    file_name: StrictStr = Field(
        default="receipt.json", alias="fileName", min_length=1, max_length=255
    )
    file_id: StrictStr | None = Field(default=None, alias="fileId", max_length=64)
    doc_kind: StrictStr = Field(default="invoice", alias="docKind", min_length=1, max_length=32)
    raw_text: StrictStr | None = Field(default=None, alias="rawText")
    content: StrictStr | None = Field(default=None)
    vendor: StrictStr | None = Field(default=None, max_length=128)
    invoice_no: StrictStr | None = Field(default=None, alias="invoiceNo", max_length=64)
    issue_date: StrictStr | None = Field(default=None, alias="issueDate", max_length=32)
    currency: StrictStr = Field(default="CNY", min_length=3, max_length=3)
    amount: Any = Field(default=None)
    tax_amount: Any = Field(default=None, alias="taxAmount")


class AgentAlertAckInput(CamelModel):
    """确认告警入参."""

    comment: StrictStr | None = Field(default=None, max_length=2000)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    dispatcher = make_action_dispatcher(
        session,
        permission_service,
        undo_restore=CATALOG_UNDO_RESTORE,
    )
    db_mode = get_ai_mode(session)
    dispatcher.ai_mode = db_mode
    dispatcher.ai_enabled = db_mode == "normal"
    return dispatcher


def _parse_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id.strip())
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_input_uuid(raw_id: str, *, field_name: str) -> UUID:
    try:
        return UUID(raw_id.strip())
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"{field_name} 必须是合法 UUID",
            details={"field": field_name},
            status_code=422,
        ) from exc


def _parse_decimal_amount(value: Any, *, currency: str, field_name: str) -> Decimal:
    if type(value) is bool or type(value) is float:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"{field_name} 禁止使用布尔或浮点数",
            details={"field": field_name},
            status_code=422,
        )
    parsed: Decimal
    if type(value) is int:
        parsed = Decimal(value)
    elif type(value) is Decimal:
        parsed = value
    elif type(value) is str:
        loc = locale_for(None, currency)
        try:
            parsed = parse_amount(value, loc)
        except AmountParseError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"{field_name} 金额格式无效",
                details={"field": field_name, "value": value},
                status_code=422,
            ) from exc
    elif type(value) is dict:
        if "amountMinor" not in value:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"{field_name} 缺少 amountMinor",
                details={"field": field_name},
                status_code=422,
            )
        minor_val = value["amountMinor"]
        if type(minor_val) is not int or type(minor_val) is bool:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"{field_name}.amountMinor 必须是整数",
                details={"field": field_name},
                status_code=422,
            )
        if "currency" in value and value["currency"] is not None:
            money_cur = str(value["currency"]).strip().upper()
            if money_cur != currency:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    f"{field_name}.currency 与目标币种不一致",
                    details={"field": field_name},
                    status_code=422,
                )
        parsed = Decimal(minor_val) / _BPS_SCALE
    else:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"{field_name} 类型不支持",
            details={"field": field_name},
            status_code=422,
        )

    if not parsed.is_finite() or parsed < Decimal(0):
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"{field_name} 必须是非负有限金额",
            details={"field": field_name},
            status_code=422,
        )
    return parsed.quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)


def _format_decimal_str(value: Decimal) -> str:
    return str(value.quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP))


def _rate_bps(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        return 0
    ratio = (Decimal(numerator) * _BPS_SCALE) / Decimal(denominator)
    return int(ratio.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _bps_to_percent_str(bps: int) -> str:
    pct = Decimal(bps) / Decimal(100)
    return f"{pct.quantize(_PERCENT_QUANTUM, rounding=ROUND_HALF_UP)}%"


def _actor_user_id(principal: Principal) -> UUID:
    actor = principal.effective_user_id or principal.user_id
    if actor is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    return actor


def _paginate[ItemT](items: list[ItemT], page: int, page_size: int) -> dict[str, Any]:
    total = len(items)
    start = (page - 1) * page_size
    end = start + page_size
    return {
        "items": items[start:end],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _serialize_task(row: AgentTaskRecord) -> dict[str, Any]:
    cfg = dict(row.config_json) if type(row.config_json) is dict else {}
    delegator_val = cfg.get("delegatorUserId")
    scope_val = cfg.get("delegationScope")
    return {
        "id": str(row.id),
        "taskId": str(row.id),
        "name": row.name,
        "taskKind": row.task_kind,
        "scheduleCron": row.schedule_cron,
        "schedule": row.schedule_cron,
        "agentDefinitionId": None
        if row.agent_definition_id is None
        else str(row.agent_definition_id),
        "delegatorUserId": None if delegator_val is None else str(delegator_val),
        "delegationScope": list(scope_val) if type(scope_val) is list else [],
        "enabled": bool(row.enabled),
        "status": row.status,
        "config": cfg,
        "lastRunAt": None if row.last_run_at is None else row.last_run_at.isoformat(),
        "version": int(row.version),
        "createdBy": str(row.created_by),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def list_agent_tasks(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询后台/定时任务分页列表."""
    permission_service.require(principal, "agent_tool:read")
    stmt = select(AgentTaskRecord)
    if q is not None and q.strip():
        needle = q.strip()
        like_pat = f"%{needle}%"
        stmt = stmt.where(
            AgentTaskRecord.name.ilike(like_pat)
            | AgentTaskRecord.task_kind.ilike(like_pat)
            | AgentTaskRecord.status.ilike(like_pat)
            | uuid_text_match(AgentTaskRecord.id, needle)
        )
    if sort == "createdAt:asc":
        stmt = stmt.order_by(AgentTaskRecord.created_at.asc())
    elif sort == "name:asc":
        stmt = stmt.order_by(AgentTaskRecord.name.asc())
    else:
        stmt = stmt.order_by(AgentTaskRecord.created_at.desc())
    rows = list(session.scalars(stmt))
    serialized = [_serialize_task(row) for row in rows]
    return _paginate(serialized, page, page_size)


def get_agent_task(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    task_id_raw: str,
) -> dict[str, Any]:
    """查询单条后台/定时任务详情."""
    permission_service.require(principal, "agent_tool:read")
    task_uuid = _parse_uuid(task_id_raw, message="后台任务不存在")
    row = session.get(AgentTaskRecord, task_uuid)
    if row is None:
        raise not_found(message="后台任务不存在")
    return _serialize_task(row)


def create_agent_task(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: AgentTaskCreateInput,
    idempotency_key: str | None,
    request_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建定时/后台任务 (critical 仅真人可执行)."""
    payload_dump = body.model_dump(mode="json", by_alias=True)

    def _work() -> dict[str, Any]:
        actor_id = _actor_user_id(principal)
        schedule_cron = body.schedule_cron if body.schedule_cron is not None else body.schedule
        if schedule_cron is not None:
            schedule_cron = schedule_cron.strip()
            if not schedule_cron:
                schedule_cron = None
        agent_def_uuid: UUID | None
        if body.agent_definition_id is not None and body.agent_definition_id.strip():
            agent_def_uuid = _parse_input_uuid(
                body.agent_definition_id, field_name="agentDefinitionId"
            )
        else:
            agent_def_uuid = None

        delegator_id: str
        if body.delegator_user_id is not None and body.delegator_user_id.strip():
            delegator_id = str(
                _parse_input_uuid(body.delegator_user_id, field_name="delegatorUserId")
            )
        else:
            delegator_id = str(actor_id)

        cfg = dict(body.config)
        cfg["delegatorUserId"] = delegator_id
        if body.delegation_scope is not None:
            cfg["delegationScope"] = list(body.delegation_scope)

        resolved_status: str
        if body.status is not None:
            resolved_status = body.status
        elif body.enabled:
            resolved_status = "active"
        else:
            resolved_status = "paused"

        now = datetime.now(UTC)
        row = AgentTaskRecord(
            id=uuid4(),
            name=body.name,
            task_kind=body.task_kind,
            schedule_cron=schedule_cron,
            agent_definition_id=agent_def_uuid,
            enabled=bool(body.enabled),
            status=resolved_status,
            config_json=cfg,
            last_run_at=None,
            version=1,
            created_by=actor_id,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        serialized = _serialize_task(row)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="AgentTask",
            action="AgentTask.create",
            diff={"before": None, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        return {**serialized, "auditLogId": str(audit.id)}

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="agent_tool:create",
        risk_tier=RiskTier.CRITICAL,
        action="AgentTask.create",
        entity="AgentTask",
        entity_id=None,
        payload=payload_dump,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def update_agent_task(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    task_id_raw: str,
    body: AgentTaskUpdateInput,
    idempotency_key: str | None,
    request_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """启停或修改后台任务 (critical 仅真人可执行)."""
    permission_service.require(principal, "agent_tool:write")
    task_uuid = _parse_uuid(task_id_raw, message="后台任务不存在")
    existing = session.get(AgentTaskRecord, task_uuid)
    if existing is None:
        raise not_found(message="后台任务不存在")

    payload_dump = {
        "taskId": str(task_uuid),
        **body.model_dump(mode="json", by_alias=True),
    }

    def _work() -> dict[str, Any]:
        row = session.get(AgentTaskRecord, task_uuid)
        if row is None:
            raise not_found(message="后台任务不存在")
        if body.expected_version is not None and int(row.version) != body.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "任务版本已变化",
                details={
                    "expectedVersion": body.expected_version,
                    "actualVersion": int(row.version),
                },
            )
        before = _serialize_task(row)
        if body.name is not None:
            cleaned_name = body.name.strip()
            if not cleaned_name:
                raise APIError(ErrorCode.VALIDATION_ERROR, "任务名称不能为空", status_code=422)
            row.name = cleaned_name
        if body.task_kind is not None:
            cleaned_kind = body.task_kind.strip()
            if not cleaned_kind:
                raise APIError(ErrorCode.VALIDATION_ERROR, "任务类型不能为空", status_code=422)
            row.task_kind = cleaned_kind
        schedule_val = body.schedule_cron if body.schedule_cron is not None else body.schedule
        if schedule_val is not None:
            cleaned_cron = schedule_val.strip()
            row.schedule_cron = cleaned_cron if cleaned_cron else None
        if body.agent_definition_id is not None:
            if body.agent_definition_id.strip():
                row.agent_definition_id = _parse_input_uuid(
                    body.agent_definition_id, field_name="agentDefinitionId"
                )
            else:
                row.agent_definition_id = None

        cfg = dict(row.config_json) if type(row.config_json) is dict else {}
        if body.config is not None:
            cfg.update(body.config)
        if body.delegator_user_id is not None and body.delegator_user_id.strip():
            cfg["delegatorUserId"] = str(
                _parse_input_uuid(body.delegator_user_id, field_name="delegatorUserId")
            )
        if body.delegation_scope is not None:
            cfg["delegationScope"] = list(body.delegation_scope)
        row.config_json = cfg
        flag_modified(row, "config_json")

        if body.enabled is not None and body.status is None:
            row.enabled = bool(body.enabled)
            row.status = "active" if body.enabled else "paused"
        elif body.status is not None and body.enabled is None:
            if body.status not in _ALLOWED_TASK_STATUSES:
                raise APIError(ErrorCode.VALIDATION_ERROR, "无效的任务状态", status_code=422)
            row.status = body.status
            if body.status == "paused":
                row.enabled = False
            elif body.status == "active":
                row.enabled = True
        elif body.enabled is not None and body.status is not None:
            row.enabled = bool(body.enabled)
            row.status = body.status

        row.version = int(row.version) + 1
        row.updated_at = datetime.now(UTC)
        session.flush()
        after = _serialize_task(row)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="AgentTask",
            action="AgentTask.update",
            diff={"before": before, "after": after},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        return {**after, "auditLogId": str(audit.id)}

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="AgentTask.update",
        entity="AgentTask",
        entity_id=None,
        payload=payload_dump,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def _serialize_prompt(row: PromptVersion) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "promptId": str(row.id),
        "name": row.name,
        "version": row.version,
        "sha256": row.sha256,
        "content": row.content,
        "body": row.content,
        "status": "active",
        "createdAt": row.created_at.isoformat(),
    }


def list_prompt_versions(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询提示词版本分页列表."""
    permission_service.require(principal, "agent_tool:read")
    stmt = select(PromptVersion)
    if q is not None and q.strip():
        needle = q.strip()
        like_pat = f"%{needle}%"
        stmt = stmt.where(
            PromptVersion.name.ilike(like_pat)
            | PromptVersion.version.ilike(like_pat)
            | PromptVersion.sha256.ilike(like_pat)
            | uuid_text_match(PromptVersion.id, needle)
        )
    if sort == "createdAt:asc":
        stmt = stmt.order_by(PromptVersion.created_at.asc())
    elif sort == "name:asc":
        stmt = stmt.order_by(PromptVersion.name.asc())
    else:
        stmt = stmt.order_by(PromptVersion.created_at.desc())
    rows = list(session.scalars(stmt))
    return _paginate([_serialize_prompt(row) for row in rows], page, page_size)


def create_prompt_version(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: PromptVersionCreateInput,
    idempotency_key: str | None,
    request_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建提示词版本 (计算 sha256 并拦截同名同内容重复)."""
    payload_dump = body.model_dump(mode="json", by_alias=True)

    def _work() -> dict[str, Any]:
        raw_content = body.content if body.content is not None else body.body
        if raw_content is None or not raw_content.strip():
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "提示词正文 (content/body) 不能为空",
                details={"field": "content"},
                status_code=422,
            )
        content_text = raw_content
        digest = hashlib.sha256(content_text.encode("utf-8")).hexdigest()
        dup = session.scalar(
            select(PromptVersion).where(
                PromptVersion.name == body.name,
                PromptVersion.sha256 == digest,
            )
        )
        if dup is not None:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "同名且相同 sha256 的提示词版本已存在",
                details={"name": body.name, "sha256": digest, "existingId": str(dup.id)},
                status_code=409,
            )

        version_text: str
        if body.version is not None:
            version_text = str(body.version).strip()
            if not version_text or len(version_text) > 32:
                raise APIError(
                    ErrorCode.VALIDATION_ERROR,
                    "version 长度必须在 1 到 32 之间",
                    details={"field": "version"},
                    status_code=422,
                )
        else:
            existing_count = session.scalar(
                select(func.count())
                .select_from(PromptVersion)
                .where(PromptVersion.name == body.name)
            )
            next_num = int(existing_count) + 1 if existing_count is not None else 1
            version_text = f"v{next_num}"

        now = datetime.now(UTC)
        row = PromptVersion(
            id=uuid4(),
            name=body.name,
            version=version_text,
            sha256=digest,
            content=content_text,
            created_at=now,
        )
        session.add(row)
        session.flush()
        serialized = _serialize_prompt(row)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="PromptVersion",
            action="PromptVersion.create",
            diff={"before": None, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        return {**serialized, "auditLogId": str(audit.id)}

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="PromptVersion.create",
        entity="PromptVersion",
        entity_id=None,
        payload=payload_dump,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def _builtin_offline_cases() -> list[dict[str, Any]]:
    """确定性离线评测集，覆盖数字幻觉校验、工具安全词边界、金额解析与隐私脱敏."""
    from crosserp.agent.tools import Citation

    case_results: list[dict[str, Any]] = []

    ok_1, reason_1 = verify_numbers(
        "本月利润为 123.45",
        [Citation(table="profit_snapshot", id="s1", field="profit", value="123.45")],
    )
    case_results.append(
        {
            "caseId": "eval-verify-numbers-pass",
            "name": "数字引用一致性校验通过",
            "category": "grounding",
            "passed": ok_1 is True and reason_1 is None,
            "expected": True,
            "actual": ok_1,
            "detail": "引用匹配成功" if reason_1 is None else reason_1,
        }
    )

    ok_2, reason_2 = verify_numbers(
        "本月利润为 999.99",
        [Citation(table="profit_snapshot", id="s1", field="profit", value="123.45")],
    )
    case_results.append(
        {
            "caseId": "eval-verify-numbers-reject",
            "name": "无来源数字幻觉拦截",
            "category": "grounding",
            "passed": ok_2 is False,
            "expected": False,
            "actual": ok_2,
            "detail": reason_2 if reason_2 is not None else "未拦截",
        }
    )

    blocked_bash = False
    try:
        ToolRegistryValidator.validate_tool(
            name="run_bash_command",
            kind="http",
            execution_mode="in_process",
            side_effect="none",
            subagent_type="general-purpose",
        )
    except APIError:
        blocked_bash = True
    case_results.append(
        {
            "caseId": "eval-guard-block-bash",
            "name": "禁止注册 bash 执行类工具",
            "category": "security",
            "passed": blocked_bash,
            "expected": True,
            "actual": blocked_bash,
            "detail": "已拦截 bash 危险关键字" if blocked_bash else "未拦截",
        }
    )

    allowed_exec = True
    try:
        ToolRegistryValidator.validate_tool(
            name="crosserp_execute",
            kind="erp_action",
            execution_mode="in_process",
            side_effect="propose",
            subagent_type="general-purpose",
        )
    except APIError:
        allowed_exec = False
    case_results.append(
        {
            "caseId": "eval-guard-word-boundary",
            "name": "合法词边界名称 crosserp_execute 放行",
            "category": "security",
            "passed": allowed_exec,
            "expected": True,
            "actual": allowed_exec,
            "detail": "词边界放行成功" if allowed_exec else "误杀合法工具",
        }
    )

    redacted_val = redact({"buyer_email": "alice@example.com", "note": "联系 13800138000"})
    redacted_ok = (
        type(redacted_val) is dict
        and "alice@example.com" not in str(redacted_val)
        and "13800138000" not in str(redacted_val)
    )
    case_results.append(
        {
            "caseId": "eval-pii-redact",
            "name": "个人敏感信息脱敏",
            "category": "privacy",
            "passed": redacted_ok,
            "expected": True,
            "actual": redacted_ok,
            "detail": "邮箱与手机号均已脱敏" if redacted_ok else "脱敏遗漏",
        }
    )
    return case_results


def _run_custom_case(case: EvalCaseInput) -> dict[str, Any]:
    actual_ok: bool
    detail: str
    if case.kind == "verify_numbers":
        from crosserp.agent.tools import Citation

        text_val = str(case.input_data["text"]) if "text" in case.input_data else ""
        raw_cites = case.input_data.get("citations")
        cite_list = list(raw_cites) if type(raw_cites) is list else []
        citations = [
            Citation(
                table="eval",
                id="c1",
                field="val",
                value=str(item),
            )
            for item in cite_list
        ]
        ok, reason = verify_numbers(text_val, citations)
        actual_ok = ok
        detail = "校验通过" if reason is None else reason
    elif case.kind == "tool_guard":
        tool_name = str(case.input_data["name"]) if "name" in case.input_data else ""
        actual_ok = True
        detail = "工具名通过安全校验"
        try:
            ToolRegistryValidator.validate_tool(
                name=tool_name,
                kind="erp_action",
                execution_mode="in_process",
                side_effect="none",
                subagent_type="general-purpose",
            )
        except APIError as exc:
            actual_ok = False
            detail = exc.message
    elif case.kind == "parse_amount":
        amount_text = str(case.input_data["text"]) if "text" in case.input_data else ""
        loc_val = str(case.input_data["locale"]) if "locale" in case.input_data else "us"
        loc: Literal["us", "eu"] = "eu" if loc_val == "eu" else "us"
        try:
            parsed = parse_amount(amount_text, loc)
            actual_ok = True
            detail = str(parsed)
        except (AmountParseError, ValueError) as exc:
            actual_ok = False
            detail = str(exc)
    else:
        raw_text = str(case.input_data["text"]) if "text" in case.input_data else ""
        cleaned = str(redact(raw_text))
        actual_ok = cleaned != raw_text if raw_text else True
        detail = cleaned

    passed = actual_ok is bool(case.expected_ok)
    return {
        "caseId": case.case_id,
        "name": case.name,
        "category": case.category,
        "passed": passed,
        "expected": bool(case.expected_ok),
        "actual": actual_ok,
        "detail": detail,
    }


def _serialize_eval_run(row: EvalRun) -> dict[str, Any]:
    details = dict(row.details_json) if type(row.details_json) is dict else {}
    raw_status = details.get("status")
    status = str(raw_status) if raw_status is not None else "finished"
    pass_rate_bps = _rate_bps(int(row.passed), int(row.total))
    return {
        "id": str(row.id),
        "evalId": str(row.id),
        "ts": row.ts.isoformat(),
        "model": row.model,
        "promptVersionId": None if row.prompt_version_id is None else str(row.prompt_version_id),
        "gitSha": row.git_sha,
        "total": int(row.total),
        "passed": int(row.passed),
        "passRateBps": pass_rate_bps,
        "passRatePercent": _bps_to_percent_str(pass_rate_bps),
        "status": status,
        "triggeredBy": row.triggered_by,
    }


def list_eval_runs(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询评测运行记录分页列表."""
    permission_service.require(principal, "agent_tool:read")
    stmt = select(EvalRun)
    if q is not None and q.strip():
        needle = q.strip()
        like_pat = f"%{needle}%"
        stmt = stmt.where(
            EvalRun.model.ilike(like_pat)
            | EvalRun.git_sha.ilike(like_pat)
            | uuid_text_match(EvalRun.id, needle)
        )
    stmt = stmt.order_by(EvalRun.ts.asc()) if sort == "ts:asc" else stmt.order_by(EvalRun.ts.desc())
    rows = list(session.scalars(stmt))
    return _paginate([_serialize_eval_run(row) for row in rows], page, page_size)


def create_eval_run(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: EvalRunCreateInput,
    idempotency_key: str | None,
    request_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """执行确定性离线评测集并落库 EvalRun."""
    payload_dump = body.model_dump(mode="json", by_alias=True)

    def _work() -> dict[str, Any]:
        actor_id = _actor_user_id(principal)
        prompt_uuid: UUID | None
        if body.prompt_version_id is not None and body.prompt_version_id.strip():
            prompt_uuid = _parse_input_uuid(body.prompt_version_id, field_name="promptVersionId")
            pv = session.get(PromptVersion, prompt_uuid)
            if pv is None:
                raise not_found(message="指定的提示词版本不存在")
        else:
            prompt_uuid = None

        if body.cases is not None and len(body.cases) > 0:
            case_results = [_run_custom_case(case) for case in body.cases]
        else:
            case_results = _builtin_offline_cases()

        total = len(case_results)
        passed = sum(1 for item in case_results if item["passed"] is True)
        now = datetime.now(UTC)
        row = EvalRun(
            id=uuid4(),
            ts=now,
            model=body.model.strip(),
            prompt_version_id=prompt_uuid,
            git_sha=body.git_sha.strip(),
            total=total,
            passed=passed,
            details_json={"status": "finished", "cases": case_results},
            triggered_by=str(actor_id),
        )
        session.add(row)
        session.flush()
        serialized = _serialize_eval_run(row)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="EvalRun",
            action="EvalRun.create",
            diff={"before": None, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        return {**serialized, "auditLogId": str(audit.id)}

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.LOW,
        action="EvalRun.create",
        entity="EvalRun",
        entity_id=None,
        payload=payload_dump,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def list_eval_cases(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    eval_id_raw: str,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页返回 EvalRun.details_json 中的 cases 列表."""
    permission_service.require(principal, "agent_tool:read")
    eval_uuid = _parse_uuid(eval_id_raw, message="评测运行记录不存在")
    row = session.get(EvalRun, eval_uuid)
    if row is None:
        raise not_found(message="评测运行记录不存在")

    details = dict(row.details_json) if type(row.details_json) is dict else {}
    raw_cases = details.get("cases")
    cases: list[dict[str, Any]] = []
    if type(raw_cases) is list:
        for item in raw_cases:
            if type(item) is dict:
                cases.append(dict(item))

    if q is not None and q.strip():
        needle = q.strip().casefold()
        cases = [
            item
            for item in cases
            if needle in str(item.get("caseId")).casefold()
            or needle in str(item.get("name")).casefold()
            or needle in str(item.get("category")).casefold()
            or needle in str(item.get("detail")).casefold()
        ]
    if sort == "passed:asc":
        cases.sort(key=lambda c: bool(c.get("passed")))
    elif sort == "caseId:asc":
        cases.sort(key=lambda c: str(c.get("caseId")))

    return _paginate(cases, page, page_size)


def _serialize_llm_call_summary(row: LlmCall) -> dict[str, Any]:
    """列表返回严格脱敏，绝不回传敏感问答正文."""
    cost_str: str | None
    cost_minor: int | None
    if row.cost_estimate is not None:
        cost_str = _format_decimal_str(row.cost_estimate)
        cost_minor = to_amount_minor(row.cost_estimate)
    else:
        cost_str = None
        cost_minor = None
    return {
        "id": str(row.id),
        "callId": str(row.id),
        "ts": row.ts.isoformat(),
        "userId": None if row.user_id is None else str(row.user_id),
        "username": row.username,
        "channel": row.channel,
        "model": row.model,
        "promptVersionId": str(row.prompt_version_id),
        "inputTokens": int(row.input_tokens),
        "outputTokens": int(row.output_tokens),
        "totalTokens": int(row.input_tokens) + int(row.output_tokens),
        "latencyMs": int(row.latency_ms),
        "costEstimate": cost_str,
        "costMinor": cost_minor,
        "currency": row.currency,
        "status": row.status,
        "refusalReason": row.refusal_reason,
        "hasQuestion": row.question_text is not None,
        "hasAnswer": row.answer_text is not None,
        "redacted": True,
        "traceId": row.trace_id,
        "requestId": row.request_id,
    }


def list_usage_calls(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询 LLM 调用脱敏列表."""
    permission_service.require(principal, "agent_tool:read")
    stmt = select(LlmCall)
    if q is not None and q.strip():
        needle = q.strip()
        like_pat = f"%{needle}%"
        stmt = stmt.where(
            LlmCall.model.ilike(like_pat)
            | LlmCall.channel.ilike(like_pat)
            | LlmCall.status.ilike(like_pat)
            | LlmCall.trace_id.ilike(like_pat)
            | uuid_text_match(LlmCall.id, needle)
        )
    stmt = stmt.order_by(LlmCall.ts.asc()) if sort == "ts:asc" else stmt.order_by(LlmCall.ts.desc())
    rows = list(session.scalars(stmt))
    return _paginate([_serialize_llm_call_summary(row) for row in rows], page, page_size)


def get_usage_call_detail(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    call_id_raw: str,
    request_id: str,
) -> dict[str, Any]:
    """读取单条 LLM 调用详情，并在同一事务中写入敏感读取审计日志."""
    permission_service.require(principal, "agent_tool:read")
    call_uuid = _parse_uuid(call_id_raw, message="LLM 调用记录不存在")
    row = session.get(LlmCall, call_uuid)
    if row is None:
        raise not_found(message="LLM 调用记录不存在")

    tool_rows = list(
        session.scalars(
            select(LlmToolCall)
            .where(LlmToolCall.llm_call_id == row.id)
            .order_by(LlmToolCall.seq.asc())
        )
    )
    tool_calls = [
        {
            "id": str(tc.id),
            "seq": int(tc.seq),
            "toolName": tc.tool_name,
            "args": serialize_tool_call_safe(dict(tc.args_json))
            if type(tc.args_json) is dict
            else tc.args_json,
            "resultRows": int(tc.result_rows),
            "latencyMs": int(tc.latency_ms),
            "status": tc.status,
        }
        for tc in tool_rows
    ]

    audit = DefaultAuditRecorder(session).record(
        principal=principal,
        entity="LlmCall",
        action="LlmCall.get",
        diff={
            "callId": str(row.id),
            "traceId": row.trace_id,
            "model": row.model,
            "sensitiveRead": True,
        },
        request_id=request_id,
    )
    base = _serialize_llm_call_summary(row)
    base["redacted"] = False
    base["questionText"] = row.question_text
    base["answerText"] = row.answer_text
    base["toolCalls"] = tool_calls
    base["auditLogId"] = str(audit.id)
    return base


def _period_bounds(period: str) -> tuple[datetime, datetime]:
    year_str, month_str = period.split("-", 1)
    year = int(year_str)
    month = int(month_str)
    start = datetime(year, month, 1, tzinfo=UTC)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=UTC)
    else:
        end = datetime(year, month + 1, 1, tzinfo=UTC)
    return start, end


def _serialize_budget(row: LlmBudget) -> dict[str, Any]:
    limit_str: str | None
    limit_minor: int | None
    if row.limit_amount is not None:
        limit_str = _format_decimal_str(row.limit_amount)
        limit_minor = to_amount_minor(row.limit_amount)
    else:
        limit_str = None
        limit_minor = None
    return {
        "id": str(row.id),
        "scope": row.scope,
        "userId": None if row.user_id is None else str(row.user_id),
        "period": row.period,
        "limitAmount": limit_str,
        "limitAmountMinor": limit_minor,
        "limitTokens": None if row.limit_tokens is None else int(row.limit_tokens),
        "currency": row.currency,
        "warnPercent": int(row.warn_percent),
        "createdBy": row.created_by,
        "createdAt": row.created_at.isoformat(),
    }


def _aggregate_usage(session: Session, *, period: str | None) -> tuple[int, int, int, Decimal]:
    stmt = select(LlmCall)
    if period is not None:
        start, end = _period_bounds(period)
        stmt = stmt.where(LlmCall.ts >= start, LlmCall.ts < end)
    calls = list(session.scalars(stmt))
    call_count = len(calls)
    input_tokens = 0
    output_tokens = 0
    total_cost = Decimal("0.0000")
    for call in calls:
        input_tokens += int(call.input_tokens)
        output_tokens += int(call.output_tokens)
        if call.cost_estimate is not None:
            total_cost += call.cost_estimate
    total_cost = total_cost.quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)
    return call_count, input_tokens, output_tokens, total_cost


def get_usage_summary(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    period: str | None,
) -> dict[str, Any]:
    """用 Decimal 与整数汇总 LLM 用量与预算配额."""
    permission_service.require(principal, "agent_tool:read")
    normalized_period: str | None
    if period is not None and period.strip():
        cleaned = period.strip()
        if _PERIOD_RE.fullmatch(cleaned) is None:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "period 必须为 YYYY-MM 格式",
                details={"field": "period"},
                status_code=422,
            )
        normalized_period = cleaned
    else:
        normalized_period = None

    call_count, input_tokens, output_tokens, total_cost = _aggregate_usage(
        session, period=normalized_period
    )
    total_tokens = input_tokens + output_tokens

    budget_stmt = select(LlmBudget).order_by(LlmBudget.created_at.desc())
    if normalized_period is not None:
        budget_stmt = budget_stmt.where(LlmBudget.period == normalized_period)
    budgets = list(session.scalars(budget_stmt))

    primary_budget = next((b for b in budgets if b.scope == "global"), None)
    if primary_budget is None and budgets:
        primary_budget = budgets[0]

    budget_limit_amount: str | None
    budget_limit_minor: int | None
    budget_limit_tokens: int | None
    usage_percent: str | None
    budget_currency: str

    if primary_budget is not None:
        budget_currency = primary_budget.currency
        budget_limit_tokens = (
            None if primary_budget.limit_tokens is None else int(primary_budget.limit_tokens)
        )
        if primary_budget.limit_amount is not None:
            budget_limit_amount = _format_decimal_str(primary_budget.limit_amount)
            budget_limit_minor = to_amount_minor(primary_budget.limit_amount)
            if primary_budget.limit_amount > Decimal(0):
                pct = (total_cost * Decimal(100)) / primary_budget.limit_amount
                usage_percent = str(pct.quantize(_PERCENT_QUANTUM, rounding=ROUND_HALF_UP))
            else:
                usage_percent = "0.00"
        else:
            budget_limit_amount = None
            budget_limit_minor = None
            usage_percent = None
    else:
        budget_currency = "CNY"
        budget_limit_amount = None
        budget_limit_minor = None
        budget_limit_tokens = None
        usage_percent = None

    all_alerts = list(session.scalars(select(LlmAlert)))
    unacked_count = sum(1 for a in all_alerts if a.acknowledged_at is None)

    return {
        "period": normalized_period,
        "callCount": call_count,
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "totalTokens": total_tokens,
        "totalCost": _format_decimal_str(total_cost),
        "totalCostMinor": to_amount_minor(total_cost),
        "currency": budget_currency,
        "budgetLimitAmount": budget_limit_amount,
        "budgetLimitAmountMinor": budget_limit_minor,
        "budgetLimitTokens": budget_limit_tokens,
        "usagePercent": usage_percent,
        "budgets": [_serialize_budget(b) for b in budgets],
        "alertCount": len(all_alerts),
        "unackedAlertCount": unacked_count,
    }


def _resolve_warn_percent(body: AgentBudgetUpdateInput) -> int:
    if body.warn_percent is not None:
        return int(body.warn_percent)
    if body.alert_at is not None and body.alert_at.strip():
        raw_text = body.alert_at.strip().rstrip("%")
        try:
            dec = Decimal(raw_text)
        except InvalidOperation as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "alertAt 格式无效",
                details={"field": "alertAt"},
                status_code=422,
            ) from exc
        if dec <= Decimal(1):
            dec = dec * Decimal(100)
        pct = int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if pct < 1 or pct > 100:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "告警阈值百分比必须在 1 到 100 之间",
                details={"field": "alertAt"},
                status_code=422,
            )
        return pct
    return 80


def update_agent_budget(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: AgentBudgetUpdateInput,
    idempotency_key: str | None,
    request_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """设置 LLM 预算与告警阈值，并按 Decimal 检查是否触发告警."""
    payload_dump = body.model_dump(mode="json", by_alias=True)

    def _work() -> dict[str, Any]:
        actor_id = _actor_user_id(principal)
        if body.scope not in _ALLOWED_BUDGET_SCOPES:
            raise APIError(ErrorCode.VALIDATION_ERROR, "无效的预算范围", status_code=422)

        target_user_id: UUID | None
        if body.user_id is not None and body.user_id.strip():
            target_user_id = _parse_input_uuid(body.user_id, field_name="userId")
        else:
            target_user_id = None

        now = datetime.now(UTC)
        period = body.period.strip() if body.period is not None else now.strftime("%Y-%m")
        if _PERIOD_RE.fullmatch(period) is None:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "period 必须为 YYYY-MM 格式",
                details={"field": "period"},
                status_code=422,
            )

        raw_limit = body.limit_amount if body.limit_amount is not None else body.monthly
        limit_amount: Decimal | None
        if raw_limit is not None:
            limit_amount = _parse_decimal_amount(
                raw_limit, currency=body.currency, field_name="limitAmount"
            )
        else:
            limit_amount = None

        if limit_amount is None and body.limit_tokens is None:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "limitAmount 或 limitTokens 至少填写一项",
                status_code=422,
            )

        warn_percent = _resolve_warn_percent(body)
        existing_stmt = select(LlmBudget).where(
            LlmBudget.scope == body.scope,
            LlmBudget.period == period,
        )
        if target_user_id is None:
            existing_stmt = existing_stmt.where(LlmBudget.user_id.is_(None))
        else:
            existing_stmt = existing_stmt.where(LlmBudget.user_id == target_user_id)
        row = session.scalar(existing_stmt)
        before: dict[str, Any] | None
        if row is None:
            before = None
            row = LlmBudget(
                id=uuid4(),
                scope=body.scope,
                user_id=target_user_id,
                period=period,
                limit_amount=limit_amount,
                limit_tokens=body.limit_tokens,
                currency=body.currency,
                warn_percent=warn_percent,
                created_by=str(actor_id),
                created_at=now,
            )
            session.add(row)
        else:
            before = _serialize_budget(row)
            row.limit_amount = limit_amount
            row.limit_tokens = body.limit_tokens
            row.currency = body.currency
            row.warn_percent = warn_percent
        session.flush()

        _call_count, in_tokens, out_tokens, used_amount = _aggregate_usage(session, period=period)
        used_tokens = in_tokens + out_tokens

        triggered_alerts: list[dict[str, Any]] = []
        if limit_amount is not None and limit_amount > Decimal(0):
            warn_threshold = (limit_amount * Decimal(warn_percent) / Decimal(100)).quantize(
                _MINOR_QUANTUM, rounding=ROUND_HALF_UP
            )
            amount_kind: str | None
            if used_amount >= limit_amount:
                amount_kind = "amount_exceeded"
            elif used_amount >= warn_threshold:
                amount_kind = "amount_warn"
            else:
                amount_kind = None
            if amount_kind is not None:
                alert_row = LlmAlert(
                    id=uuid4(),
                    ts=now,
                    budget_id=row.id,
                    kind=amount_kind,
                    used_amount=used_amount,
                    used_tokens=used_tokens,
                    acknowledged_by=None,
                    acknowledged_at=None,
                )
                session.add(alert_row)
                session.flush()
                triggered_alerts.append(_serialize_alert(alert_row))

        if body.limit_tokens is not None and body.limit_tokens > 0:
            tokens_kind: str | None
            if used_tokens >= body.limit_tokens:
                tokens_kind = "tokens_exceeded"
            elif used_tokens * 100 >= body.limit_tokens * warn_percent:
                tokens_kind = "tokens_warn"
            else:
                tokens_kind = None
            if tokens_kind is not None:
                alert_row = LlmAlert(
                    id=uuid4(),
                    ts=now,
                    budget_id=row.id,
                    kind=tokens_kind,
                    used_amount=used_amount,
                    used_tokens=used_tokens,
                    acknowledged_by=None,
                    acknowledged_at=None,
                )
                session.add(alert_row)
                session.flush()
                triggered_alerts.append(_serialize_alert(alert_row))

        serialized = _serialize_budget(row)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="AgentBudget",
            action="AgentBudget.update",
            diff={"before": before, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        return {
            **serialized,
            "status": "updated",
            "usedAmount": _format_decimal_str(used_amount),
            "usedTokens": used_tokens,
            "triggeredAlerts": triggered_alerts,
            "auditLogId": str(audit.id),
        }

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="agent_tool:write",
        risk_tier=RiskTier.CRITICAL,
        action="AgentBudget.update",
        entity="AgentBudget",
        entity_id=None,
        payload=payload_dump,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def _serialize_inbox_item(row: AgentInboxItem) -> dict[str, Any]:
    extracted = dict(row.extracted_json) if type(row.extracted_json) is dict else {}
    return {
        "id": str(row.id),
        "itemId": str(row.id),
        "userId": str(row.user_id),
        "fileId": None if row.file_id is None else str(row.file_id),
        "fileName": row.file_name,
        "docKind": row.doc_kind,
        "status": row.status,
        "extracted": extracted,
        "draftOnly": True,
        "suggestionId": None if row.suggestion_id is None else str(row.suggestion_id),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def list_inbox_items(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询票据收件箱分页列表."""
    permission_service.require(principal, "agent_tool:read")
    stmt = select(AgentInboxItem)
    if q is not None and q.strip():
        needle = q.strip()
        like_pat = f"%{needle}%"
        stmt = stmt.where(
            AgentInboxItem.file_name.ilike(like_pat)
            | AgentInboxItem.doc_kind.ilike(like_pat)
            | AgentInboxItem.status.ilike(like_pat)
            | uuid_text_match(AgentInboxItem.id, needle)
        )
    if sort == "createdAt:asc":
        stmt = stmt.order_by(AgentInboxItem.created_at.asc())
    else:
        stmt = stmt.order_by(AgentInboxItem.created_at.desc())
    rows = list(session.scalars(stmt))
    return _paginate([_serialize_inbox_item(row) for row in rows], page, page_size)


def _deterministic_extract_receipt(
    *,
    file_name: str,
    doc_kind: str,
    text_sample: str,
    meta: dict[str, Any],
    file_sha256: str | None,
) -> dict[str, Any]:
    """确定性票据结构化抽取（纯正则与 Decimal 金额解析，不直接写财务正式表）."""
    currency = "CNY"
    if "currency" in meta and meta["currency"] is not None:
        candidate_cur = str(meta["currency"]).strip().upper()
        if _CURRENCY_RE.fullmatch(candidate_cur) is not None:
            currency = candidate_cur
    elif "USD" in text_sample.upper() or "$" in text_sample:
        currency = "USD"
    elif "EUR" in text_sample.upper() or "€" in text_sample:
        currency = "EUR"

    amount_dec = Decimal("0.0000")
    if "amount" in meta and meta["amount"] is not None:
        amount_dec = _parse_decimal_amount(meta["amount"], currency=currency, field_name="amount")
    else:
        match = (
            _CURRENCY_AMOUNT_RE.search(text_sample)
            or _LABELED_AMOUNT_RE.search(text_sample)
            or _DECIMAL_AMOUNT_RE.search(text_sample)
        )
        if match is not None:
            loc = locale_for(None, currency)
            try:
                amount_dec = parse_amount(match.group(1), loc).quantize(
                    _MINOR_QUANTUM, rounding=ROUND_HALF_UP
                )
            except AmountParseError:
                amount_dec = Decimal("0.0000")

    tax_dec = Decimal("0.0000")
    if "taxAmount" in meta and meta["taxAmount"] is not None:
        tax_dec = _parse_decimal_amount(
            meta["taxAmount"], currency=currency, field_name="taxAmount"
        )

    invoice_no: str | None
    if "invoiceNo" in meta and meta["invoiceNo"] is not None:
        invoice_no = str(meta["invoiceNo"]).strip()
    else:
        inv_match = _INVOICE_NO_RE.search(text_sample)
        invoice_no = inv_match.group(0) if inv_match is not None else None

    issue_date: str | None
    if "issueDate" in meta and meta["issueDate"] is not None:
        issue_date = str(meta["issueDate"]).strip()
    else:
        date_match = _DATE_RE.search(text_sample)
        issue_date = date_match.group(1) if date_match is not None else None

    vendor = (
        str(meta["vendor"]).strip()
        if "vendor" in meta and meta["vendor"] is not None
        else "待确认供应商"
    )
    inferred_kind = doc_kind
    lowered_name = file_name.casefold()
    if doc_kind not in _ALLOWED_DOC_KINDS:
        inferred_kind = "other"
    elif "freight" in lowered_name or "waybill" in lowered_name:
        inferred_kind = "freight_bill"
    elif "customs" in lowered_name:
        inferred_kind = "customs"

    suggested_action = (
        "ExpenseClaim.create" if inferred_kind in {"receipt", "invoice"} else "Voucher.create"
    )
    return {
        "docKind": inferred_kind,
        "vendor": vendor,
        "invoiceNo": invoice_no,
        "issueDate": issue_date,
        "currency": currency,
        "amount": _format_decimal_str(amount_dec),
        "amountMinor": to_amount_minor(amount_dec),
        "taxAmount": _format_decimal_str(tax_dec),
        "taxAmountMinor": to_amount_minor(tax_dec),
        "suggestedAction": suggested_action,
        "draftOnly": True,
        "fileSha256": file_sha256,
    }


def create_inbox_from_upload(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    filename: str,
    content_type: str | None,
    content: bytes,
    meta_raw: str | None,
    file_storage: FileStorage,
    idempotency_key: str | None,
    request_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """通过 multipart 文件上传生成票据解析草稿（不写财务正式表）."""
    cleaned_name = filename.strip()
    if not cleaned_name:
        raise APIError(ErrorCode.VALIDATION_ERROR, "文件名不能为空", status_code=422)
    size = len(content)
    if size == 0:
        raise APIError(ErrorCode.VALIDATION_ERROR, "上传文件不能为空", status_code=422)
    if size > MAX_INBOX_FILE_SIZE_BYTES:
        raise APIError(ErrorCode.VALIDATION_ERROR, "上传文件超过大小限制", status_code=422)

    meta: dict[str, Any] = {}
    if meta_raw is not None and meta_raw.strip():
        try:
            loaded = json.loads(meta_raw)
        except json.JSONDecodeError as exc:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "meta 必须是合法 JSON 字符串",
                details={"field": "meta"},
                status_code=422,
            ) from exc
        if type(loaded) is not dict:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "meta 必须是 JSON 对象",
                details={"field": "meta"},
                status_code=422,
            )
        meta = dict(loaded)

    digest = hashlib.sha256(content).hexdigest()
    raw_doc_kind = meta.get("docKind")
    doc_kind = str(raw_doc_kind).strip() if raw_doc_kind else "invoice"
    text_sample = content[:65536].decode("utf-8", errors="replace")
    payload_dump = {
        "mode": "multipart",
        "fileName": cleaned_name,
        "sha256": digest,
        "docKind": doc_kind,
        "meta": meta,
    }

    def _work() -> dict[str, Any]:
        actor_id = _actor_user_id(principal)
        existing_file = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
        file_row: FileObject
        if existing_file is not None:
            file_row = existing_file
        else:
            stored_path = file_storage.write(digest, content)
            file_row = FileObject(
                id=uuid4(),
                sha256=digest,
                filename=cleaned_name[:255],
                content_type=content_type,
                size=size,
                storage_path=str(stored_path),
                uploaded_by=actor_id,
                created_at=datetime.now(UTC),
            )
            session.add(file_row)
            session.flush()

        extracted = _deterministic_extract_receipt(
            file_name=cleaned_name[:255],
            doc_kind=doc_kind,
            text_sample=text_sample,
            meta=meta,
            file_sha256=digest,
        )
        now = datetime.now(UTC)
        item = AgentInboxItem(
            id=uuid4(),
            user_id=actor_id,
            file_id=file_row.id,
            file_name=cleaned_name[:255],
            doc_kind=extracted["docKind"],
            status="classified",
            extracted_json=extracted,
            suggestion_id=None,
            created_at=now,
            updated_at=now,
        )
        session.add(item)
        session.flush()
        serialized = _serialize_inbox_item(item)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="AgentInbox",
            action="AgentInbox.create",
            diff={"before": None, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        return {**serialized, "auditLogId": str(audit.id)}

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="agent_tool:read",
        risk_tier=RiskTier.LOW,
        action="AgentInbox.create",
        entity="AgentInbox",
        entity_id=None,
        payload=payload_dump,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def create_inbox_from_json(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: AgentInboxJsonInput,
    idempotency_key: str | None,
    request_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """通过 JSON body 生成票据解析草稿（不写财务正式表）."""
    payload_dump = {
        "mode": "json",
        **body.model_dump(mode="json", by_alias=True),
    }

    def _work() -> dict[str, Any]:
        actor_id = _actor_user_id(principal)
        file_uuid: UUID | None
        if body.file_id is not None and body.file_id.strip():
            file_uuid = _parse_input_uuid(body.file_id, field_name="fileId")
        else:
            file_uuid = None

        fallback_content = body.content if body.content is not None else ""
        text_sample = body.raw_text if body.raw_text is not None else fallback_content
        meta: dict[str, Any] = {
            "currency": body.currency,
        }
        if body.vendor is not None:
            meta["vendor"] = body.vendor
        if body.invoice_no is not None:
            meta["invoiceNo"] = body.invoice_no
        if body.issue_date is not None:
            meta["issueDate"] = body.issue_date
        if body.amount is not None:
            meta["amount"] = body.amount
        if body.tax_amount is not None:
            meta["taxAmount"] = body.tax_amount

        extracted = _deterministic_extract_receipt(
            file_name=body.file_name.strip(),
            doc_kind=body.doc_kind.strip(),
            text_sample=text_sample,
            meta=meta,
            file_sha256=None,
        )
        now = datetime.now(UTC)
        item = AgentInboxItem(
            id=uuid4(),
            user_id=actor_id,
            file_id=file_uuid,
            file_name=body.file_name.strip()[:255],
            doc_kind=extracted["docKind"],
            status="classified",
            extracted_json=extracted,
            suggestion_id=None,
            created_at=now,
            updated_at=now,
        )
        session.add(item)
        session.flush()
        serialized = _serialize_inbox_item(item)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="AgentInbox",
            action="AgentInbox.create",
            diff={"before": None, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        return {**serialized, "auditLogId": str(audit.id)}

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="agent_tool:read",
        risk_tier=RiskTier.LOW,
        action="AgentInbox.create",
        entity="AgentInbox",
        entity_id=None,
        payload=payload_dump,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def _serialize_alert(row: LlmAlert) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "alertId": str(row.id),
        "ts": row.ts.isoformat(),
        "budgetId": str(row.budget_id),
        "kind": row.kind,
        "usedAmount": _format_decimal_str(row.used_amount),
        "usedAmountMinor": to_amount_minor(row.used_amount),
        "usedTokens": int(row.used_tokens),
        "status": "acked" if row.acknowledged_at is not None else "open",
        "acknowledgedBy": None if row.acknowledged_by is None else str(row.acknowledged_by),
        "acknowledgedAt": None if row.acknowledged_at is None else row.acknowledged_at.isoformat(),
    }


def list_agent_alerts(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """查询主动提醒/预算告警分页列表."""
    permission_service.require(principal, "agent_tool:read")
    stmt = select(LlmAlert)
    if q is not None and q.strip():
        needle = q.strip()
        like_pat = f"%{needle}%"
        if needle.casefold() == "open":
            stmt = stmt.where(LlmAlert.acknowledged_at.is_(None))
        elif needle.casefold() == "acked":
            stmt = stmt.where(LlmAlert.acknowledged_at.is_not(None))
        else:
            stmt = stmt.where(LlmAlert.kind.ilike(like_pat) | uuid_text_match(LlmAlert.id, needle))
    if sort == "ts:asc":
        stmt = stmt.order_by(LlmAlert.ts.asc())
    else:
        stmt = stmt.order_by(LlmAlert.ts.desc())
    rows = list(session.scalars(stmt))
    return _paginate([_serialize_alert(row) for row in rows], page, page_size)


def ack_agent_alert(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    alert_id_raw: str,
    body: AgentAlertAckInput,
    idempotency_key: str | None,
    request_id: str,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """确认告警（更新 LlmAlert.acknowledged_by 与 acknowledged_at）."""
    permission_service.require(principal, "agent_tool:read")
    alert_uuid = _parse_uuid(alert_id_raw, message="告警记录不存在")
    existing = session.get(LlmAlert, alert_uuid)
    if existing is None:
        raise not_found(message="告警记录不存在")

    payload_dump = {
        "alertId": str(alert_uuid),
        **body.model_dump(mode="json", by_alias=True),
    }

    def _work() -> dict[str, Any]:
        row = session.get(LlmAlert, alert_uuid)
        if row is None:
            raise not_found(message="告警记录不存在")
        actor_id = _actor_user_id(principal)
        row.acknowledged_by = actor_id
        row.acknowledged_at = datetime.now(UTC)
        session.flush()
        serialized = _serialize_alert(row)
        if body.comment is not None:
            serialized["comment"] = body.comment
        return serialized

    result = _dispatcher(session, permission_service).dispatch(
        principal=principal,
        permission="agent_tool:read",
        risk_tier=RiskTier.LOW,
        action="AgentAlert.ack",
        entity="AgentAlert",
        entity_id=None,
        payload=payload_dump,
        idempotency_key=idempotency_key,
        request_id=request_id,
        tool_call_id=tool_call_id,
        business_action=_work,
    )
    return dict(result)


def get_agent_trust(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """基于 AgentSuggestion 与 EvalRun 用 Decimal/bps 计算可信度看板."""
    permission_service.require(principal, "agent_tool:read")
    suggestions = list(session.scalars(select(AgentSuggestion)))
    eval_runs = list(session.scalars(select(EvalRun).order_by(EvalRun.ts.desc())))

    total_suggestions = len(suggestions)
    adopted_count = sum(1 for item in suggestions if item.status in _ADOPTED_SUGGESTION_STATUSES)
    executed_or_undone_count = sum(
        1 for item in suggestions if item.status in _EXECUTED_OR_UNDONE_STATUSES
    )
    undone_count = sum(1 for item in suggestions if item.status == "undone")
    dismissed_count = sum(1 for item in suggestions if item.status == "dismissed")
    rejected_count = sum(1 for item in suggestions if item.status == "rejected")

    adoption_rate_bps = _rate_bps(adopted_count, total_suggestions)
    undo_rate_bps = _rate_bps(undone_count, executed_or_undone_count)

    eval_total_cases = sum(int(run.total) for run in eval_runs)
    eval_passed_cases = sum(int(run.passed) for run in eval_runs)
    eval_pass_rate_bps = _rate_bps(eval_passed_cases, eval_total_cases)

    by_kind_counts: dict[str, dict[str, int]] = {}
    for item in suggestions:
        bucket = by_kind_counts.get(item.kind)
        if bucket is None:
            bucket = {"total": 0, "adopted": 0, "executedOrUndone": 0, "undone": 0}
            by_kind_counts[item.kind] = bucket
        bucket["total"] += 1
        if item.status in _ADOPTED_SUGGESTION_STATUSES:
            bucket["adopted"] += 1
        if item.status in _EXECUTED_OR_UNDONE_STATUSES:
            bucket["executedOrUndone"] += 1
        if item.status == "undone":
            bucket["undone"] += 1

    breakdown: list[dict[str, Any]] = []
    for kind_name in sorted(by_kind_counts):
        counts = by_kind_counts[kind_name]
        kind_adopt_bps = _rate_bps(counts["adopted"], counts["total"])
        kind_undo_bps = _rate_bps(counts["undone"], counts["executedOrUndone"])
        breakdown.append(
            {
                "kind": kind_name,
                "total": counts["total"],
                "adopted": counts["adopted"],
                "undone": counts["undone"],
                "adoptionRateBps": kind_adopt_bps,
                "adoptionRatePercent": _bps_to_percent_str(kind_adopt_bps),
                "undoRateBps": kind_undo_bps,
                "undoRatePercent": _bps_to_percent_str(kind_undo_bps),
            }
        )

    latest_eval_id = str(eval_runs[0].id) if eval_runs else None
    return {
        "totalSuggestions": total_suggestions,
        "adoptedCount": adopted_count,
        "executedOrUndoneCount": executed_or_undone_count,
        "undoneCount": undone_count,
        "dismissedCount": dismissed_count,
        "rejectedCount": rejected_count,
        "adoptionRateBps": adoption_rate_bps,
        "adoptionRatePercent": _bps_to_percent_str(adoption_rate_bps),
        "undoRateBps": undo_rate_bps,
        "undoRatePercent": _bps_to_percent_str(undo_rate_bps),
        "evalRunCount": len(eval_runs),
        "evalTotalCases": eval_total_cases,
        "evalPassedCases": eval_passed_cases,
        "evalPassRateBps": eval_pass_rate_bps,
        "evalPassRatePercent": _bps_to_percent_str(eval_pass_rate_bps),
        "latestEvalRunId": latest_eval_id,
        "byKind": breakdown,
    }


__all__ = [
    "AgentAlertAckInput",
    "AgentBudgetUpdateInput",
    "AgentInboxJsonInput",
    "AgentTaskCreateInput",
    "AgentTaskUpdateInput",
    "EvalRunCreateInput",
    "PromptVersionCreateInput",
    "ack_agent_alert",
    "create_agent_task",
    "create_eval_run",
    "create_inbox_from_json",
    "create_inbox_from_upload",
    "create_prompt_version",
    "get_agent_task",
    "get_agent_trust",
    "get_usage_call_detail",
    "get_usage_summary",
    "list_agent_alerts",
    "list_agent_tasks",
    "list_eval_cases",
    "list_eval_runs",
    "list_inbox_items",
    "list_prompt_versions",
    "list_usage_calls",
    "update_agent_budget",
    "update_agent_task",
]
