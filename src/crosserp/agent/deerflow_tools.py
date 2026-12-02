"""DeerFlow 原生 LangChain StructuredTool 适配层与线程安全运行桥接器。"""

# 统一错误消息和工具描述沿用项目中文口径。
# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

from deerflow.tools.types import Runtime
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphBubbleUp
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from crosserp.agent.erp_queries import read_uploaded_thread_file
from crosserp.agent.guard import CrossErpGuardMiddleware, serialize_tool_call_safe
from crosserp.api.errors import APIError, ErrorCode
from crosserp.db.schema import AgentRunStep
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_FATAL_GUARD_ERROR_CODES: frozenset[ErrorCode] = frozenset(
    {
        ErrorCode.AI_MODE_OFF,
        ErrorCode.DELEGATION_INVALID,
        ErrorCode.PERMISSIONS_CHANGED,
        ErrorCode.SESSION_EXPIRED,
        ErrorCode.DELEGATION_SCOPE_EXCEEDED,
        ErrorCode.AUTH_REQUIRED,
    }
)


class CrossErpGuardAbort(GraphBubbleUp):
    """实时守卫触发立即终止整张 LangGraph 执行图的中断信号（穿透工具异常包装）。"""

    def __init__(self, api_error: APIError) -> None:
        super().__init__(str(api_error))
        self.api_error = api_error


class _AuthzAttrContext(BaseModel):
    model_config = ConfigDict(extra="ignore")

    crosserp_run_id: str | None = Field(default=None)
    crosserp_delegation_id: str | None = Field(default=None)


class _RuntimeCtxModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    run_id: str | None = Field(default=None)
    is_subagent: bool = Field(default=False)
    agent_id: str | None = Field(default=None)
    agent_name: str | None = Field(default=None)
    subagent_type: str | None = Field(default=None)
    authz_attributes: _AuthzAttrContext = Field(default_factory=_AuthzAttrContext)


@dataclass(frozen=True)
class CollectedToolStep:
    """进程内记录的单步工具调用与输入/输出快照。"""

    seq: int
    step_kind: str
    tool_name: str
    status: str
    input_json: dict[str, Any]
    output_json: dict[str, Any]
    latency_ms: int


ToolInvoker = Callable[..., tuple[dict[str, Any], list[dict[str, Any]]]]


@dataclass
class ActiveDeerFlowRunBridge:
    """单次 AgentRun 与 DeerFlow 图执行之间的线程安全状态桥接器。"""

    run_id: UUID
    thread_id: UUID | None
    deerflow_thread_id: str
    uploads_dir: Path
    engine: Engine | Connection
    outer_session: Session
    owner_thread_ident: int
    release_lock_before_http: bool
    principal: Principal
    permission_service: PermissionService
    delegation_id: UUID
    raw_session_token: str | None
    tool_invoker: ToolInvoker
    allowed_subagent_types: frozenset[str]
    lock: threading.RLock = field(default_factory=threading.RLock)
    steps: list[CollectedToolStep] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    citation_index_map: dict[tuple[str, str, str], int] = field(default_factory=dict)
    next_seq: int = 1
    abort_error: APIError | None = field(default=None)

    def allocate_seq(self) -> int:
        with self.lock:
            seq = self.next_seq
            self.next_seq += 1
            return seq

    def append_framework_step(
        self,
        *,
        tool_name: str,
        status: str,
        input_json: dict[str, Any],
        output_json: dict[str, Any],
        latency_ms: int,
    ) -> None:
        with self.lock:
            seq = self.next_seq
            self.next_seq += 1
            self.steps.append(
                CollectedToolStep(
                    seq=seq,
                    step_kind="tool",
                    tool_name=tool_name,
                    status=status,
                    input_json=serialize_tool_call_safe(input_json),
                    output_json=serialize_tool_call_safe(output_json),
                    latency_ms=max(latency_ms, 1),
                )
            )


_ACTIVE_BRIDGES_LOCK = threading.RLock()
_ACTIVE_BRIDGES: dict[str, ActiveDeerFlowRunBridge] = {}


def register_active_bridge(bridge: ActiveDeerFlowRunBridge) -> None:
    with _ACTIVE_BRIDGES_LOCK:
        _ACTIVE_BRIDGES[str(bridge.run_id)] = bridge


def unregister_active_bridge(run_id: UUID) -> None:
    with _ACTIVE_BRIDGES_LOCK:
        _ACTIVE_BRIDGES.pop(str(run_id), None)


def get_active_bridge(run_id: str) -> ActiveDeerFlowRunBridge | None:
    with _ACTIVE_BRIDGES_LOCK:
        return _ACTIVE_BRIDGES.get(run_id)


def parse_runtime_bridge(
    runtime: Runtime | None,
) -> tuple[ActiveDeerFlowRunBridge, _RuntimeCtxModel]:
    """从 DeerFlow Runtime.context 提取活跃 run 桥接器与子智能体身份上下文。"""
    raw_ctx = runtime.context if runtime is not None else None
    try:
        parsed_ctx = (
            _RuntimeCtxModel.model_validate(raw_ctx) if raw_ctx is not None else _RuntimeCtxModel()
        )
    except ValidationError:
        parsed_ctx = _RuntimeCtxModel()

    run_key = parsed_ctx.authz_attributes.crosserp_run_id
    if run_key is None:
        run_key = parsed_ctx.run_id
    if run_key is None or not run_key.strip():
        raise CrossErpGuardAbort(
            APIError(ErrorCode.DELEGATION_INVALID, "缺少运行时委托上下文 run_id", status_code=401)
        )
    bridge = get_active_bridge(run_key.strip())
    if bridge is None:
        raise CrossErpGuardAbort(
            APIError(ErrorCode.DELEGATION_INVALID, "运行上下文已过期或未注册", status_code=401)
        )
    with bridge.lock:
        if bridge.abort_error is not None:
            raise CrossErpGuardAbort(bridge.abort_error)
    return bridge, parsed_ctx


def check_bridge_guard(bridge: ActiveDeerFlowRunBridge, ctx: _RuntimeCtxModel) -> None:
    """零缓存实时回查数据库验证 AI 开关、用户会话、权限版本与委托状态。"""
    exec_principal = _effective_principal(bridge, ctx)
    use_isolated_session = (
        bridge.release_lock_before_http or threading.get_ident() != bridge.owner_thread_ident
    )
    try:
        if use_isolated_session:
            with Session(bridge.engine) as guard_session, guard_session.begin():
                CrossErpGuardMiddleware.check_before_call(
                    guard_session,
                    permission_service=bridge.permission_service,
                    principal=exec_principal,
                    delegation_id=bridge.delegation_id,
                    raw_session_token=bridge.raw_session_token,
                    required_permission=None,
                )
        else:
            CrossErpGuardMiddleware.check_before_call(
                bridge.outer_session,
                permission_service=bridge.permission_service,
                principal=exec_principal,
                delegation_id=bridge.delegation_id,
                raw_session_token=bridge.raw_session_token,
                required_permission=None,
            )
    except APIError as exc:
        if exc.code in _FATAL_GUARD_ERROR_CODES:
            with bridge.lock:
                bridge.abort_error = exc
            raise CrossErpGuardAbort(exc) from exc
        raise


def _effective_principal(bridge: ActiveDeerFlowRunBridge, ctx: _RuntimeCtxModel) -> Principal:
    if not ctx.is_subagent:
        return bridge.principal
    sub_type = "general-purpose"
    if ctx.subagent_type is not None and ctx.subagent_type.strip():
        sub_type = ctx.subagent_type.strip()
    elif ctx.agent_id is not None and ctx.agent_id.strip() in bridge.allowed_subagent_types:
        sub_type = ctx.agent_id.strip()
    elif ctx.agent_name is not None and ctx.agent_name.strip() in bridge.allowed_subagent_types:
        sub_type = ctx.agent_name.strip()
    parent_perms = bridge.permission_service.current_permissions(bridge.principal)
    if ctx.agent_id is not None and ctx.agent_id.strip():
        sub_id = ctx.agent_id.strip()
    elif ctx.agent_name is not None and ctx.agent_name.strip():
        sub_id = ctx.agent_name.strip()
    else:
        sub_id = sub_type
    return CrossErpGuardMiddleware.narrow_subagent_principal(
        bridge.principal,
        parent_permissions=parent_perms,
        requested_scopes=(),
        requested_autonomy="L3",
        parent_max_autonomy="L3",
        subagent_id=sub_id,
        subagent_type=sub_type,
    )


def _persist_step_if_needed(
    session: Session,
    *,
    run_id: UUID,
    step: CollectedToolStep,
) -> None:
    session.add(
        AgentRunStep(
            id=uuid4(),
            run_id=run_id,
            seq=step.seq,
            step_kind=step.step_kind,
            tool_name=step.tool_name,
            status=step.status,
            input_json=step.input_json,
            output_json=step.output_json,
            latency_ms=step.latency_ms,
            created_at=datetime.now(UTC),
        )
    )


def _execute_bridged_tool(
    runtime: Runtime | None,
    *,
    tool_name: str,
    arguments: dict[str, Any],
) -> str:
    bridge, ctx = parse_runtime_bridge(runtime)
    exec_principal = _effective_principal(bridge, ctx)
    use_isolated_session = (
        bridge.release_lock_before_http or threading.get_ident() != bridge.owner_thread_ident
    )
    t0 = time.monotonic_ns()
    out_payload = cast(dict[str, Any], {})
    tool_cites = cast(list[dict[str, Any]], [])
    step_status = "succeeded"

    try:
        if tool_name == "crosserp_upload_read":
            if use_isolated_session:
                with Session(bridge.engine) as tool_session, tool_session.begin():
                    CrossErpGuardMiddleware.check_before_call(
                        tool_session,
                        permission_service=bridge.permission_service,
                        principal=exec_principal,
                        delegation_id=bridge.delegation_id,
                        raw_session_token=bridge.raw_session_token,
                        required_permission="system:read",
                    )
            else:
                CrossErpGuardMiddleware.check_before_call(
                    bridge.outer_session,
                    permission_service=bridge.permission_service,
                    principal=exec_principal,
                    delegation_id=bridge.delegation_id,
                    raw_session_token=bridge.raw_session_token,
                    required_permission="system:read",
                )
            out_payload, tool_cites = read_uploaded_thread_file(bridge.uploads_dir, arguments)
        elif use_isolated_session:
            with Session(bridge.engine) as tool_session, tool_session.begin():
                out_payload, tool_cites = bridge.tool_invoker(
                    tool_session,
                    tool_name=tool_name,
                    arguments=arguments,
                    principal=exec_principal,
                    permission_service=bridge.permission_service,
                    delegation_id=bridge.delegation_id,
                    run_id=bridge.run_id,
                    raw_session_token=bridge.raw_session_token,
                )
        else:
            out_payload, tool_cites = bridge.tool_invoker(
                bridge.outer_session,
                tool_name=tool_name,
                arguments=arguments,
                principal=exec_principal,
                permission_service=bridge.permission_service,
                delegation_id=bridge.delegation_id,
                run_id=bridge.run_id,
                raw_session_token=bridge.raw_session_token,
            )
    except APIError as exc:
        if exc.code in _FATAL_GUARD_ERROR_CODES:
            with bridge.lock:
                bridge.abort_error = exc
            raise CrossErpGuardAbort(exc) from exc
        step_status = "failed"
        out_payload = {
            "ok": False,
            "code": exc.code.value,
            "error": str(exc),
        }
        tool_cites = []
    except (ValueError, LookupError) as exc:
        step_status = "failed"
        out_payload = {"ok": False, "error": str(exc)}
        tool_cites = []

    elapsed_ms = max((time.monotonic_ns() - t0) // 1_000_000, 1)
    step_cite_refs: list[dict[str, Any]] = []
    with bridge.lock:
        for c_item in tool_cites:
            c_key = (
                str(c_item["table"]),
                str(c_item["id"]),
                str(c_item["field"]),
            )
            if c_key not in bridge.citation_index_map:
                next_idx = len(bridge.citations) + 1
                bridge.citation_index_map[c_key] = next_idx
                bridge.citations.append({**c_item, "index": next_idx})
            c_idx = bridge.citation_index_map[c_key]
            c_label = c_item.get("label")
            step_cite_refs.append(
                {
                    "ref": f"[{c_idx}]",
                    "label": str(c_label) if c_label is not None else str(c_item["id"]),
                    "value": str(c_item["value"]),
                }
            )
        seq = bridge.next_seq
        bridge.next_seq += 1
        step = CollectedToolStep(
            seq=seq,
            step_kind="tool",
            tool_name=tool_name,
            status=step_status,
            input_json=serialize_tool_call_safe(arguments),
            output_json=serialize_tool_call_safe(out_payload),
            latency_ms=elapsed_ms,
        )
        bridge.steps.append(step)
        if not use_isolated_session:
            _persist_step_if_needed(bridge.outer_session, run_id=bridge.run_id, step=step)

    llm_payload = dict(out_payload)
    if step_cite_refs:
        llm_payload["_citations"] = step_cite_refs[:15]
    return json.dumps(llm_payload, ensure_ascii=False)


class _CrossErpQueryInput(BaseModel):
    target: str = Field(
        description=(
            "查询目标：overview=全局概览，stores=店铺，issues=对账异常，order_exceptions=异常订单，"
            "recon=对账运行，profit=利润快照(支持sku筛选)，orders=订单与异常订单，"
            "settlements=结算单，vouchers=凭证，approvals=审批，catalog=商品SKU/品牌/类目，"
            "inventory=仓库库存预警，procurement=采购，crm=客户与联系人，kb=知识库，rules=规则文档。"
        )
    )
    store: str | None = Field(default=None, description="店铺名称或 UUID。")
    period: str | None = Field(default=None, description="会计期间，例如 2026-10。")
    comparePeriod: str | None = Field(default=None, description="利润对比目标期间。")
    status: str | None = Field(default=None, description="状态筛选，如 open/pending。")
    kind: str | None = Field(default=None, description="异常原因码或单据类型。")
    runId: str | None = Field(default=None, description="对账运行 ID。")
    orderNo: str | None = Field(default=None, description="平台订单号筛选。")
    sku: str | None = Field(default=None, description="内部/平台 SKU 或商品关键词。")
    id: str | None = Field(default=None, description="单据 UUID 或外部单号。")
    q: str | None = Field(default=None, description="搜索关键词。")
    limit: int | None = Field(default=None, description="返回条数上限（1–100）。")
    entity: str | None = Field(default=None, description="关联本体实体名称。")


def _run_crosserp_query(runtime: Runtime, **kwargs: Any) -> str:
    """按当前登录人权限与范围查询 CrossERP 全业务域只读数据。"""
    return _execute_bridged_tool(runtime, tool_name="crosserp_query", arguments=dict(kwargs))


class _CrossErpUiInput(BaseModel):
    command: str = Field(
        description="navigate=跳转目标页面/详情/筛选；open_form=打开新建表单抽屉并预填字段。"
    )
    target: str | None = Field(
        default=None,
        description=(
            "navigate 目标：sku_detail、sku_profit、order_detail、order_exceptions、orders、"
            "finance_issues、sku_list、inventory、inventory_alerts、warehouses、"
            "purchase_orders、suppliers、vouchers、approvals、brands、categories、ads、crm、kb、dashboard。"
        ),
    )
    keyword: str | None = Field(
        default=None, description="定位与筛选关键词（商品名、SKU编码、订单号、异常单号）。"
    )
    recordId: str | None = Field(default=None, description="精确实体 UUID（可选）。")
    formTarget: str | None = Field(
        default=None, description="open_form 的表单目标：sku、brand、supplier、warehouse。"
    )
    fields: dict[str, Any] | None = Field(
        default=None,
        description=(
            "open_form 预填字段对象，如 internalSku/title/titleEn/brandName/categoryName/name。"
        ),
    )


def _run_crosserp_ui(runtime: Runtime, **kwargs: Any) -> str:
    """页面助理前端控制工具：自动跳转至目标详情/筛选列表，或打开新建抽屉并预填表单字段。"""
    return _execute_bridged_tool(runtime, tool_name="crosserp_ui", arguments=dict(kwargs))


class _CrossErpExecuteInput(BaseModel):
    action: str = Field(
        description=(
            "动作标识，例如 Sku.create、Sku.update、Sku.delete、Brand.create、"
            "Brand.update、Brand.delete、Category.create、Category.update、"
            "Category.delete、Warehouse.create、Warehouse.update、InventoryAlert.ack、"
            "Supplier.create、Supplier.update、PurchaseOrder.create、PurchaseOrder.submit、"
            "PurchaseOrder.cancel、OrderException.resolve、CrmCustomer.create、"
            "CrmCustomer.update、CrmCustomer.delete、AgentSuggestion.create。"
        )
    )
    internalSku: str | None = Field(
        default=None, description="内部 SKU 编码（支持关键词模糊定位）。"
    )
    platformSku: str | None = Field(
        default=None, description="平台 SKU 编码（缺省同 internalSku）。"
    )
    title: str | None = Field(default=None, description="商品中文标题或建议标题。")
    newTitle: str | None = Field(default=None, description="修改商品名称时的新标题。")
    oldTitle: str | None = Field(default=None, description="定位旧商品的名称关键词。")
    titleEn: str | None = Field(default=None, description="商品英文名称（可选）。")
    name: str | None = Field(default=None, description="品牌/类目/仓库/供应商/客户名称。")
    newName: str | None = Field(default=None, description="改名时的新名称。")
    oldName: str | None = Field(default=None, description="定位旧记录的名称关键词。")
    q: str | None = Field(
        default=None, description="模糊定位关键词（商品名称/货号/订单号/客户名）。"
    )
    keyword: str | None = Field(default=None, description="模糊定位关键词。")
    id: str | None = Field(default=None, description="目标记录 ID（可选）。")
    brandName: str | None = Field(default=None, description="品牌名称（可自动匹配或建档）。")
    categoryName: str | None = Field(default=None, description="类目名称（可自动匹配或建档）。")
    store: str | None = Field(default=None, description="所属店铺名称或 ID（可选）。")
    unitCost: str | None = Field(default=None, description="单位采购成本字符串（可选）。")
    kind: str | None = Field(default=None, description="仓库类型或客户类型。")
    country: str | None = Field(default=None, description="仓库或客户国家代码，如 CN/US/DE。")
    owner: str | None = Field(default=None, description="仓库负责人姓名（Warehouse.update 可用）。")
    supplierName: str | None = Field(
        default=None, description="供应商名称（PurchaseOrder 相关可用）。"
    )
    warehouseName: str | None = Field(
        default=None, description="目标仓库名称（PurchaseOrder.create 可用）。"
    )
    qty: int | None = Field(default=None, description="采购数量。")
    unitPrice: str | None = Field(default=None, description="采购单价字符串。")
    lines: list[dict[str, Any]] | None = Field(
        default=None,
        description="多行采购明细列表，每项含 internalSku、qty、unitPrice。",
    )
    orderNo: str | None = Field(default=None, description="订单号（OrderException.resolve 可用）。")
    comment: str | None = Field(default=None, description="确认或处置说明。")
    reason: str | None = Field(default=None, description="关闭、停用或取消原因。")
    note: str | None = Field(default=None, description="客户备注。")
    email: str | None = Field(default=None, description="客户联系邮箱。")
    phone: str | None = Field(default=None, description="客户联系电话。")
    taxId: str | None = Field(default=None, description="供应商税号。")
    bankAccount: str | None = Field(default=None, description="供应商收款账号。")
    status: str | None = Field(default=None, description="目标状态，如 inactive。")
    active: bool | None = Field(default=None, description="商品启用状态（默认 true）。")
    summary: str | None = Field(default=None, description="建议原因与依据说明。")
    module: str | None = Field(default=None, description="所属模块，如 finance/catalog/orders。")
    targetType: str | None = Field(default=None, description="目标对象类型。")
    targetId: str | None = Field(default=None, description="目标对象 ID。")
    amount: str | None = Field(default=None, description="涉及金额字符串（不做计算）。")
    currency: str | None = Field(default=None, description="币种 ISO 代码。")


def _run_crosserp_execute(runtime: Runtime, **kwargs: Any) -> str:
    """全权限受控执行：可直达 SKU/品牌/类目/仓库/采购草稿创建，高风险提交待审。"""
    return _execute_bridged_tool(runtime, tool_name="crosserp_execute", arguments=dict(kwargs))


class _CrossErpDescribeInput(BaseModel):
    entity: str | None = Field(
        default=None, description="实体名称，如 Voucher、Settlement、PurchaseOrder、Issue。"
    )
    q: str | None = Field(default=None, description="按关键字搜索实体列表。")


def _run_crosserp_describe(runtime: Runtime, **kwargs: Any) -> str:
    """查询本体实体定义、动作列表、所需权限与风险等级。"""
    return _execute_bridged_tool(runtime, tool_name="crosserp_describe", arguments=dict(kwargs))


class _CrossErpDryRunInput(BaseModel):
    action: str = Field(description="动作标识，例如 AgentSuggestion.create、Voucher.submit。")


def _run_crosserp_dry_run(runtime: Runtime, **kwargs: Any) -> str:
    """预演实体动作的权限校验、风险等级与审批流走向（不写入数据库）。"""
    return _execute_bridged_tool(runtime, tool_name="crosserp_dry_run", arguments=dict(kwargs))


class _CrossErpLineageInput(BaseModel):
    id: str = Field(description="业务记录或导入批次 UUID。")


def _run_crosserp_lineage(runtime: Runtime, **kwargs: Any) -> str:
    """追溯导入批次、结算、对账、异常或单据的真实来源与审计日志血缘。"""
    return _execute_bridged_tool(runtime, tool_name="crosserp_lineage", arguments=dict(kwargs))


class _CrossErpUploadReadInput(BaseModel):
    """受控分页读取用户当前或历史上传文档的入参模型。"""

    filename: str = Field(
        description="当前会话已上传的文件名（通过 list_uploaded_files 或上传摘要获取）。"
    )
    startLine: int | None = Field(default=None, description="起始行号（1 基索引，默认 1）。")
    endLine: int | None = Field(
        default=None, description="结束行号（单次最多读取 200 行，默认 120）。"
    )


def _run_crosserp_upload_read(runtime: Runtime, **kwargs: Any) -> str:
    """受控分页读取用户当前或历史上传到对话中的文档/表格文件。"""
    return _execute_bridged_tool(runtime, tool_name="crosserp_upload_read", arguments=dict(kwargs))


crosserp_query_tool = StructuredTool.from_function(
    func=_run_crosserp_query,
    name="crosserp_query",
    description="按当前登录人权限与范围查询 CrossERP 全业务域只读数据。",
    args_schema=_CrossErpQueryInput,
)

crosserp_ui_tool = StructuredTool.from_function(
    func=_run_crosserp_ui,
    name="crosserp_ui",
    description="页面助理前端控制工具：自动跳转至目标详情/筛选列表，或打开新建抽屉并预填表单字段。",
    args_schema=_CrossErpUiInput,
)

crosserp_execute_tool = StructuredTool.from_function(
    func=_run_crosserp_execute,
    name="crosserp_execute",
    description=(
        "全权限受控执行：可直达 Sku.create/Sku.update/Brand.create/"
        "Category.create/Warehouse.create/PurchaseOrder.create（24h可撤销+跳转）；"
        "高风险与写账动作提交待审批；极高风险严格禁用。"
    ),
    args_schema=_CrossErpExecuteInput,
)

crosserp_describe_tool = StructuredTool.from_function(
    func=_run_crosserp_describe,
    name="crosserp_describe",
    description="查询本体实体定义、动作列表、所需权限与风险等级。",
    args_schema=_CrossErpDescribeInput,
)

crosserp_dry_run_tool = StructuredTool.from_function(
    func=_run_crosserp_dry_run,
    name="crosserp_dry_run",
    description="预演实体动作的权限校验、风险等级与审批流走向（不写入数据库）。",
    args_schema=_CrossErpDryRunInput,
)

crosserp_lineage_tool = StructuredTool.from_function(
    func=_run_crosserp_lineage,
    name="crosserp_lineage",
    description="追溯导入批次、结算、对账、异常或单据的真实来源与审计日志血缘。",
    args_schema=_CrossErpLineageInput,
)

crosserp_upload_read_tool = StructuredTool.from_function(
    func=_run_crosserp_upload_read,
    name="crosserp_upload_read",
    description=(
        "受控分页读取用户当前或历史上传到对话中的文档/表格文件"
        "（Excel/Word/PDF 会自动优先提供转换后的 Markdown），用于逐条处理批量数据录入或核对。"
    ),
    args_schema=_CrossErpUploadReadInput,
)


__all__ = [
    "ActiveDeerFlowRunBridge",
    "CollectedToolStep",
    "CrossErpGuardAbort",
    "check_bridge_guard",
    "crosserp_describe_tool",
    "crosserp_dry_run_tool",
    "crosserp_execute_tool",
    "crosserp_lineage_tool",
    "crosserp_query_tool",
    "crosserp_ui_tool",
    "crosserp_upload_read_tool",
    "get_active_bridge",
    "parse_runtime_bridge",
    "register_active_bridge",
    "unregister_active_bridge",
]
