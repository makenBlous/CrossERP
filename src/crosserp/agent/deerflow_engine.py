"""DeerFlow SDK 原生框架核心执行引擎：集成规划、子智能体、上下文压缩、连续性回查与上传文档解析。"""

# 统一业务提示词和框架错误说明沿用项目中文口径。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import httpx
from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
from deerflow.client import DeerFlowClient
from deerflow.config.app_config import AppConfig, set_app_config
from deerflow.config.paths import get_paths, make_safe_user_id
from deerflow.runtime.checkpointer import reset_checkpointer
from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.utils.host_paths import windows_incompatible_segment
from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langgraph.runtime import Runtime as LangGraphRuntime
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.agent.deerflow_tools import (
    ActiveDeerFlowRunBridge,
    CollectedToolStep,
    CrossErpGuardAbort,
    ToolInvoker,
    check_bridge_guard,
    parse_runtime_bridge,
    register_active_bridge,
    unregister_active_bridge,
)
from crosserp.agent.guard import ALLOWED_SUBAGENT_TYPES, is_allowed_subagent_type
from crosserp.api.errors import APIError, ErrorCode
from crosserp.config import load_settings
from crosserp.db.schema import (
    AgentDefinitionRecord,
    AgentThread,
    FileObject,
    ModelConfigRecord,
)
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_PLACEHOLDER_THREAD_TITLES: frozenset[str] = frozenset(
    {"", "新对话", "页面助手对话", "智能体对话", "未命名会话", "New Chat"}
)
_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_ENGINE_LOCK = threading.RLock()
_LAST_CHECKPOINT_CONN = cast(str | None, None)

_CROSSERP_LEAD_PROMPT_APPEND = "\n".join(
    [
        "你是 CrossERP 页面助理与智能业务助手，主要协助日常办公文员操作，"
        "严格继承当前登录人的权限与店铺/仓库范围。",
        "",
        "核心能力与框架工具协同规范：",
        "1. 业务查询与确定性原则：",
        "   - 使用 crosserp_query、crosserp_describe、crosserp_dry_run、crosserp_lineage "
        "获取真实业务数据与可用功能说明。",
        "   - 严禁心算或编造任何金额、数量、货号或订单号。",
        "   - 每次调用 crosserp_* 工具返回的 _citations 包含 ref: '[1]' 等来源引用；"
        "在回复中提及具体数值、商品、订单、异常或文件事实时，紧邻右侧标注 [1]、[2] 角标。",
        "2. 页面控制与全业务域执行：",
        "   - 遇到跳页、查看商品/订单详情或打开并预填表单需求，先查准数据再调 crosserp_ui。",
        "   - 你已具备商品（新增/修改/智能删除）、品牌（新增/修改/停用）、分类（新增/修改/停用）、"
        "仓库（新增/改仓管或名称）、库存预警确认、供应商（新增/修改）、采购单（新建/提交审批/申请取消）、"
        "关闭异常订单与客户档案维护等全套执行能力，请积极用 crosserp_execute 帮同事把事情办妥。",
        "   - 删除商品前不需要用户懂技术名词：直接调用 Sku.delete；系统会自动分辨——"
        "未发生业务的新品会彻底删除，已有订单或库存记录的老品会自动转为停用下架。",
        "   - 如用户说“顺手帮我下采购单”但未提数量或供应商时，"
        "先查询该商品关联的供应商与安全库存再决定或温和追问。",
        "3. 长任务规划（write_todos）与子智能体协作（task）：",
        "   - 遇到多步复杂批量任务时可按需调用一次 write_todos("
        "todos=[{'content': '...', 'status': 'in_progress'}]) "
        "列出清单；若参数校验失败切勿重复重试，直接继续调用业务工具完成操作。",
        "   - 遇到多条目核对、独立分治录入或避免污染主上下文的场景，积极调用 task 工具派发"
        " erp-data-entry、erp-recon-auditor 或 general-purpose 子智能体处理并汇总成果。",
        "4. 附件读取与压缩续跑：",
        "   - 若有新上传附件，调用 crosserp_upload_read（或 list_uploaded_files）分页读取并处理。",
        "   - 长程任务可用 task_note 记笔记；历史被压缩后仍可用 history_search / history_read "
        "回查原始详情。",
        "5. 给文员的白话表达铁律（严格遵守）：",
        "   - 绝对禁止在最终回复给用户的文字中写出任何英文动作代号、"
        "程序字段名、长串编号或计算机行话，"
        "包括但不限于：Sku.delete、Sku.create、PurchaseOrder.create、AgentSuggestion、"
        "active=true、status=inactive、内容哈希、SHA-256、UUID、JSON、DDL、本体实体、字段名或表名。",
        "   - 禁止在最终回复里夹带内部参数试错独白（如参数格式有误等），"
        "直接整理准确结论并温和回复即可。",
        "   - 一律用日常办公大白话清晰说明“已经替您做了什么”、“没删掉的老商品为什么转为停用下架”，"
        "以及末尾附上一两句可直接照着说给你的口语下一步建议。",
    ]
)

_AUTO_MODEL_ALIASES: frozenset[str] = frozenset({"", "auto", "default", "qwen3.8-flash"})
_PREFERRED_CHAT_MODELS: tuple[str, ...] = (
    "qwen3.6-flash",
    "qwen3.5-flash",
    "qwen-plus",
    "qwen-turbo",
)
_MODEL_PROBE_CACHE: dict[str, tuple[float, list[str]]] = {}


def _probe_remote_chat_models(base_url: str, api_key: str) -> list[str]:
    endpoint = base_url.strip().rstrip("/")
    now_ts = time.monotonic()
    cached = _MODEL_PROBE_CACHE.get(endpoint)
    if cached is not None and now_ts - cached[0] < 120.0:
        return cached[1]
    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    found: list[str] = []
    probe_error = ""
    try:
        with httpx.Client(timeout=3.0) as client:
            resp = client.request("GET", f"{endpoint}/models", headers=headers)
        if resp.status_code < 400:
            parsed = _ProbeModelsResp.model_validate_json(resp.text)
            for entry in parsed.data:
                mid = entry.id.strip()
                if mid and mid not in found:
                    found.append(mid)
    except (httpx.HTTPError, ValidationError, ValueError) as exc:
        probe_error = type(exc).__name__
    if probe_error:
        return []
    _MODEL_PROBE_CACHE[endpoint] = (now_ts, found)
    return found


def resolve_live_model_id(selected_model: str, base_url: str, api_key: str) -> str:
    """将 auto / default 或已知兼容网关挂起模型解析为实际高速可用的对话模型."""
    cleaned = selected_model.strip()
    if cleaned.casefold() not in _AUTO_MODEL_ALIASES:
        return cleaned
    if _is_loopback_endpoint(base_url) or base_url.strip().startswith("offline://"):
        return "qwen3.6-flash"
    available = _probe_remote_chat_models(base_url, api_key)
    for candidate in _PREFERRED_CHAT_MODELS:
        if candidate in available:
            return candidate
    for mid in available:
        if mid.casefold() not in _AUTO_MODEL_ALIASES:
            return mid
    return "qwen3.6-flash"


@dataclass(frozen=True)
class _DeerFlowUserHandle:
    """DeerFlow runtime user_context 适配器所需最小用户句柄。"""

    id: str


@dataclass(frozen=True)
class DeerFlowExecutionOutput:
    """DeerFlow 单轮图执行聚合输出。"""

    answer: str
    input_tokens: int
    output_tokens: int
    steps: list[CollectedToolStep]
    citations: list[dict[str, Any]]
    generated_title: str
    summary_text: str


class _AiChunkMeta(BaseModel):
    model_config = ConfigDict(extra="ignore")

    deerflow_error_fallback: bool = Field(default=False)
    error_detail: str | None = Field(default=None)


class _StreamAiTupleData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(default=None)
    content: Any = Field(default="")
    additional_kwargs: _AiChunkMeta = Field(default_factory=_AiChunkMeta)


class _StreamToolTupleData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None)
    content: Any = Field(default="")
    tool_call_id: str | None = Field(default=None)


class _StreamValuesData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str | None = Field(default=None)
    summary_text: str | None = Field(default=None)


class _UsageSummaryData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)


class _StreamEndData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    usage: _UsageSummaryData = Field(default_factory=_UsageSummaryData)


class _CustomSubagentSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    description: str
    system_prompt: str


class _UploadedIdsPageContext(BaseModel):
    model_config = ConfigDict(extra="ignore")

    uploadedFileIds: list[str] = Field(default_factory=list)


class _UploadedEntryModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    filename: str = Field(default="")


class _UploadRespModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    files: list[_UploadedEntryModel] = Field(default_factory=list)


class _ProbeModelEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(default="")


class _ProbeModelsResp(BaseModel):
    model_config = ConfigDict(extra="ignore")

    data: list[_ProbeModelEntry] = Field(default_factory=list)


class CrossErpDeerFlowGuardMiddleware(AgentMiddleware[AgentState]):
    """挂载到 DeerFlow Lead 图链路中的每步实时守卫中间件。"""

    def before_model(
        self,
        state: AgentState,
        runtime: LangGraphRuntime,
    ) -> dict[str, Any] | None:
        _ = state
        bridge, ctx = parse_runtime_bridge(cast(Any, runtime))
        check_bridge_guard(bridge, ctx)
        return None

    async def abefore_model(
        self,
        state: AgentState,
        runtime: LangGraphRuntime,
    ) -> dict[str, Any] | None:
        _ = state
        bridge, ctx = parse_runtime_bridge(cast(Any, runtime))
        check_bridge_guard(bridge, ctx)
        return None


def resolve_deerflow_home() -> Path:
    """解析受控 DeerFlow 运行时目录，避免写散落到仓库根目录。"""
    env_home = os.environ.get("CROSSERP_DEERFLOW_HOME")
    if env_home is not None and env_home.strip():
        home = Path(env_home.strip()).expanduser().resolve()
    else:
        settings = load_settings(file_storage_dir=None)
        home = (settings.file_storage_dir / "deerflow").resolve()
    home.mkdir(parents=True, exist_ok=True)
    empty_skills = home / "skills"
    empty_skills.mkdir(parents=True, exist_ok=True)
    return home


def cleanup_deerflow_runtime_storage() -> None:
    """在强制模拟数据重启时清空 DeerFlow 测试会话与 Checkpoint 缓存。"""
    reset_checkpointer()
    home = resolve_deerflow_home()
    cp_path = home / "checkpoints.db"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{cp_path}{suffix}")
        if candidate.is_file():
            candidate.unlink(missing_ok=True)
    for dir_name in ("threads", "users"):
        sub_dir = home / dir_name
        if sub_dir.is_dir():
            shutil.rmtree(sub_dir, ignore_errors=True)


def _resolve_int_env(name: str, default_value: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default_value
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default_value
    return min(maximum, max(minimum, parsed))


def _is_loopback_endpoint(base_url: str) -> bool:
    lowered = base_url.strip().casefold()
    return (
        lowered.startswith("http://127.0.0.1")
        or lowered.startswith("http://localhost")
        or lowered.startswith("https://127.0.0.1")
        or lowered.startswith("https://localhost")
    )


def _custom_subagent_slug(code: str) -> str | None:
    cleaned = _SLUG_RE.sub("-", code.strip().casefold()).strip("-")
    if cleaned:
        candidate = f"custom-{cleaned[:40]}"
        if is_allowed_subagent_type(candidate):
            return candidate
    return None


def _build_custom_subagents(
    session: Session,
) -> tuple[dict[str, dict[str, Any]], frozenset[str]]:
    custom_agents: dict[str, dict[str, Any]] = {
        "erp-data-entry": {
            "description": (
                "跨境电商数据录入与关联核对专员：适用于分批读取上传表格/文本、核对系统已有"
                "品牌/类目/供应商/SKU 关系，并通过 crosserp_execute 逐条建档或生成采购单草稿。"
            ),
            "system_prompt": (
                "你是 CrossERP 数据录入与关联核对子智能体。严格使用 crosserp_upload_read、"
                "crosserp_query、crosserp_dry_run、crosserp_execute 完成当前指派的数据条目处理；"
                "严禁编造金额或跳过已有档案校验，完成后用通俗易懂的中文汇报办理结果、"
                "商品名称/货号与异常条目，禁止输出代码字段名或长串内部 ID。"
            ),
            "tools": None,
            "disallowed_tools": ["task", "ask_clarification", "present_files"],
            "model": "inherit",
            "max_turns": 24,
            "timeout_seconds": 240,
        },
        "erp-recon-auditor": {
            "description": (
                "跨境电商财务对账与异常审计专员：适用于并行排查店铺结算差异、对账异常、"
                "异常订单与凭证审计血缘，返回精确指标与引用依据。"
            ),
            "system_prompt": (
                "你是 CrossERP 财务对账与异常审计专员。使用 crosserp_query 和 "
                "crosserp_lineage 深入核对结算单、对账异常、商品利润与订单异常情况，"
                "保留工具返回的确切金额与业务单号，用日常中文给出核查结论，不输出内部程序代号。"
            ),
            "tools": None,
            "disallowed_tools": ["task", "ask_clarification", "present_files"],
            "model": "inherit",
            "max_turns": 24,
            "timeout_seconds": 240,
        },
    }
    allowed_types = set(ALLOWED_SUBAGENT_TYPES)
    rows = list(
        session.scalars(
            select(AgentDefinitionRecord).where(AgentDefinitionRecord.enabled.is_(True))
        )
    )
    for row in rows:
        if not is_allowed_subagent_type(row.role_kind):
            continue
        slug = _custom_subagent_slug(row.code)
        if slug is None or slug in custom_agents:
            continue
        desc = row.description.strip() if row.description.strip() else f"专职助手 {row.name}"
        custom_agents[slug] = {
            "description": f"{row.name}：{desc}",
            "system_prompt": (
                f"你是 CrossERP 专职子智能体「{row.name}」（{desc}）。"
                "请使用可用的 crosserp_* 工具在当前委托权限内完成子任务，不要编造数据。"
            ),
            "tools": None,
            "disallowed_tools": ["task", "ask_clarification", "present_files"],
            "model": "inherit",
            "max_turns": 20,
            "timeout_seconds": 240,
        }
        allowed_types.add(slug)
    return custom_agents, frozenset(allowed_types)


def _stage_and_upload_files(
    client: DeerFlowClient,
    *,
    df_thread_id: str,
    files_to_stage: list[tuple[str, Path]],
) -> list[str]:
    """将 /api/v1/files 上传的物理文件按原文件名提交给 DeerFlow 原生 upload_files 解析。"""
    if not files_to_stage:
        return []
    uploaded_names: list[str] = []
    with tempfile.TemporaryDirectory(prefix="crosserp-df-upload-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        staged_paths: list[Path] = []
        used_names: set[str] = set()
        for raw_name, src_path in files_to_stage:
            if not src_path.is_file():
                continue
            safe_name = Path(raw_name).name
            if not safe_name or windows_incompatible_segment(safe_name):
                safe_name = src_path.name
            if safe_name in used_names:
                stem = Path(safe_name).stem
                suffix = Path(safe_name).suffix
                idx = 2
                while f"{stem}_{idx}{suffix}" in used_names:
                    idx += 1
                safe_name = f"{stem}_{idx}{suffix}"
            used_names.add(safe_name)
            dest = tmp_root / safe_name
            shutil.copy2(src_path, dest)
            staged_paths.append(dest)
        if staged_paths:
            resp = client.upload_files(df_thread_id, list(staged_paths))
            try:
                parsed_resp = _UploadRespModel.model_validate(resp)
            except ValidationError:
                parsed_resp = _UploadRespModel()
            for entry in parsed_resp.files:
                if entry.filename.strip():
                    uploaded_names.append(entry.filename.strip())
    return uploaded_names


def _extract_plain_text(content: Any) -> str:
    if type(content) is str:
        return content
    if type(content) is list:
        parts: list[str] = []
        for item in content:
            if type(item) is str:
                parts.append(item)
            elif type(item) is dict:
                txt = item.get("text")
                if type(txt) is str:
                    parts.append(txt)
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def execute_with_deerflow(
    session: Session,
    *,
    cfg: ModelConfigRecord,
    plain_key: str,
    selected_model: str,
    principal: Principal,
    permission_service: PermissionService,
    run_id: UUID,
    thread_id: UUID | None,
    delegation_id: UUID,
    raw_session_token: str | None,
    question: str,
    page_context: dict[str, Any],
    release_lock_before_http: bool,
    tool_invoker: ToolInvoker,
    on_delta: Callable[[str], None] | None,
) -> DeerFlowExecutionOutput:
    """使用真实 DeerFlowClient 执行带计划、子智能体、压缩与附件解析的完整智能体循环。"""
    global _LAST_CHECKPOINT_CONN

    df_home = resolve_deerflow_home()
    checkpoint_db = df_home / "checkpoints.db"
    checkpoint_str = str(checkpoint_db)

    thread_title = ""
    if thread_id is not None:
        thread_row = session.get(AgentThread, thread_id)
        if thread_row is not None:
            thread_title = thread_row.title.strip()

    custom_agents, allowed_subagent_types = _build_custom_subagents(session)

    files_to_stage: list[tuple[str, Path]] = []
    try:
        parsed_page = _UploadedIdsPageContext.model_validate(page_context)
    except ValidationError:
        parsed_page = _UploadedIdsPageContext()
    if parsed_page.uploadedFileIds and principal.effective_user_id is not None:
        for raw_fid in parsed_page.uploadedFileIds[:10]:
            try:
                fid = UUID(raw_fid.strip())
            except ValueError:
                continue
            file_row = session.get(FileObject, fid)
            if file_row is not None and file_row.uploaded_by == principal.effective_user_id:
                files_to_stage.append((file_row.filename, Path(file_row.storage_path)))

    temp_val = float(Decimal(cfg.temperature_text)) if cfg.temperature_text is not None else None
    max_tok_val = cfg.max_tokens
    effective_model = resolve_live_model_id(selected_model, cfg.base_url, plain_key)

    # 在进入长耗时 LLM 推理前释放数据库事务锁, 避免 SQLite 并发写入阻塞.
    if release_lock_before_http and session.in_transaction():
        session.commit()

    df_thread_id = str(thread_id) if thread_id is not None else f"run-{run_id}"
    is_loopback = _is_loopback_endpoint(cfg.base_url)
    should_auto_title = (
        thread_id is not None and thread_title in _PLACEHOLDER_THREAD_TITLES and not is_loopback
    )
    trigger_messages = _resolve_int_env(
        "CROSSERP_AGENT_SUMMARY_TRIGGER_MESSAGES", 32, minimum=4, maximum=200
    )
    keep_messages = _resolve_int_env(
        "CROSSERP_AGENT_SUMMARY_KEEP_MESSAGES", 12, minimum=2, maximum=100
    )

    model_entry: dict[str, Any] = {
        "name": effective_model,
        "display_name": effective_model,
        "use": "langchain_openai:ChatOpenAI",
        "model": effective_model,
        "base_url": cfg.base_url.rstrip("/"),
        "api_key": plain_key,
        "context_window": 64000,
        "stream_usage": True,
        "timeout": 45.0,
        "max_retries": 1,
    }
    if temp_val is not None:
        model_entry["temperature"] = temp_val
    if max_tok_val is not None:
        model_entry["max_tokens"] = max_tok_val

    tools_entries = [
        {
            "name": "crosserp_query",
            "group": "erp",
            "use": "crosserp.agent.deerflow_tools:crosserp_query_tool",
        },
        {
            "name": "crosserp_ui",
            "group": "erp",
            "use": "crosserp.agent.deerflow_tools:crosserp_ui_tool",
        },
        {
            "name": "crosserp_execute",
            "group": "erp",
            "use": "crosserp.agent.deerflow_tools:crosserp_execute_tool",
        },
        {
            "name": "crosserp_describe",
            "group": "erp",
            "use": "crosserp.agent.deerflow_tools:crosserp_describe_tool",
        },
        {
            "name": "crosserp_dry_run",
            "group": "erp",
            "use": "crosserp.agent.deerflow_tools:crosserp_dry_run_tool",
        },
        {
            "name": "crosserp_lineage",
            "group": "erp",
            "use": "crosserp.agent.deerflow_tools:crosserp_lineage_tool",
        },
        {
            "name": "crosserp_upload_read",
            "group": "erp",
            "use": "crosserp.agent.deerflow_tools:crosserp_upload_read_tool",
        },
    ]

    app_cfg_payload: dict[str, Any] = {
        "lead_prompt_overlay": {"append": _CROSSERP_LEAD_PROMPT_APPEND},
        "models": [model_entry],
        "sandbox": {
            "use": "deerflow.sandbox.local:LocalSandboxProvider",
            "allow_host_bash": False,
        },
        "tools": tools_entries,
        "tool_groups": [{"name": "erp"}],
        "skills": {
            "path": str(df_home / "skills"),
            "deferred_discovery": False,
        },
        "summarization": {
            "enabled": True,
            "model_name": effective_model,
            "trigger": [
                {"type": "fraction", "value": 0.75},
                {"type": "tokens", "value": 24000},
                {"type": "messages", "value": trigger_messages},
            ],
            "keep": {"type": "messages", "value": keep_messages},
            "trim_tokens_to_summarize": 4000,
        },
        "task_continuity": {"enabled": True},
        "title": {"enabled": should_auto_title, "max_chars": 40},
        "memory": {"enabled": False, "injection_enabled": False},
        "loop_detection": {"enabled": True},
        "token_usage": {"enabled": True},
        "skill_evolution": {"enabled": False},
        "checkpointer": {"type": "sqlite", "connection_string": checkpoint_str},
        "subagent_runtime": {"max_running": 3},
        "subagents": {
            "timeout_seconds": 300,
            "max_turns": 24,
            "max_total_per_run": 16,
            "custom_agents": custom_agents,
        },
    }

    with _ENGINE_LOCK:
        os.environ["DEER_FLOW_HOME"] = str(df_home)
        if checkpoint_str != _LAST_CHECKPOINT_CONN:
            reset_checkpointer()
            _LAST_CHECKPOINT_CONN = checkpoint_str
        app_cfg = AppConfig.model_validate(app_cfg_payload)
        AppConfig._apply_singleton_configs(app_cfg, {})
        set_app_config(app_cfg)
        client = DeerFlowClient(
            model_name=effective_model,
            thinking_enabled=False,
            subagent_enabled=True,
            plan_mode=True,
            middlewares=[CrossErpDeerFlowGuardMiddleware()],
        )

    df_user_id = make_safe_user_id(
        str(principal.effective_user_id) if principal.effective_user_id is not None else "system"
    )
    user_tok = set_current_user(_DeerFlowUserHandle(id=df_user_id))
    try:
        uploaded_names = _stage_and_upload_files(
            client,
            df_thread_id=df_thread_id,
            files_to_stage=files_to_stage,
        )
    finally:
        reset_current_user(user_tok)
    uploads_dir = Path(get_paths().sandbox_uploads_dir(df_thread_id, user_id=df_user_id))
    uploads_dir.mkdir(parents=True, exist_ok=True)

    engine = session.get_bind()
    bridge = ActiveDeerFlowRunBridge(
        run_id=run_id,
        thread_id=thread_id,
        deerflow_thread_id=df_thread_id,
        uploads_dir=uploads_dir,
        engine=engine,
        outer_session=session,
        owner_thread_ident=threading.get_ident(),
        release_lock_before_http=release_lock_before_http,
        principal=principal,
        permission_service=permission_service,
        delegation_id=delegation_id,
        raw_session_token=raw_session_token,
        tool_invoker=tool_invoker,
        allowed_subagent_types=allowed_subagent_types,
    )
    register_active_bridge(bridge)

    raw_route = page_context.get("route")
    raw_page = page_context.get("pageName")
    ctx_route = str(raw_route) if raw_route is not None else ""
    ctx_page = str(raw_page) if raw_page is not None else ""
    prompt_parts = [question.strip()]
    if ctx_route or ctx_page:
        prompt_parts.append(f"（当前浏览页面：{ctx_page} {ctx_route}）")
    if uploaded_names:
        file_list = "、".join(uploaded_names)
        prompt_parts.append(
            f"（本轮已上传附件：{file_list}；请调用 crosserp_upload_read 分页读取并处理。）"
        )
    user_prompt = "\n\n".join(prompt_parts)

    authz_attrs: dict[str, Any] = {
        "crosserp_run_id": str(run_id),
        "crosserp_delegation_id": str(delegation_id),
    }

    ai_chunks_by_id: dict[str, list[str]] = {}
    ai_msg_order: list[str] = []
    clarification_chunks: list[str] = []
    last_streamed_msg_id = ""
    delta_emitted_any = False
    latest_summary = ""
    latest_title = ""
    total_in = 0
    total_out = 0
    framework_tools_seen: set[str] = set()

    try:
        for event in client.stream(
            user_prompt,
            thread_id=df_thread_id,
            user_id=df_user_id,
            authz_attributes=authz_attrs,
            recursion_limit=240,
        ):
            with bridge.lock:
                if bridge.abort_error is not None:
                    raise bridge.abort_error

            if event.type == "messages-tuple":
                msg_type = str(event.data.get("type"))
                if msg_type == "ai":
                    parsed_ai = _StreamAiTupleData.model_validate(event.data)
                    if parsed_ai.additional_kwargs.deerflow_error_fallback:
                        detail = parsed_ai.additional_kwargs.error_detail
                        err_msg = (
                            detail
                            if detail is not None and detail.strip()
                            else _extract_plain_text(parsed_ai.content).strip()
                        )
                        raise APIError(
                            ErrorCode.UPSTREAM_UNAVAILABLE,
                            err_msg if err_msg else "模型推理返回异常兜底消息",
                            status_code=502,
                        )
                    piece = _extract_plain_text(parsed_ai.content)
                    if piece:
                        msg_key = (
                            parsed_ai.id
                            if parsed_ai.id is not None and parsed_ai.id.strip()
                            else "default"
                        )
                        if msg_key not in ai_chunks_by_id:
                            ai_chunks_by_id[msg_key] = []
                            ai_msg_order.append(msg_key)
                        ai_chunks_by_id[msg_key].append(piece)
                        if on_delta is not None:
                            if (
                                delta_emitted_any
                                and last_streamed_msg_id
                                and last_streamed_msg_id != msg_key
                            ):
                                on_delta("\n\n")
                            on_delta(piece)
                            delta_emitted_any = True
                            last_streamed_msg_id = msg_key
                elif msg_type == "tool":
                    parsed_tool = _StreamToolTupleData.model_validate(event.data)
                    t_name = parsed_tool.name if parsed_tool.name is not None else ""
                    call_key = (
                        f"{t_name}:{parsed_tool.tool_call_id}"
                        if parsed_tool.tool_call_id is not None
                        else f"{t_name}:{time.monotonic_ns()}"
                    )
                    if (
                        t_name
                        and not t_name.startswith("crosserp_")
                        and call_key not in framework_tools_seen
                    ):
                        framework_tools_seen.add(call_key)
                        full_tool_text = _extract_plain_text(parsed_tool.content)
                        if t_name == "ask_clarification" and full_tool_text.strip():
                            localized_clarify = full_tool_text.strip().replace(
                                "Please reply with a value for each field.",
                                "请直接回复补充以上信息，我马上继续为您办理。",
                            )
                            clarification_chunks.append(localized_clarify)
                        if t_name == "write_todos":
                            preview = "已梳理分步办理清单"
                        elif t_name == "ask_clarification":
                            preview = (
                                clarification_chunks[-1][:600]
                                if clarification_chunks
                                else "向您确认操作细节"
                            )
                        else:
                            preview = full_tool_text[:600]
                        bridge.append_framework_step(
                            tool_name=t_name,
                            status="succeeded",
                            input_json={},
                            output_json={"ok": True, "message": preview},
                            latency_ms=1,
                        )
            elif event.type == "values":
                parsed_val = _StreamValuesData.model_validate(event.data)
                if parsed_val.summary_text is not None and parsed_val.summary_text.strip():
                    latest_summary = parsed_val.summary_text.strip()
                if parsed_val.title is not None and parsed_val.title.strip():
                    latest_title = parsed_val.title.strip()
            elif event.type == "end":
                parsed_end = _StreamEndData.model_validate(event.data)
                total_in = int(parsed_end.usage.input_tokens)
                total_out = int(parsed_end.usage.output_tokens)
    except CrossErpGuardAbort as abort:
        raise abort.api_error from abort
    finally:
        unregister_active_bridge(run_id)

    with bridge.lock:
        if bridge.abort_error is not None:
            raise bridge.abort_error
        collected_steps = list(bridge.steps)
        collected_citations = list(bridge.citations)

    final_text = ""
    if ai_msg_order:
        last_key = ai_msg_order[-1]
        final_text = "".join(ai_chunks_by_id[last_key]).strip()
    if not final_text:
        combined = ["".join(ai_chunks_by_id[k]).strip() for k in ai_msg_order]
        final_text = "\n\n".join(part for part in combined if part).strip()
    if not final_text and clarification_chunks:
        final_text = "\n\n".join(clarification_chunks).strip()
        if final_text and not delta_emitted_any and on_delta is not None:
            on_delta(final_text)

    if total_in <= 0:
        total_in = max(len(question) // 2, 1)
    if total_out <= 0:
        total_out = max(len(final_text) // 2, 1)

    return DeerFlowExecutionOutput(
        answer=final_text,
        input_tokens=total_in,
        output_tokens=total_out,
        steps=collected_steps,
        citations=collected_citations,
        generated_title=latest_title if should_auto_title else "",
        summary_text=latest_summary,
    )


__all__ = [
    "CrossErpDeerFlowGuardMiddleware",
    "DeerFlowExecutionOutput",
    "ToolErrorHandlingMiddleware",
    "cleanup_deerflow_runtime_storage",
    "execute_with_deerflow",
    "resolve_deerflow_home",
]
