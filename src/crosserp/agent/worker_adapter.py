"""Agent Worker 运行时解耦协议与进程内确定性/OpenAI SSE 适配器。"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from crosserp.agent.crypto import DEFAULT_MODEL_CONFIG_AAD, SecretKeyRing
from crosserp.agent.erp_queries import (
    QUERY_TARGET_PERMISSIONS,
    arg_limit,
    arg_text,
    describe_catalog,
    dry_run_action,
    execute_controlled_action,
    execute_ui_command,
    normalize_action_id,
    query_approvals,
    query_catalog,
    query_crm,
    query_inventory,
    query_kb,
    query_lineage,
    query_orders,
    query_overview,
    query_procurement,
    query_profit_list,
    query_recon_list,
    query_settlements,
    query_stores,
    query_vouchers,
)
from crosserp.agent.guard import (
    BUILTIN_INPROCESS_TOOLS,
    CrossErpGuardMiddleware,
    ToolRegistryValidator,
    serialize_tool_call_safe,
)
from crosserp.agent.tools import (
    compare_profit,
    get_profit,
    get_recon_summary,
    list_issues,
    search_rules_doc,
)
from crosserp.api.errors import APIError, ErrorCode
from crosserp.db.schema import (
    AgentCheckpoint,
    AgentMessage,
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
DEFAULT_MAX_HISTORY_TURNS = 12
MAX_HISTORY_MESSAGE_CHARS = 2400

_EXECUTE_ACTION_PERMISSIONS: dict[str, str] = {
    "Brand.create": "brand:create",
    "Brand.update": "brand:write",
    "Brand.delete": "brand:write",
    "Category.create": "item_group:create",
    "Category.update": "item_group:write",
    "Category.delete": "item_group:write",
    "Sku.create": "item:create",
    "Sku.update": "item:write",
    "Sku.delete": "item:write",
    "Warehouse.create": "warehouse:create",
    "Warehouse.update": "warehouse:write",
    "InventoryAlert.ack": "stock_ledger:read",
    "Supplier.create": "supplier:create",
    "Supplier.update": "supplier:write",
    "PurchaseOrder.create": "purchase_order:create",
    "PurchaseOrder.submit": "purchase_order:submit",
    "PurchaseOrder.cancel": "purchase_order:read",
    "OrderException.resolve": "sales_order:write",
    "CrmCustomer.create": "customer:create",
    "CrmCustomer.update": "customer:write",
    "CrmCustomer.delete": "customer:write",
}

_SYSTEM_TOOL_PROMPT = (
    "你是 CrossERP 页面助理与智能业务助手，服务日常办公文员，"
    "严格继承当前登录人的权限与店铺/仓库范围。\n"
    "可用内置工具：\n"
    "1) crosserp_query：按权限查询全业务域只读数据，target 可选 "
    "overview(经营对账总览)、stores(店铺)、issues(对账异常)、order_exceptions(异常订单)、"
    "recon(对账运行)、profit(商品利润/按sku筛选)、orders(销售订单与异常订单)、"
    "settlements(平台结算单)、vouchers(财务凭证)、approvals(审批事项)、"
    "catalog(商品/品牌/分类)、inventory(仓库/库存/预警)、"
    "procurement(供应商/采购单)、crm(客户与联系人)、kb(知识库文档)、rules(业务规则)。\n"
    "2) crosserp_ui：页面控制工具！当用户说「带我去看/打开/跳转到某页面、某商品销售或某异常订单」，"
    "或「打开新建商品表单并填好信息」时，先查准再调用 crosserp_ui 控制前端跳转。\n"
    "3) crosserp_execute：全业务域受控执行。支持商品(Sku.create/Sku.update/Sku.delete)、"
    "品牌(Brand.create/Brand.update/Brand.delete)、分类(Category.create/Category.update/Category.delete)、"
    "仓库(Warehouse.create/Warehouse.update)、库存预警确认(InventoryAlert.ack)、"
    "供应商(Supplier.create/Supplier.update)、采购单(PurchaseOrder.create/PurchaseOrder.submit/PurchaseOrder.cancel)、"
    "关闭异常订单(OrderException.resolve)、客户档案(CrmCustomer.create/CrmCustomer.update/CrmCustomer.delete)。"
    "高风险改账自动转为审批申请；系统权限类操作严禁执行。\n"
    "4) crosserp_describe/dry_run/lineage：查动作风险与单据来源明细。\n"
    "给非计算机背景文员的回复规范（极其重要）：\n"
    "- 先调工具获取真实结果再回答，严禁编造或心算数字；"
    "提及具体数字/商品/订单时紧邻右侧标注 [1]、[2] 角标。\n"
    "- 禁止出现任何英文内部代号或计算机行话！绝不在正文中写出 Sku.delete、Sku.create、"
    "PurchaseOrder.cancel、AgentSuggestion、active=true、status=inactive、"
    "UUID、内容哈希、JSON 或英文表名/字段名。\n"
    "- 用温暖、口语化的中文汇报结果；如果商品因已有历史往来而自动转为停用下架，请温和解释原因。\n"
    "- 在回复最后附上一句顺口可试的下一步口语提示，引导不熟悉系统的同事继续使用。"
)

_OPENAI_TOOLS_SCHEMA: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "crosserp_query",
            "description": "按当前登录人权限与范围查询 CrossERP 全业务域只读数据。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": [
                            "overview",
                            "stores",
                            "issues",
                            "order_exceptions",
                            "recon",
                            "profit",
                            "orders",
                            "settlements",
                            "vouchers",
                            "approvals",
                            "catalog",
                            "inventory",
                            "procurement",
                            "crm",
                            "kb",
                            "rules",
                        ],
                        "description": (
                            "查询目标：overview=全局概览，stores=店铺，issues=对账异常，order_exceptions=异常订单，"
                            "recon=对账运行，profit=利润快照(支持sku筛选)，orders=订单与异常订单，"
                            "settlements=结算单，vouchers=凭证，approvals=审批，catalog=商品SKU/品牌/类目，"
                            "inventory=仓库库存预警，procurement=采购，crm=客户与联系人，kb=知识库，rules=规则文档。"
                        ),
                    },
                    "store": {"type": "string", "description": "店铺名称或 UUID。"},
                    "period": {"type": "string", "description": "会计期间，例如 2026-10。"},
                    "comparePeriod": {"type": "string", "description": "利润对比目标期间。"},
                    "status": {"type": "string", "description": "状态筛选，如 open/pending。"},
                    "kind": {"type": "string", "description": "异常原因码或单据类型。"},
                    "runId": {"type": "string", "description": "对账运行 ID。"},
                    "orderNo": {"type": "string", "description": "平台订单号筛选。"},
                    "sku": {"type": "string", "description": "内部/平台 SKU 或商品关键词。"},
                    "id": {"type": "string", "description": "单据 UUID 或外部单号。"},
                    "q": {"type": "string", "description": "搜索关键词。"},
                    "limit": {"type": "integer", "description": "返回条数上限（1–100）。"},
                    "entity": {"type": "string", "description": "关联本体实体名称。"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "crosserp_ui",
            "description": (
                "页面助理前端控制工具：自动跳转至目标详情/筛选列表，或打开新建抽屉并预填表单字段。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "enum": ["navigate", "open_form"],
                        "description": (
                            "navigate=跳转目标页面/详情/筛选；"
                            "open_form=打开新建表单抽屉并预填字段。"
                        ),
                    },
                    "target": {
                        "type": "string",
                        "description": (
                            "navigate 目标：sku_detail、sku_profit、order_detail、"
                            "order_exceptions、orders、finance_issues、sku_list、inventory、"
                            "inventory_alerts、warehouses、purchase_orders、suppliers、"
                            "vouchers、approvals、brands、categories、ads、crm、kb、dashboard。"
                        ),
                    },
                    "keyword": {
                        "type": "string",
                        "description": "定位与筛选关键词（商品名、SKU编码、订单号、异常单号）。",
                    },
                    "recordId": {"type": "string", "description": "精确实体 UUID（可选）。"},
                    "formTarget": {
                        "type": "string",
                        "enum": ["sku", "brand", "supplier", "warehouse"],
                        "description": "open_form 的表单目标。",
                    },
                    "fields": {
                        "type": "object",
                        "description": (
                            "open_form 预填字段对象，如 "
                            "internalSku/title/titleEn/brandName/categoryName/name。"
                        ),
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "crosserp_describe",
            "description": "查询本体实体定义、动作列表、所需权限与风险等级。",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity": {
                        "type": "string",
                        "description": "实体名称，如 Voucher、Settlement、PurchaseOrder、Issue。",
                    },
                    "q": {"type": "string", "description": "按关键字搜索实体列表。"},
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
                        "description": "动作标识，例如 AgentSuggestion.create、Voucher.submit。",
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
            "description": "追溯导入批次、结算、对账、异常或单据的真实来源与审计日志血缘。",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "业务记录或导入批次 UUID。"},
                },
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "crosserp_execute",
            "description": (
                "全权限受控执行：支持 Sku.create/update/delete（新品直删，已有往来自动停用下架）、"
                "Brand.create/update/delete、Category.create/update/delete、"
                "Warehouse.create/update、InventoryAlert.ack、Supplier.create/update、"
                "PurchaseOrder.create/submit/cancel、OrderException.resolve、CrmCustomer.create/update/delete。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "动作标识，例如 Sku.create、Sku.update、Sku.delete、Brand.create、"
                            "Brand.update、Brand.delete、Category.create、Category.update、"
                            "Category.delete、Warehouse.create、Warehouse.update、InventoryAlert.ack、"
                            "Supplier.create、Supplier.update、PurchaseOrder.create、"
                            "PurchaseOrder.submit、PurchaseOrder.cancel、OrderException.resolve、"
                            "CrmCustomer.create、CrmCustomer.update、CrmCustomer.delete。"
                        ),
                    },
                    "internalSku": {
                        "type": "string",
                        "description": "内部 SKU 编码（支持关键词定位）。",
                    },
                    "platformSku": {
                        "type": "string",
                        "description": "平台 SKU 编码（缺省同 internalSku）。",
                    },
                    "title": {"type": "string", "description": "商品中文标题或建议标题。"},
                    "newTitle": {"type": "string", "description": "修改商品名称时的新标题。"},
                    "oldTitle": {"type": "string", "description": "定位旧商品的名称关键词。"},
                    "titleEn": {"type": "string", "description": "商品英文名称（可选）。"},
                    "name": {"type": "string", "description": "品牌/类目/仓库/供应商/客户名称。"},
                    "newName": {"type": "string", "description": "改名时的新名称。"},
                    "oldName": {"type": "string", "description": "定位旧记录的关键词。"},
                    "q": {"type": "string", "description": "模糊定位关键词（名称/货号/订单号）。"},
                    "keyword": {"type": "string", "description": "模糊定位关键词。"},
                    "id": {"type": "string", "description": "目标记录 ID（可选）。"},
                    "brandName": {
                        "type": "string",
                        "description": "品牌名称（可自动匹配或建档）。",
                    },
                    "categoryName": {
                        "type": "string",
                        "description": "类目名称（可自动匹配或建档）。",
                    },
                    "store": {"type": "string", "description": "所属店铺名称或 ID（可选）。"},
                    "unitCost": {"type": "string", "description": "单位采购成本字符串（可选）。"},
                    "kind": {"type": "string", "description": "仓库或客户类型。"},
                    "country": {"type": "string", "description": "国家代码，如 CN/US/DE。"},
                    "owner": {"type": "string", "description": "仓库负责人姓名。"},
                    "supplierName": {
                        "type": "string",
                        "description": "供应商名称（采购单可用）。",
                    },
                    "warehouseName": {
                        "type": "string",
                        "description": "目标仓库名称（采购单可用）。",
                    },
                    "qty": {"type": "integer", "description": "采购数量。"},
                    "unitPrice": {"type": "string", "description": "采购单价字符串。"},
                    "lines": {
                        "type": "array",
                        "description": "多行采购明细列表，每项含 internalSku、qty、unitPrice。",
                    },
                    "orderNo": {"type": "string", "description": "销售或异常订单号。"},
                    "comment": {"type": "string", "description": "处理备注或确认说明。"},
                    "reason": {"type": "string", "description": "关闭、停用或取消原因。"},
                    "note": {"type": "string", "description": "客户备注。"},
                    "email": {"type": "string", "description": "客户联系邮箱。"},
                    "phone": {"type": "string", "description": "客户联系电话。"},
                    "taxId": {"type": "string", "description": "供应商税号。"},
                    "bankAccount": {"type": "string", "description": "供应商收款账号。"},
                    "status": {"type": "string", "description": "目标状态，如 inactive。"},
                    "active": {"type": "boolean", "description": "商品启用状态（默认 true）。"},
                    "summary": {"type": "string", "description": "建议原因与依据说明。"},
                    "module": {
                        "type": "string",
                        "description": "所属模块，如 finance/catalog/orders。",
                    },
                    "targetType": {"type": "string", "description": "目标对象类型。"},
                    "targetId": {"type": "string", "description": "目标对象 ID。"},
                    "amount": {"type": "string", "description": "涉及金额字符串（不做计算）。"},
                    "currency": {"type": "string", "description": "币种 ISO 代码。"},
                },
                "required": ["action"],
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
    release_lock_before_http: bool = False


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
    generated_title: str = ""
    summary_text: str = ""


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
        .order_by(AgentCheckpoint.expected_version.desc(), AgentCheckpoint.updated_at.desc())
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
    try:
        with session.begin_nested():
            session.add(created)
            session.flush()
    except IntegrityError:
        existing = session.scalar(
            select(PromptVersion)
            .where(PromptVersion.name == "crosserp_worker_v1")
            .order_by(PromptVersion.created_at.desc())
        )
        if existing is None:
            raise
        return existing
    return created


def _invoke_inprocess_tool(
    session: Session,
    *,
    tool_name: str,
    arguments: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
    delegation_id: UUID,
    run_id: UUID,
    raw_session_token: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """统一经过词边界检查 + 实时守卫 + 受控进程内执行。"""
    ToolRegistryValidator.validate_tool(
        name=tool_name,
        kind="erp",
        execution_mode="in_process",
        side_effect="propose" if tool_name == "crosserp_execute" else "none",
        subagent_type="general-purpose",
    )
    if "_invalid_json" in arguments:
        raise ValueError("工具调用参数 JSON 格式无效，请重新传入合法 JSON 对象")

    reg = session.scalar(select(AgentToolReg).where(AgentToolReg.name == tool_name))
    if reg is not None and not reg.enabled:
        raise APIError(ErrorCode.FORBIDDEN, f"工具已停用: {tool_name}", status_code=403)
    if tool_name not in BUILTIN_INPROCESS_TOOLS and reg is None:
        raise APIError(ErrorCode.NOT_FOUND, f"未注册的进程内工具: {tool_name}", status_code=404)

    required_perm: str | None
    if tool_name == "crosserp_query":
        target_key = arg_text(arguments, "target")
        if target_key is not None and target_key in QUERY_TARGET_PERMISSIONS:
            required_perm = QUERY_TARGET_PERMISSIONS[target_key]
        else:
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
                required_perm = "system:read"
    elif tool_name == "crosserp_execute":
        raw_exec_action = arg_text(arguments, "action")
        norm_exec_action = (
            normalize_action_id(raw_exec_action) if raw_exec_action is not None else ""
        )
        mapped_perm = _EXECUTE_ACTION_PERMISSIONS.get(norm_exec_action)
        required_perm = mapped_perm if mapped_perm is not None else "agent_suggestion:create"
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
        return describe_catalog(
            _CATALOG,
            arg_text(arguments, "entity"),
            arg_text(arguments, "q"),
        ), []

    if tool_name == "crosserp_query":
        target = arg_text(arguments, "target")
        if target is None:
            target = "issues"
        limit = arg_limit(arguments, 30, 100)
        store_arg = arg_text(arguments, "store")
        period_arg = arg_text(arguments, "period")
        status_arg = arg_text(arguments, "status")
        q_arg = arg_text(arguments, "q")

        if target == "overview":
            return query_overview(
                session, principal=principal, permission_service=permission_service
            )
        if target == "stores":
            return query_stores(session, principal=principal, permission_service=permission_service)
        if target == "profit":
            compare_period = arg_text(arguments, "comparePeriod")
            if store_arg is not None and period_arg is not None and compare_period is not None:
                res = compare_profit(store_arg, period_arg, compare_period)
                return {"items": res.data}, [c.model_dump() for c in res.citations]
            if store_arg is not None and period_arg is not None:
                res = get_profit(store_arg, period_arg)
                return {"items": res.data}, [c.model_dump() for c in res.citations]
            return query_profit_list(
                session,
                principal=principal,
                permission_service=permission_service,
                store_name=store_arg,
                period=period_arg,
                sku=arg_text(arguments, "sku"),
                limit=limit,
            )
        if target == "recon":
            run_arg = arg_text(arguments, "runId")
            if run_arg is None and store_arg is None and period_arg is None:
                return query_recon_list(
                    session,
                    principal=principal,
                    permission_service=permission_service,
                    store_name=None,
                    period=None,
                    limit=limit,
                )
            res = get_recon_summary(run_id=run_arg, store=store_arg, period=period_arg)
            return {"summary": res.data}, [c.model_dump() for c in res.citations]
        if target in {"orders", "order_exceptions"}:
            return query_orders(
                session,
                principal=principal,
                permission_service=permission_service,
                order_no=arg_text(arguments, "orderNo"),
                sku=arg_text(arguments, "sku"),
                store_name=store_arg,
                status=status_arg,
                exceptions_only=(target == "order_exceptions"),
                limit=limit,
            )
        if target == "settlements":
            return query_settlements(
                session,
                principal=principal,
                permission_service=permission_service,
                settlement_ref=arg_text(arguments, "id"),
                store_name=store_arg,
                limit=limit,
            )
        if target == "vouchers":
            return query_vouchers(
                session,
                principal=principal,
                permission_service=permission_service,
                voucher_ref=arg_text(arguments, "id"),
                period=period_arg,
                status=status_arg,
                limit=limit,
            )
        if target == "approvals":
            return query_approvals(
                session,
                principal=principal,
                status=status_arg,
                limit=limit,
            )
        if target == "catalog":
            return query_catalog(
                session,
                principal=principal,
                permission_service=permission_service,
                q=q_arg,
                limit=limit,
            )
        if target == "inventory":
            return query_inventory(session, q=q_arg, limit=limit)
        if target == "procurement":
            return query_procurement(session, status=status_arg, q=q_arg, limit=limit)
        if target == "crm":
            return query_crm(session, q=q_arg, limit=limit)
        if target == "kb":
            return query_kb(session, principal=principal, q=q_arg, limit=limit)
        if target == "rules":
            res = search_rules_doc(q_arg if q_arg is not None else "")
            return {"matches": res.data}, [c.model_dump() for c in res.citations]
        if target == "issues":
            res = list_issues(
                status=status_arg,
                kind=arg_text(arguments, "kind"),
                store=store_arg,
                limit=limit,
            )
            return {"items": res.data}, [c.model_dump() for c in res.citations]
        raise ValueError(f"不支持的查询目标 target: {target}")

    if tool_name == "crosserp_dry_run":
        action_id = arg_text(arguments, "action")
        return dry_run_action(
            _CATALOG,
            permission_service,
            principal,
            action_id if action_id is not None else "AgentSuggestion.create",
        ), []

    if tool_name == "crosserp_execute":
        return execute_controlled_action(
            session,
            catalog=_CATALOG,
            principal=principal,
            permission_service=permission_service,
            run_id=run_id,
            arguments=arguments,
        )

    if tool_name == "crosserp_lineage":
        ref_id = arg_text(arguments, "id")
        if ref_id is None:
            raise ValueError("crosserp_lineage 缺少必填参数 id")
        return query_lineage(session, ref_id)

    if tool_name == "crosserp_ui":
        return execute_ui_command(
            session,
            principal=principal,
            permission_service=permission_service,
            arguments=arguments,
        )

    return {"ok": True, "tool": tool_name}, []


class _SseFunctionDelta(BaseModel):
    name: str | None = Field(default=None)
    arguments: str | None = Field(default=None)


class _SseToolCallDelta(BaseModel):
    index: int = 0
    id: str | None = Field(default=None)
    function: _SseFunctionDelta = Field(default_factory=_SseFunctionDelta)


class _SseDelta(BaseModel):
    content: str | None = Field(default=None)
    reasoning_content: str | None = Field(default=None)
    tool_calls: list[_SseToolCallDelta] | None = Field(default_factory=list)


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
    include_tools: bool,
    temperature: float | None,
    max_tokens: int | None,
    on_delta: Callable[[str], None] | None,
) -> tuple[str, list[dict[str, Any]], int, int]:
    """向 OpenAI 兼容 /chat/completions 发送流式请求并聚合文本与 tool_calls 分片。"""
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "text/event-stream"}
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if include_tools:
        payload["tools"] = list(_OPENAI_TOOLS_SCHEMA)
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    content_parts: list[str] = []
    tool_builders: dict[int, dict[str, Any]] = {}
    in_tokens = 0
    out_tokens = 0
    timeout_cfg = httpx.Timeout(connect=10.0, read=90.0, write=15.0, pool=10.0)

    try:
        with (
            httpx.Client(timeout=timeout_cfg) as client,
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
                delta_calls = delta.tool_calls if delta.tool_calls is not None else ()
                for tc in delta_calls:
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
    except httpx.HTTPError as exc:
        raise APIError(
            ErrorCode.UPSTREAM_UNAVAILABLE,
            f"模型服务连接异常: {type(exc).__name__}",
            status_code=502,
        ) from exc

    assembled_calls: list[dict[str, Any]] = []
    for idx in sorted(tool_builders):
        b = tool_builders[idx]
        raw_args = "".join(b["arguments_parts"])
        if raw_args.strip():
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError:
                parsed_args = {"_invalid_json": raw_args}
        else:
            parsed_args = {}
        assembled_calls.append({"id": b["id"], "name": b["name"], "arguments": parsed_args})
    return "".join(content_parts), assembled_calls, in_tokens, out_tokens


def _resolve_max_history_turns() -> int:
    raw = os.environ.get("CROSSERP_AGENT_MAX_HISTORY_TURNS")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_HISTORY_TURNS
    try:
        parsed = int(raw.strip())
    except ValueError:
        return DEFAULT_MAX_HISTORY_TURNS
    return min(50, max(1, parsed))


def _trim_history_text(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if len(cleaned) <= MAX_HISTORY_MESSAGE_CHARS:
        return cleaned
    return f"{cleaned[:1800]}\n...[历史内容已精简]...\n{cleaned[-400:]}"


class _HistoryCitation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    table: str = Field(default="")
    value: str = Field(default="")
    label: str = Field(default="")


def _format_citation_anchors(citations_raw: Any) -> str:
    if not citations_raw or not isinstance(citations_raw, Sequence):
        return ""
    if citations_raw == str(citations_raw) or isinstance(citations_raw, (bytes, bytearray)):
        return ""
    anchors: list[str] = []
    seen_anchors: set[str] = set()
    for item in citations_raw:
        try:
            parsed = _HistoryCitation.model_validate(item)
        except ValidationError:
            continue
        tbl = parsed.table.strip()
        val = parsed.value.strip()
        lbl = parsed.label.strip()
        tag = lbl if lbl else (f"{tbl}:{val}" if tbl and val else val)
        if not tag or tag in seen_anchors:
            continue
        seen_anchors.add(tag)
        anchors.append(tag)
        if len(anchors) >= 6:
            break
    if not anchors:
        return ""
    return f"\n（本轮关联实体：{'、'.join(anchors)}）"


def _load_thread_history_messages(
    session: Session,
    *,
    thread_id: UUID | None,
    exclude_run_id: UUID,
) -> list[dict[str, Any]]:
    """按滑动窗口加载同一会话历史消息（默认最近 12 轮），补全跨轮指代与实体锚点。"""
    if thread_id is None:
        return []
    max_turns = _resolve_max_history_turns()
    rows = list(
        session.scalars(
            select(AgentMessage)
            .where(
                AgentMessage.thread_id == thread_id,
                or_(AgentMessage.run_id.is_(None), AgentMessage.run_id != exclude_run_id),
                AgentMessage.role.in_(("user", "assistant")),
            )
            .order_by(AgentMessage.created_at.desc(), AgentMessage.id.desc())
            .limit(max_turns * 2)
        )
    )
    rows.reverse()
    history_messages: list[dict[str, Any]] = []
    for row in rows:
        content_text = _trim_history_text(row.content)
        if row.role == "assistant":
            content_text = f"{content_text}{_format_citation_anchors(row.citations_json)}"
        if not content_text.strip():
            continue
        history_messages.append({"role": row.role, "content": content_text})
    return history_messages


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
        citation_index_map: dict[tuple[str, str, str], int] = {}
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
            temp_val = (
                float(Decimal(cfg.temperature_text)) if cfg.temperature_text is not None else None
            )
            max_tok_val = cfg.max_tokens
            raw_route = req.page_context.get("route")
            raw_page = req.page_context.get("pageName")
            ctx_route = str(raw_route) if raw_route is not None else ""
            ctx_page = str(raw_page) if raw_page is not None else ""
            user_prompt = (
                f"{req.question}\n\n（当前浏览页面：{ctx_page} {ctx_route}）"
                if ctx_route or ctx_page
                else req.question
            )
            history_messages = _load_thread_history_messages(
                session,
                thread_id=req.thread_id,
                exclude_run_id=req.run_id,
            )
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": _SYSTEM_TOOL_PROMPT},
                *history_messages,
                {"role": "user", "content": user_prompt},
            ]
            seq = 1
            for _round_idx in range(6):
                CrossErpGuardMiddleware.check_before_call(
                    session,
                    permission_service=permission_service,
                    principal=principal,
                    delegation_id=req.delegation_id,
                    raw_session_token=req.raw_session_token,
                    required_permission=None,
                )
                if req.release_lock_before_http and session.in_transaction():
                    session.commit()
                round_text, tool_calls, r_in, r_out = _consume_openai_sse(
                    base_url=cfg.base_url,
                    api_key=plain_key,
                    model=selected_model,
                    messages=messages,
                    include_tools=True,
                    temperature=temp_val,
                    max_tokens=max_tok_val,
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
                    step_cite_refs: list[dict[str, Any]] = []
                    try:
                        out, tool_cites = _invoke_inprocess_tool(
                            session,
                            tool_name=tc["name"],
                            arguments=tc["arguments"],
                            principal=principal,
                            permission_service=permission_service,
                            delegation_id=req.delegation_id,
                            run_id=req.run_id,
                            raw_session_token=req.raw_session_token,
                        )
                    except (ValueError, LookupError) as exc:
                        # 将业务查询缺参/未命中转为结构化错误回传模型自纠,不捕获权限异常
                        step_status = "failed"
                        out = {"ok": False, "error": str(exc)}
                    else:
                        step_status = "succeeded"
                        for c_item in tool_cites:
                            c_key = (
                                str(c_item["table"]),
                                str(c_item["id"]),
                                str(c_item["field"]),
                            )
                            if c_key not in citation_index_map:
                                next_idx = len(citations) + 1
                                citation_index_map[c_key] = next_idx
                                indexed_cite = {**c_item, "index": next_idx}
                                citations.append(indexed_cite)
                            c_idx = citation_index_map[c_key]
                            step_cite_refs.append(
                                {
                                    "ref": f"[{c_idx}]",
                                    "label": c_item["label"]
                                    if "label" in c_item
                                    else str(c_item["id"]),
                                    "value": str(c_item["value"]),
                                }
                            )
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
                    llm_payload = dict(out)
                    if step_cite_refs:
                        llm_payload["_citations"] = step_cite_refs[:15]
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(llm_payload, ensure_ascii=False),
                        }
                    )
            if not answer_text:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "请基于以上已获取的工具确定性数据，直接用简体中文总结回答我的问题，"
                            "严禁编造任何未出现在工具结果中的数字。"
                        ),
                    }
                )
                if req.release_lock_before_http and session.in_transaction():
                    session.commit()
                final_text, _, f_in, f_out = _consume_openai_sse(
                    base_url=cfg.base_url,
                    api_key=plain_key,
                    model=selected_model,
                    messages=messages,
                    include_tools=False,
                    temperature=temp_val,
                    max_tokens=max_tok_val,
                    on_delta=on_delta,
                )
                total_in += f_in
                total_out += f_out
                answer_text = final_text.strip()
        else:
            t0 = time.monotonic_ns()
            tool_out, tool_cites = _invoke_inprocess_tool(
                session,
                tool_name="crosserp_describe",
                arguments={"entity": "AgentSuggestion"},
                principal=principal,
                permission_service=permission_service,
                delegation_id=req.delegation_id,
                run_id=req.run_id,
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
                .order_by(
                    AgentCheckpoint.expected_version.desc(), AgentCheckpoint.updated_at.desc()
                )
            )
            expected_ver = 0 if latest_cp is None else int(latest_cp.expected_version)
            cp_state = {"question": req.question, "answer": answer_text, "stepCount": len(steps)}
            try:
                save_checkpoint_optimistic(
                    session,
                    thread_id=req.thread_id,
                    run_id=req.run_id,
                    step_seq=len(steps) + 1,
                    state=cp_state,
                    expected_version=expected_ver,
                )
            except APIError as exc:
                if exc.code is not ErrorCode.CONFLICT_VERSION:
                    raise
                reloaded_cp = session.scalar(
                    select(AgentCheckpoint)
                    .where(AgentCheckpoint.thread_id == req.thread_id)
                    .order_by(
                        AgentCheckpoint.expected_version.desc(), AgentCheckpoint.updated_at.desc()
                    )
                )
                retry_ver = 0 if reloaded_cp is None else int(reloaded_cp.expected_version)
                save_checkpoint_optimistic(
                    session,
                    thread_id=req.thread_id,
                    run_id=req.run_id,
                    step_seq=len(steps) + 1,
                    state=cp_state,
                    expected_version=retry_ver,
                )
        session.flush()
        if req.release_lock_before_http and session.in_transaction():
            session.commit()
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
    """DeerFlow SDK 生产引擎适配器：集成规划、子智能体、上下文压缩与附件解析。"""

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
            importlib.import_module("deerflow.client")
        except ImportError as exc:
            raise APIError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "deerflow-harness 未在当前环境安装，请部署至独立 worker-venv 或切换确定性适配器",
                status_code=503,
            ) from exc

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
        has_live_endpoint = (
            cfg is not None
            and bool(cfg.base_url.strip())
            and cfg.api_key_ciphertext is not None
            and not cfg.base_url.startswith("offline://")
        )
        if not has_live_endpoint or cfg is None or cfg.api_key_ciphertext is None:
            return DeterministicWorkerAdapter().execute(
                session,
                principal=principal,
                permission_service=permission_service,
                req=req,
                on_delta=on_delta,
            )

        raw_selected_model = req.model_override if req.model_override else cfg.model
        keyring = SecretKeyRing.from_env()
        plain_key = keyring.decrypt(cfg.api_key_ciphertext, aad=DEFAULT_MODEL_CONFIG_AAD)

        engine_mod = importlib.import_module("crosserp.agent.deerflow_engine")
        selected_model = engine_mod.resolve_live_model_id(
            raw_selected_model, cfg.base_url, plain_key
        )
        df_output = engine_mod.execute_with_deerflow(
            session,
            cfg=cfg,
            plain_key=plain_key,
            selected_model=selected_model,
            principal=principal,
            permission_service=permission_service,
            run_id=req.run_id,
            thread_id=req.thread_id,
            delegation_id=req.delegation_id,
            raw_session_token=req.raw_session_token,
            question=req.question,
            page_context=req.page_context,
            release_lock_before_http=req.release_lock_before_http,
            tool_invoker=_invoke_inprocess_tool,
            on_delta=on_delta,
        )

        steps: list[WorkerStepRecord] = []
        for s_item in df_output.steps:
            steps.append(
                WorkerStepRecord(
                    seq=s_item.seq,
                    step_kind=s_item.step_kind,
                    tool_name=s_item.tool_name,
                    status=s_item.status,
                    output=s_item.output_json,
                    latency_ms=s_item.latency_ms,
                )
            )
            if req.release_lock_before_http:
                session.add(
                    AgentRunStep(
                        id=uuid4(),
                        run_id=req.run_id,
                        seq=s_item.seq,
                        step_kind=s_item.step_kind,
                        tool_name=s_item.tool_name,
                        status=s_item.status,
                        input_json=s_item.input_json,
                        output_json=s_item.output_json,
                        latency_ms=s_item.latency_ms,
                        created_at=datetime.now(UTC),
                    )
                )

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
                input_tokens=df_output.input_tokens,
                output_tokens=df_output.output_tokens,
                latency_ms=total_latency,
                cost_estimate=Decimal("0.0010"),
                currency="CNY",
                status="ok",
                refusal_reason=None,
                question_text=req.question,
                answer_text=df_output.answer,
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
                .order_by(
                    AgentCheckpoint.expected_version.desc(), AgentCheckpoint.updated_at.desc()
                )
            )
            expected_ver = 0 if latest_cp is None else int(latest_cp.expected_version)
            cp_state: dict[str, Any] = {
                "engine": "deerflow",
                "question": req.question,
                "answer": df_output.answer,
                "stepCount": len(steps),
            }
            if df_output.summary_text:
                cp_state["summaryText"] = df_output.summary_text
            try:
                save_checkpoint_optimistic(
                    session,
                    thread_id=req.thread_id,
                    run_id=req.run_id,
                    step_seq=len(steps) + 1,
                    state=cp_state,
                    expected_version=expected_ver,
                )
            except APIError as exc:
                if exc.code is not ErrorCode.CONFLICT_VERSION:
                    raise
                reloaded_cp = session.scalar(
                    select(AgentCheckpoint)
                    .where(AgentCheckpoint.thread_id == req.thread_id)
                    .order_by(
                        AgentCheckpoint.expected_version.desc(), AgentCheckpoint.updated_at.desc()
                    )
                )
                retry_ver = 0 if reloaded_cp is None else int(reloaded_cp.expected_version)
                save_checkpoint_optimistic(
                    session,
                    thread_id=req.thread_id,
                    run_id=req.run_id,
                    step_seq=len(steps) + 1,
                    state=cp_state,
                    expected_version=retry_ver,
                )
        session.flush()
        if req.release_lock_before_http and session.in_transaction():
            session.commit()
        return WorkerRunResult(
            answer=df_output.answer,
            model=selected_model,
            input_tokens=df_output.input_tokens,
            output_tokens=df_output.output_tokens,
            latency_ms=total_latency,
            citations=df_output.citations,
            steps=steps,
            llm_call_id=llm_call_id,
            generated_title=df_output.generated_title,
            summary_text=df_output.summary_text,
        )


def resolve_worker_adapter(session: Session) -> AgentRuntimeAdapter:
    """优先使用 DeerFlow 原生框架；仅离线桩或显式指定 deterministic 时回退。"""
    raw_mode = os.environ.get("CROSSERP_AGENT_WORKER_MODE")
    mode = raw_mode.strip().casefold() if raw_mode is not None else "auto"
    if mode == "deterministic":
        return DeterministicWorkerAdapter()
    if mode == "deerflow":
        return DeerFlowSdkAdapter()

    cfg = session.scalar(select(ModelConfigRecord).where(ModelConfigRecord.config_key == "default"))
    has_live_endpoint = (
        cfg is not None
        and bool(cfg.base_url.strip())
        and cfg.api_key_ciphertext is not None
        and not cfg.base_url.startswith("offline://")
    )
    if has_live_endpoint and importlib.util.find_spec("deerflow") is not None:
        return DeerFlowSdkAdapter()
    return DeterministicWorkerAdapter()


__all__ = [
    "AgentRuntimeAdapter",
    "DeerFlowSdkAdapter",
    "DeterministicWorkerAdapter",
    "WorkerRunRequest",
    "WorkerRunResult",
    "WorkerStepRecord",
    "resolve_worker_adapter",
    "save_checkpoint_optimistic",
]
