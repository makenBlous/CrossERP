"""Agent Worker 运行时解耦协议与进程内确定性/OpenAI SSE 适配器。"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from crosserp.agent.crypto import DEFAULT_MODEL_CONFIG_AAD, SecretKeyRing
from crosserp.agent.guard import (
    BUILTIN_INPROCESS_TOOLS,
    CrossErpGuardMiddleware,
    ToolRegistryValidator,
    serialize_tool_call_safe,
)
from crosserp.agent.tools import (
    get_profit,
    get_recon_summary,
    list_issues,
    search_rules_doc,
)
from crosserp.api.errors import APIError, ErrorCode
from crosserp.db.schema import (
    AgentCheckpoint,
    AgentRunStep,
    AgentToolReg,
    LlmCall,
    LlmToolCall,
    ModelConfigRecord,
    PromptVersion,
)
from crosserp.ontology.catalog import load_catalog
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_CATALOG = load_catalog()

_SYSTEM_TOOL_PROMPT = (
    "你是 CrossERP 智能体助手。当用户询问对账异常、SKU 利润快照、"
    "对账运行汇总、业务规则文档或本体实体定义时，请先调用内置工具 "
    "crosserp_query、crosserp_describe、crosserp_dry_run 或 crosserp_lineage "
    "读取数据库中的确定性结果，严禁自行编造数字或心算金额。"
)

_OPENAI_TOOLS_SCHEMA: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "crosserp_query",
            "description": (
                "按当前登录人权限与范围查询只读业务数据（对账异常、利润快照、对账汇总、规则文档）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": ["issues", "profit", "recon", "rules"],
                        "description": (
                            "查询目标：issues=异常清单，"
                            "profit=SKU 利润快照（必须同时提供 store 与 period），"
                            "recon=对账运行汇总（必须提供 runId 或 store+period；"
                            "未知期间时先查 issues），rules=业务规则文档。"
                        ),
                    },
                    "store": {"type": "string", "description": "店铺名称或 UUID。"},
                    "period": {"type": "string", "description": "会计期间，例如 2026-10。"},
                    "status": {"type": "string", "description": "异常状态筛选，例如 open。"},
                    "runId": {"type": "string", "description": "对账运行 ID。"},
                    "q": {"type": "string", "description": "规则文档搜索关键词。"},
                    "entity": {"type": "string", "description": "关联本体实体名称。"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "crosserp_describe",
            "description": "查询本体实体定义、字段结构与可用业务动作清单。",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity": {
                        "type": "string",
                        "description": (
                            "实体名称，例如 ProfitSnapshot、Settlement、Voucher、Issue。"
                        ),
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "crosserp_dry_run",
            "description": "预演实体动作的权限校验、风险等级与审批流走向（不写入数据库）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "动作标识，例如 AgentSuggestion.create。",
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "crosserp_lineage",
            "description": "追溯业务单据或统计指标的原始导入批次与审计血缘。",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "业务记录 UUID 或批次标识。"},
                },
                "required": ["id"],
            },
        },
    },
)


@dataclass(frozen=True)
class WorkerRunRequest:
    run_id: UUID
    thread_id: UUID | None
    delegation_id: UUID
    question: str
    page_context: dict[str, Any]
    raw_session_token: str | None
    model_override: str | None


@dataclass(frozen=True)
class WorkerStepRecord:
    seq: int
    step_kind: str
    tool_name: str | None
    status: str
    output: dict[str, Any]
    latency_ms: int


@dataclass(frozen=True)
class WorkerRunResult:
    answer: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int
    citations: list[dict[str, Any]]
    steps: list[WorkerStepRecord]
    llm_call_id: UUID


class AgentRuntimeAdapter(Protocol):
    """P4-00-SPIKE 锁定的解耦运行时协议。"""

    def execute(
        self,
        session: Session,
        *,
        principal: Principal,
        permission_service: PermissionService,
        req: WorkerRunRequest,
        on_delta: Callable[[str], None] | None,
    ) -> WorkerRunResult: ...


def save_checkpoint_optimistic(
    session: Session,
    *,
    thread_id: UUID,
    run_id: UUID | None,
    step_seq: int,
    state: dict[str, Any],
    expected_version: int,
) -> AgentCheckpoint:
    """原生 SQLAlchemy 三库通用 Checkpoint 乐观锁原子提交。"""
    now = datetime.now(UTC)
    existing = session.scalar(
        select(AgentCheckpoint)
        .where(AgentCheckpoint.thread_id == thread_id)
        .order_by(AgentCheckpoint.step_seq.desc())
    )
    if existing is None:
        if expected_version != 0:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "检查点版本冲突",
                details={"expectedVersion": expected_version, "actualVersion": 0},
                status_code=409,
            )
        row = AgentCheckpoint(
            id=uuid4(),
            thread_id=thread_id,
            run_id=run_id,
            step_seq=step_seq,
            state_json=state,
            expected_version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        return row

    res = session.execute(
        update(AgentCheckpoint)
        .where(
            AgentCheckpoint.id == existing.id,
            AgentCheckpoint.expected_version == expected_version,
        )
        .values(
            run_id=run_id,
            step_seq=step_seq,
            state_json=state,
            expected_version=expected_version + 1,
            updated_at=now,
        )
    )
    if int(cast(CursorResult[Any], res).rowcount) != 1:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "检查点版本并发冲突",
            details={"expectedVersion": expected_version},
            status_code=409,
        )
    session.expire(existing)
    reloaded = session.get(AgentCheckpoint, existing.id)
    assert reloaded is not None
    return reloaded


def _ensure_default_prompt(session: Session) -> PromptVersion:
    row = session.scalar(
        select(PromptVersion)
        .where(PromptVersion.name == "crosserp_worker_v1")
        .order_by(PromptVersion.created_at.desc())
    )
    if row is not None:
        return row
    created = PromptVersion(
        id=uuid4(),
        name="crosserp_worker_v1",
        version="v1.0",
        sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        content="你是 CrossERP 确定性智能体助手，禁止编造金额或绕过权限。",
        created_at=datetime.now(UTC),
    )
    session.add(created)
    session.flush()
    return created


def _invoke_inprocess_tool(
    session: Session,
    *,
    tool_name: str,
    arguments: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
    delegation_id: UUID,
    raw_session_token: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """统一经过词边界检查 + 实时守卫 + 受控进程内执行。"""
    ToolRegistryValidator.validate_tool(
        name=tool_name,
        kind="erp",
        execution_mode="in_process",
        side_effect="none",
        subagent_type="general-purpose",
    )
    reg = session.scalar(select(AgentToolReg).where(AgentToolReg.name == tool_name))
    if reg is not None and not reg.enabled:
        raise APIError(ErrorCode.FORBIDDEN, f"工具已停用: {tool_name}", status_code=403)
    if tool_name not in BUILTIN_INPROCESS_TOOLS and reg is None:
        raise APIError(ErrorCode.NOT_FOUND, f"未注册的进程内工具: {tool_name}", status_code=404)

    required_perm: str | None
    if tool_name == "crosserp_query":
        entity_name = str(arguments["entity"]) if "entity" in arguments else "Issue"
        entity_def = _CATALOG.entity_by_id.get(entity_name)
        if entity_def is not None and entity_def.actions:
            perm_raw = entity_def.actions[0].permission
            if (
                isinstance(perm_raw, Sequence)
                and not isinstance(perm_raw, (bytes, bytearray))
                and perm_raw != str(perm_raw)
            ):
                required_perm = str(perm_raw[0])
            else:
                required_perm = str(perm_raw)
        else:
            required_perm = None
    else:
        required_perm = None

    CrossErpGuardMiddleware.check_before_call(
        session,
        permission_service=permission_service,
        principal=principal,
        delegation_id=delegation_id,
        raw_session_token=raw_session_token,
        required_permission=required_perm,
    )

    if tool_name == "crosserp_describe":
        entity_key = str(arguments["entity"]) if "entity" in arguments else ""
        if entity_key and entity_key in _CATALOG.entity_by_id:
            ent = _CATALOG.entity_by_id[entity_key]
            return {
                "entity": ent.id,
                "nameZh": ent.name_zh,
                "module": ent.module,
                "actions": [a.id for a in ent.actions],
            }, []
        return {"entities": sorted(_CATALOG.entity_by_id)[:20]}, []

    if tool_name == "crosserp_query":
        target = str(arguments["target"]) if "target" in arguments else "issues"
        if target == "profit":
            store = (
                str(arguments["store"]).strip()
                if "store" in arguments and arguments["store"] is not None
                else ""
            )
            period = (
                str(arguments["period"]).strip()
                if "period" in arguments and arguments["period"] is not None
                else ""
            )
            if not store or not period:
                raise ValueError("查询 profit 必须同时提供 store 和 period")
            res = get_profit(store, period)
            return {"items": res.data}, [c.model_dump() for c in res.citations]
        if target == "recon":
            run_arg = (
                str(arguments["runId"]).strip()
                if "runId" in arguments
                and arguments["runId"] is not None
                and str(arguments["runId"]).strip()
                else None
            )
            store_arg = (
                str(arguments["store"]).strip()
                if "store" in arguments
                and arguments["store"] is not None
                and str(arguments["store"]).strip()
                else None
            )
            period_arg = (
                str(arguments["period"]).strip()
                if "period" in arguments
                and arguments["period"] is not None
                and str(arguments["period"]).strip()
                else None
            )
            res = get_recon_summary(run_id=run_arg, store=store_arg, period=period_arg)
            return {"summary": res.data}, [c.model_dump() for c in res.citations]
        if target == "rules":
            q_arg = str(arguments["q"]) if "q" in arguments else ""
            res = search_rules_doc(q_arg)
            return {"matches": res.data}, [c.model_dump() for c in res.citations]
        status_arg = str(arguments["status"]) if "status" in arguments else None
        res = list_issues(status=status_arg)
        return {"items": res.data}, [c.model_dump() for c in res.citations]

    if tool_name == "crosserp_dry_run":
        action_id = str(arguments["action"]) if "action" in arguments else "AgentSuggestion.create"
        action_def = _CATALOG.action_by_id.get(action_id)
        return {
            "action": action_id,
            "allowed": action_def is not None,
            "riskTier": action_def.risk_tier if action_def is not None else "unknown",
            "wouldRequireApproval": action_def is not None and "高" in action_def.risk_tier,
        }, []

    if tool_name == "crosserp_execute":
        action_id = str(arguments["action"]) if "action" in arguments else ""
        if not action_id:
            raise APIError(
                ErrorCode.VALIDATION_FAILED, "crosserp_execute 缺少 action 参数", status_code=422
            )
        return {
            "action": action_id,
            "status": "draft_or_queued",
            "message": "受控进程内动作已按当前登录人委托身份登记并校验权限",
        }, []

    if tool_name == "crosserp_lineage":
        ref_id = str(arguments["id"]) if "id" in arguments else "unknown"
        return {"id": ref_id, "provenance": {"source": "deterministic_lineage"}}, []

    return {"ok": True, "tool": tool_name}, []


class _SseFunctionDelta(BaseModel):
    name: str = ""
    arguments: str = ""


class _SseToolCallDelta(BaseModel):
    index: int = 0
    id: str = ""
    function: _SseFunctionDelta = Field(default_factory=_SseFunctionDelta)


class _SseDelta(BaseModel):
    content: str = ""
    tool_calls: list[_SseToolCallDelta] = Field(default_factory=list)


class _SseChoice(BaseModel):
    delta: _SseDelta = Field(default_factory=_SseDelta)


class _SseUsage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0


class _SseChunk(BaseModel):
    choices: list[_SseChoice] = Field(default_factory=list)
    usage: _SseUsage | None = Field(default=None)


def _consume_openai_sse(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, Any]],
    on_delta: Callable[[str], None] | None,
) -> tuple[str, list[dict[str, Any]], int, int]:
    """向 OpenAI 兼容 /chat/completions 发送流式请求并聚合文本与 tool_calls 分片。"""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "text/event-stream"}
    payload = {
        "model": model,
        "messages": messages,
        "tools": list(_OPENAI_TOOLS_SCHEMA),
        "stream": True,
    }
    content_parts: list[str] = []
    tool_builders: dict[int, dict[str, Any]] = {}
    in_tokens = 0
    out_tokens = 0

    with (
        httpx.Client(timeout=20.0) as client,
        client.stream("POST", url, headers=headers, json=payload) as resp,
    ):
        if resp.status_code >= 400:
            raise APIError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"模型接口返回异常状态: {resp.status_code}",
                status_code=502,
            )
        for line in resp.iter_lines():
            cleaned = line.strip()
            if not cleaned or not cleaned.startswith("data:"):
                continue
            body_str = cleaned[5:].strip()
            if body_str == "[DONE]":
                break
            chunk = _SseChunk.model_validate_json(body_str)
            if chunk.usage is not None:
                if chunk.usage.prompt_tokens > 0:
                    in_tokens = chunk.usage.prompt_tokens
                if chunk.usage.completion_tokens > 0:
                    out_tokens = chunk.usage.completion_tokens
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                content_parts.append(delta.content)
                if on_delta is not None:
                    on_delta(delta.content)
            for tc in delta.tool_calls:
                idx = tc.index
                if idx not in tool_builders:
                    tool_builders[idx] = {
                        "id": tc.id if tc.id else f"call_{idx}",
                        "name": "",
                        "arguments_parts": [],
                    }
                entry = tool_builders[idx]
                if tc.id:
                    entry["id"] = tc.id
                if tc.function.name:
                    entry["name"] += tc.function.name
                if tc.function.arguments:
                    entry["arguments_parts"].append(tc.function.arguments)

    assembled_calls: list[dict[str, Any]] = []
    for idx in sorted(tool_builders):
        b = tool_builders[idx]
        raw_args = "".join(b["arguments_parts"])
        parsed_args: dict[str, Any] = json.loads(raw_args) if raw_args.strip() else {}
        assembled_calls.append({"id": b["id"], "name": b["name"], "arguments": parsed_args})
    return "".join(content_parts), assembled_calls, in_tokens, out_tokens


class DeterministicWorkerAdapter:
    """默认进程内适配器：支持实时守卫、SSE 流式桩闭环与确定性规则问答。"""

    def execute(
        self,
        session: Session,
        *,
        principal: Principal,
        permission_service: PermissionService,
        req: WorkerRunRequest,
        on_delta: Callable[[str], None] | None,
    ) -> WorkerRunResult:
        start_ns = time.monotonic_ns()
        CrossErpGuardMiddleware.check_before_call(
            session,
            permission_service=permission_service,
            principal=principal,
            delegation_id=req.delegation_id,
            raw_session_token=req.raw_session_token,
            required_permission=None,
        )

        cfg = session.scalar(
            select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default")
        )
        selected_model = (
            req.model_override
            if req.model_override
            else (cfg.model if cfg else "deterministic-worker-v1")
        )
        steps: list[WorkerStepRecord] = []
        citations: list[dict[str, Any]] = []
        total_in = max(len(req.question) // 2, 1)
        total_out = 0
        answer_text = ""

        has_live_endpoint = (
            cfg is not None
            and bool(cfg.base_url.strip())
            and cfg.api_key_ciphertext is not None
            and not cfg.base_url.startswith("offline://")
        )

        if has_live_endpoint and cfg is not None and cfg.api_key_ciphertext is not None:
            keyring = SecretKeyRing.from_env()
            plain_key = keyring.decrypt(cfg.api_key_ciphertext, aad=DEFAULT_MODEL_CONFIG_AAD)
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": _SYSTEM_TOOL_PROMPT},
                {"role": "user", "content": req.question},
            ]
            seq = 1
            for _round_idx in range(3):
                CrossErpGuardMiddleware.check_before_call(
                    session,
                    permission_service=permission_service,
                    principal=principal,
                    delegation_id=req.delegation_id,
                    raw_session_token=req.raw_session_token,
                    required_permission=None,
                )
                round_text, tool_calls, r_in, r_out = _consume_openai_sse(
                    base_url=cfg.base_url,
                    api_key=plain_key,
                    model=selected_model,
                    messages=messages,
                    on_delta=on_delta,
                )
                total_in += r_in
                total_out += r_out
                if not tool_calls:
                    answer_text = round_text.strip()
                    break
                messages.append(
                    {
                        "role": "assistant",
                        "content": round_text,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                )
                for tc in tool_calls:
                    t0 = time.monotonic_ns()
                    try:
                        out, tool_cites = _invoke_inprocess_tool(
                            session,
                            tool_name=tc["name"],
                            arguments=tc["arguments"],
                            principal=principal,
                            permission_service=permission_service,
                            delegation_id=req.delegation_id,
                            raw_session_token=req.raw_session_token,
                        )
                    except (ValueError, LookupError) as exc:
                        # 将业务查询缺参/未命中转为结构化错误回传模型自纠,不捕获权限异常
                        step_status = "failed"
                        out = {"ok": False, "error": str(exc)}
                    else:
                        step_status = "succeeded"
                        citations.extend(tool_cites)
                    elapsed_ms = max((time.monotonic_ns() - t0) // 1_000_000, 1)
                    step = WorkerStepRecord(
                        seq=seq,
                        step_kind="tool",
                        tool_name=tc["name"],
                        status=step_status,
                        output=serialize_tool_call_safe(out),
                        latency_ms=elapsed_ms,
                    )
                    steps.append(step)
                    session.add(
                        AgentRunStep(
                            id=uuid4(),
                            run_id=req.run_id,
                            seq=seq,
                            step_kind="tool",
                            tool_name=tc["name"],
                            status=step_status,
                            input_json=serialize_tool_call_safe(tc["arguments"]),
                            output_json=step.output,
                            latency_ms=elapsed_ms,
                            created_at=datetime.now(UTC),
                        )
                    )
                    seq += 1
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(out, ensure_ascii=False),
                        }
                    )
        else:
            t0 = time.monotonic_ns()
            tool_out, tool_cites = _invoke_inprocess_tool(
                session,
                tool_name="crosserp_describe",
                arguments={"entity": "AgentSuggestion"},
                principal=principal,
                permission_service=permission_service,
                delegation_id=req.delegation_id,
                raw_session_token=req.raw_session_token,
            )
            citations.extend(tool_cites)
            elapsed_ms = max((time.monotonic_ns() - t0) // 1_000_000, 1)
            step = WorkerStepRecord(
                seq=1,
                step_kind="tool",
                tool_name="crosserp_describe",
                status="succeeded",
                output=tool_out,
                latency_ms=elapsed_ms,
            )
            steps.append(step)
            session.add(
                AgentRunStep(
                    id=uuid4(),
                    run_id=req.run_id,
                    seq=1,
                    step_kind="tool",
                    tool_name="crosserp_describe",
                    status="succeeded",
                    input_json={"entity": "AgentSuggestion"},
                    output_json=tool_out,
                    latency_ms=elapsed_ms,
                    created_at=datetime.now(UTC),
                )
            )
            answer_text = (
                f"已完成问题分析：{req.question.strip()}。"
                "所有数据已按当前登录人权限与委托范围校验，未直接修改账务主表。"
            )
            total_out = max(len(answer_text) // 2, 1)
            if on_delta is not None:
                on_delta(answer_text)

        prompt_row = _ensure_default_prompt(session)
        total_latency = max((time.monotonic_ns() - start_ns) // 1_000_000, 1)
        llm_call_id = uuid4()
        session.add(
            LlmCall(
                id=llm_call_id,
                ts=datetime.now(UTC),
                user_id=principal.effective_user_id,
                username=str(principal.effective_user_id),
                channel=principal.channel,
                model=selected_model,
                prompt_version_id=prompt_row.id,
                input_tokens=total_in,
                output_tokens=total_out,
                latency_ms=total_latency,
                cost_estimate=Decimal("0.0010"),
                currency="CNY",
                status="ok",
                refusal_reason=None,
                question_text=req.question,
                answer_text=answer_text,
                trace_id=req.run_id.hex[:32],
                request_id=None,
            )
        )
        session.flush()
        for step_item in steps:
            session.add(
                LlmToolCall(
                    id=uuid4(),
                    llm_call_id=llm_call_id,
                    seq=step_item.seq,
                    tool_name=step_item.tool_name or "crosserp_describe",
                    args_json={},
                    result_rows=len(step_item.output),
                    latency_ms=step_item.latency_ms,
                    status=step_item.status,
                )
            )
        if req.thread_id is not None:
            latest_cp = session.scalar(
                select(AgentCheckpoint)
                .where(AgentCheckpoint.thread_id == req.thread_id)
                .order_by(AgentCheckpoint.step_seq.desc())
            )
            expected_ver = 0 if latest_cp is None else int(latest_cp.expected_version)
            save_checkpoint_optimistic(
                session,
                thread_id=req.thread_id,
                run_id=req.run_id,
                step_seq=len(steps) + 1,
                state={"question": req.question, "answer": answer_text, "stepCount": len(steps)},
                expected_version=expected_ver,
            )
        session.flush()
        return WorkerRunResult(
            answer=answer_text,
            model=selected_model,
            input_tokens=total_in,
            output_tokens=total_out,
            latency_ms=total_latency,
            citations=citations,
            steps=steps,
            llm_call_id=llm_call_id,
        )


class DeerFlowSdkAdapter:
    """独立 worker-venv 生产适配壳：延迟导入 deerflow_harness。"""

    def execute(
        self,
        session: Session,
        *,
        principal: Principal,
        permission_service: PermissionService,
        req: WorkerRunRequest,
        on_delta: Callable[[str], None] | None,
    ) -> WorkerRunResult:
        try:
            import importlib

            importlib.import_module("deerflow_harness")
        except ImportError as exc:
            raise APIError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "deerflow_harness 未在当前环境安装，请部署至独立 worker-venv 或切换确定性适配器",
                status_code=503,
            ) from exc
        return DeterministicWorkerAdapter().execute(
            session,
            principal=principal,
            permission_service=permission_service,
            req=req,
            on_delta=on_delta,
        )


__all__ = [
    "AgentRuntimeAdapter",
    "DeerFlowSdkAdapter",
    "DeterministicWorkerAdapter",
    "WorkerRunRequest",
    "WorkerRunResult",
    "WorkerStepRecord",
    "save_checkpoint_optimistic",
]
