"""P3 三路径/双路径一致性与全包红线回归测试(唯一写账出口、借贷平衡、孪生零写入、24h 撤销)."""

from __future__ import annotations

import ast
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.metadata import API_METADATA_KEY
from crosserp.api.routers import (
    exp_claims_policies,
    exp_loans_trips_budgets,
    fin_p3_funds,
    gl_cost_accounting,
    gl_periods_opening,
    gl_statements_fx,
    gl_vouchers,
    tax,
    twin_scenarios,
    twin_state_drifts,
)
from crosserp.audit.log import verify_chain
from crosserp.auth.roles import Role
from crosserp.catalog import ingest_project
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    ActionExecution,
    AgentUndo,
    Approval,
    AuditLog,
    Budget,
    CashTransaction,
    Clearing,
    DemandFactor,
    EmployeeAdvance,
    ExpenseClaim,
    ExportRebateCase,
    FxRate,
    FxRateDaily,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    ImportBatch,
    InventoryDoc,
    InventoryDocLine,
    Issue,
    Listing,
    MappingRule,
    Notification,
    OpeningBatch,
    ProfitSnapshot,
    PurchaseOrder,
    PurchaseOrderLine,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    SalesOrder,
    SalesOrderLine,
    Settlement,
    SettlementLine,
    Sku,
    SkuCost,
    StockBalance,
    StockCount,
    StockCountLine,
    StockMovement,
    Store,
    Supplier,
    TaxSiteConfig,
    TravelRequest,
    TwinDrift,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    VatMemoLine,
    VatReturn,
    Voucher,
    VoucherLine,
    Warehouse,
    WorkflowRule,
)
from crosserp.ledger.write_service import (
    VoucherLineDraft,
    create_balanced_voucher_draft,
    post_approved_voucher,
)
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

_TEST_PASSWORD = "P3ThreePath-test-password-123"

_P3_ROUTER_MODULES = (
    fin_p3_funds,
    gl_vouchers,
    gl_cost_accounting,
    gl_statements_fx,
    gl_periods_opening,
    tax,
    exp_claims_policies,
    exp_loans_trips_budgets,
    twin_state_drifts,
    twin_scenarios,
)

# P3 写动作与路径归类说明: P3 不经通用单行 ingest_project._apply_projection 投射,
# 其中 IngestBatch.create 为期初建账专用导入入口, Settlement/Issue/TwinDrift 衔接 P1 导入批次溯源.
P3_WRITE_ACTION_REASONS: dict[str, str] = {
    "Settlement.split_draft_voucher": (
        "基于导入结算批次做清分桶汇总与统一汇率折算生成凭证草稿, 走审批闭环"
    ),
    "ReconIssue.tag": "针对结算/对账异常做白名单标签分类, 属于低风险协同标注动作",
    "Clearing.submit": (
        "收付款核销匹配与差额汇兑过账经 write_service 唯一出口生成凭证, 走高风险审批"
    ),
    "Voucher.update": "凭证草稿分录与期间修订需逐分借贷校验及版本乐观锁, 仅走 HTTP/Agent 接口",
    "Voucher.submit": "凭证提交审批与过账涉及总账写账唯一出口与职责分离, 不经通用投射",
    "Voucher.from_profit": "从利润快照派生总账凭证草稿, 由确定性会计科目映射生成",
    "Voucher.from_order": "按订单汇总生成收入/暂估凭证草稿, 由确定性分录引擎构建",
    "Voucher.exports": "已过账凭证外部账套导出包为 critical 仅真人敏感操作",
    "Voucher.reverse": "红字全额冲销需校验原凭证已过账与目标期间未结账, 走高风险审批",
    "LandedCostVoucher.create": (
        "到岸成本分摊单草稿创建含多费用分摊尾差规则校验, 仅走 HTTP/Agent 接口"
    ),
    "LandedCostVoucher.submit": "到岸成本分摊提交审批并过账至库存结存与总账凭证, 不经通用投射",
    "CogsRun.create": "销售成本结转运行基于移动加权流水生成凭证草稿, 走高风险审批",
    "FxRevaluation.draft": "期末汇兑重估按期末汇率差额生成调汇凭证草稿, 走高风险审批",
    "IngestBatch.create": "期初建账数据专用导入接口, 校验结构化余额与库存明细后创建 OpeningBatch",
    "OpeningBatch.trial": "期初试算平衡检查对借贷及库存合计逐分对账, 为低风险只改试算态操作",
    "OpeningBatch.activate": (
        "期初启用同时过账期初总账凭证与期初库存流水并锁盘, 为 critical 仅真人操作"
    ),
    "AccountingPeriod.close": "期末结账校验 7 项清单并封存期间, 为 critical 仅真人高危操作",
    "AccountingPeriod.reopen_requests": (
        "反结账申请强制原结账人/申请人/审批人双重职责分离, 为 critical 仅真人操作"
    ),
    "VatReturn.submit": "VAT 申报单提交审批(平台代扣仅记备查, 卖家自报生成草稿), 走高风险审批",
    "ExportRebateCase.documents": (
        "出口退税案卷单证上传落盘 FileObject 并支持 24h 撤销, 为 Stage 5B medium 动作"
    ),
    "ExportRebateCase.validate": "出口退税单证齐套性校验为低风险规则计算动作, 不直接写凭证",
    "ExportRebateCase.file": "出口退税正式申报登记需单证齐套且不可逆, 为 critical 仅真人操作",
    "ExpenseClaim.create": "员工报销单创建校验费用标准上限与部门预算, 走高风险/待确认控制",
    "ExpenseClaim.update": "报销单草稿修改支持驳回后重提与乐观锁校验, 仅走 HTTP/Agent 接口",
    "ExpenseClaim.submit": "报销单提交审批通过后扣占部门预算, 走高风险审批流",
    "ExpenseClaim.pay": "报销单出纳打款直接调用 write_service 过账付款凭证, 为 critical 仅真人操作",
    "ExpensePolicy.create": "费用报销标准创建影响全公司合规上限, 为 critical 仅真人控制动作",
    "ExpensePolicy.update": "费用报销标准修订影响审核门槛, 为 critical 仅真人控制动作",
    "EmployeeAdvance.create": "员工借款申请创建含预算/部门范围校验, 走高风险控制",
    "EmployeeAdvance.repay": "员工还款登记直接核减借款并过账资金凭证, 为 critical 仅真人操作",
    "EmployeeAdvance.offset": "借款冲销报销单校验余款与单据状态后提交审批, 走高风险审批",
    "EmployeeAdvance.pay": "借款出纳放款提交财务确认并经 write_service 过账, 走高风险审批",
    "TravelRequest.create": (
        "差旅申请草稿创建注册 24h TravelRequest.cancel_draft 撤销, 为 Stage 5B medium 动作"
    ),
    "TravelRequest.submit": "差旅申请提交部门审批并锁定状态, 走高风险审批",
    "TravelRequest.match_suggestion": "差旅关联报销建议匹配为只读计算低风险动作, 不修改业务表",
    "TravelRequest.match": "确认差旅与报销单绑定关系需走审批确认, 为高风险动作",
    "Budget.update": "部门期间预算额度编制与修改影响全局费用控制, 为 critical 仅真人动作",
    "Budget.adjustments": "预算追加/调减申请提交审批通过后才修改预算额度, 走高风险审批",
    "TwinDrift.resolve": (
        "数字孪生偏差纠偏(非钱账同步或钱账仅生成草稿)支持 24h 撤销, 为 Stage 5B medium 动作"
    ),
    "TwinDrift.accept": (
        "数字孪生偏差忽略确认(AI 禁忽略钱账偏差)支持 24h 撤销, 为 Stage 5B medium 动作"
    ),
    "TwinDrift.escalate": (
        "数字孪生偏差升级人工并通知来源上传人支持 24h 撤销, 为 Stage 5B medium 动作"
    ),
    "TwinSnapshot.create": "数字孪生只读全盘快照生成 SHA-256 哈希摘要, 零正式库写入",
    "TwinScenario.create": "基于快照派生推演副本草稿并禁用浮点参数, 零正式库写入",
    "TwinScenario.simulate": "推演沙箱隔离模拟动作与四维指标 diff 计算, 零正式库写入",
    "TwinScenario.promote": "推演结果转真实草稿逐条重验发起人权限与范围且绝不过账, 走高风险审批",
    "TwinScenario.archive": "推演场景归档冻结后续 simulate 与 promote 操作, 为低风险状态控制",
}

STAGE5B_MEDIUM_ACTIONS: frozenset[str] = frozenset(
    {
        "ExportRebateCase.documents",
        "TravelRequest.create",
        "TwinDrift.resolve",
        "TwinDrift.accept",
        "TwinDrift.escalate",
    }
)

# 全部正式业务表清单(含行项目与台账表), 用于验证 TwinScenario.simulate 零正式写入.
_FORMAL_BUSINESS_TABLES: tuple[type[Any], ...] = (
    AccountingPeriod,
    Budget,
    CashTransaction,
    Clearing,
    DemandFactor,
    EmployeeAdvance,
    ExpenseClaim,
    ExportRebateCase,
    InventoryDoc,
    InventoryDocLine,
    Listing,
    MappingRule,
    OpeningBatch,
    PurchaseOrder,
    PurchaseOrderLine,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    SalesOrder,
    SalesOrderLine,
    Settlement,
    SettlementLine,
    Sku,
    SkuCost,
    StockBalance,
    StockCount,
    StockCountLine,
    StockMovement,
    Store,
    Supplier,
    TravelRequest,
    VatMemoLine,
    VatReturn,
    Voucher,
    VoucherLine,
    Warehouse,
)


def _create_user_with_access(
    engine: Any,
    *,
    prefix: str,
    roles: tuple[str, ...],
    permissions: tuple[str, ...] = (),
    store_ids: list[UUID] | None = None,
    warehouse_ids: list[UUID] | None = None,
) -> tuple[UUID, str]:
    now = datetime.now(UTC)
    username = f"{prefix}-{uuid4().hex[:10]}"
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(
            session,
            username=username,
            password=_TEST_PASSWORD,
            roles=(),
        )
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for perm in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=perm,
                    effect="allow",
                    reason="p3 three-path regression test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        for store_id in store_ids or []:
            session.add(
                UserStoreGrant(
                    user_id=user.id,
                    store_id=store_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
        for wh_id in warehouse_ids or []:
            session.add(
                UserWarehouseGrant(
                    user_id=user.id,
                    warehouse_id=wh_id,
                    granted_by=user.id,
                    granted_at=now,
                )
            )
        return user.id, username


def _login_web_human(client: TestClient, username: str) -> str:
    """以真实网页会话(Cookie + CSRF)登录真人用户并清理依赖覆盖."""
    client.app.dependency_overrides.clear()
    client.cookies.clear()
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": _TEST_PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    csrf = client.cookies.get("crosserp_csrf")
    assert csrf is not None
    return str(csrf)


def _make_agent_principal(
    user_id: UUID,
    *,
    roles: tuple[str, ...],
    delegation_id: str,
    agent_id: str,
    is_subagent: bool = False,
) -> Principal:
    return Principal(
        user_id=user_id,
        roles=frozenset(roles),
        actor_type=ActorType.AGENT,
        agent_id=agent_id,
        on_behalf_of=user_id,
        delegation_id=delegation_id,
        run_id=f"run-{uuid4().hex[:8]}",
        is_subagent=is_subagent,
        channel="mcp",
    )


def _use_agent_principal(client: TestClient, monkeypatch: Any, principal: Principal) -> None:
    """切换到主/子智能体委托上下文(清除网页 Cookie 并绑定通行证身份)."""
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _use_human_principal(client: TestClient, monkeypatch: Any, principal: Principal) -> None:
    client.cookies.clear()
    client.app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(
        "crosserp.api.routers._platform_common.get_principal", lambda _req: principal
    )


def _seed_store(
    engine: Any,
    name: str,
    *,
    marketplace: str = "US",
    currency: str = "USD",
) -> Store:
    store = Store(
        id=uuid4(),
        platform="amazon",
        marketplace=marketplace,
        name=name,
        currency=currency,
        legal_entity="主体甲",
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(store)
        session.flush()
        session.expunge(store)
    return store


def _seed_warehouse(engine: Any, name: str, *, kind: str = "fba", country: str = "US") -> Warehouse:
    now = datetime.now(UTC)
    wh = Warehouse(
        id=uuid4(),
        name=name,
        kind=kind,
        country=country,
        owner="ops",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    with Session(engine, expire_on_commit=False) as session, session.begin():
        session.add(wh)
        session.flush()
        session.expunge(wh)
    return wh


def _add_workflow_rule(engine: Any, approval_type: str, approver_id: UUID) -> None:
    with Session(engine) as session, session.begin():
        existing = session.scalar(
            select(WorkflowRule).where(WorkflowRule.approval_type == approval_type)
        )
        if existing is not None:
            existing.enabled = True
            existing.steps_json = [{"kind": "specific_user", "userId": str(approver_id)}]
            existing.updated_at = datetime.now(UTC)
            return
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type=approval_type,
                version=1,
                steps_json=[{"kind": "specific_user", "userId": str(approver_id)}],
                enabled=True,
                updated_at=datetime.now(UTC),
            )
        )


def _disable_workflow_rule(engine: Any, approval_type: str) -> None:
    with Session(engine) as session, session.begin():
        existing = session.scalar(
            select(WorkflowRule).where(WorkflowRule.approval_type == approval_type)
        )
        if existing is not None:
            existing.enabled = False
            existing.updated_at = datetime.now(UTC)


def _assert_audit_entry(
    fresh: Session,
    *,
    request_id: str,
    action: str,
    entity_type: str,
    expected_actor_type: str,
    expected_on_behalf_of: UUID | None,
    expected_delegation_id: str | None,
    expected_is_subagent: bool,
) -> AuditLog:
    audit = fresh.scalar(
        select(AuditLog).where(
            AuditLog.request_id == request_id,
            AuditLog.action == action,
            AuditLog.target_type == entity_type,
        )
    )
    assert audit is not None, (
        f"未找到审计日志: request_id={request_id}, action={action}, target={entity_type}"
    )
    assert audit.actor_type == expected_actor_type
    expected_obo = None if expected_on_behalf_of is None else str(expected_on_behalf_of)
    assert audit.on_behalf_of == expected_obo
    assert audit.delegation_id == expected_delegation_id
    assert bool(audit.is_subagent) is expected_is_subagent
    assert audit.request_id == request_id
    return audit


def _assert_all_posted_vouchers_balanced(fresh: Session) -> None:
    """严格断言全库所有已过账/已冲销凭证均满足万分位 Decimal 借贷逐分相等."""
    vouchers = list(fresh.scalars(select(Voucher).where(Voucher.state.in_(("posted", "reversed")))))
    assert vouchers, "至少应存在一条已过账或已冲销凭证以验证借贷平衡红线"
    quant = Decimal("0.0001")
    for voucher in vouchers:
        lines = list(
            fresh.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == voucher.id)
                .order_by(VoucherLine.line_no.asc())
            )
        )
        assert lines, f"已过账凭证 {voucher.id} 缺少分录"
        debit_sum = Decimal("0.0000")
        credit_sum = Decimal("0.0000")
        for line in lines:
            debit_val = Decimal(line.debit).quantize(quant)
            credit_val = Decimal(line.credit).quantize(quant)
            assert debit_val >= Decimal("0.0000")
            assert credit_val >= Decimal("0.0000")
            assert (debit_val > 0) != (credit_val > 0), (
                f"凭证 {voucher.id} 第 {line.line_no} 行分录借贷方向非法"
            )
            debit_sum += debit_val
            credit_sum += credit_val
        assert debit_sum == credit_sum, (
            f"凭证 {voucher.id} 分录借贷不等: {debit_sum} != {credit_sum}"
        )
        assert Decimal(voucher.total_debit).quantize(quant) == debit_sum
        assert Decimal(voucher.total_credit).quantize(quant) == credit_sum
        assert voucher.docstatus in {1, 2}


def _assert_all_vouchers_balanced(fresh: Session) -> None:
    """严格断言全库所有凭证(含 draft/posted/reversed)均满足万分位 Decimal 借贷逐分相等."""
    vouchers = list(fresh.scalars(select(Voucher)))
    assert vouchers, "至少应存在一条凭证以验证借贷平衡红线"
    quant = Decimal("0.0001")
    for voucher in vouchers:
        lines = list(
            fresh.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == voucher.id)
                .order_by(VoucherLine.line_no.asc())
            )
        )
        assert lines, f"凭证 {voucher.id} 缺少分录"
        debit_sum = sum((Decimal(line.debit).quantize(quant) for line in lines), Decimal("0.0000"))
        credit_sum = sum(
            (Decimal(line.credit).quantize(quant) for line in lines), Decimal("0.0000")
        )
        assert debit_sum == credit_sum
        assert Decimal(voucher.total_debit).quantize(quant) == debit_sum
        assert Decimal(voucher.total_credit).quantize(quant) == credit_sum


def _cleanup_teardown_constraints(engine: Any) -> None:
    """全部业务断言完成后, 清理跨身份幂等表及 store_id=None 凭证以配合 0031/0061 降级回归."""
    with Session(engine) as session, session.begin():
        null_ids = list(session.scalars(select(Voucher.id).where(Voucher.store_id.is_(None))))
        if null_ids:
            session.execute(
                update(OpeningBatch)
                .where(OpeningBatch.voucher_id.in_(null_ids))
                .values(voucher_id=None)
            )
            session.execute(
                update(ExpenseClaim)
                .where(ExpenseClaim.voucher_id.in_(null_ids))
                .values(voucher_id=None)
            )
            session.execute(delete(VoucherLine).where(VoucherLine.voucher_id.in_(null_ids)))
            session.execute(delete(Voucher).where(Voucher.id.in_(null_ids)))
        session.execute(delete(ActionExecution))


def _formal_tables_fingerprint(session: Session) -> dict[str, tuple[int, str]]:
    """计算全部正式业务表的行数与内容 SHA-256 摘要, 用于校验推演零正式库写入."""
    snapshot: dict[str, tuple[int, str]] = {}
    for model in _FORMAL_BUSINESS_TABLES:
        rows = list(session.scalars(select(model).order_by(model.id.asc())))
        serialized: list[dict[str, Any]] = []
        for row in rows:
            item: dict[str, Any] = {}
            for col in model.__table__.columns:
                val = getattr(row, col.name)
                if isinstance(val, datetime):
                    item[col.name] = val.astimezone(UTC).isoformat()
                elif isinstance(val, date):
                    item[col.name] = val.isoformat()
                elif isinstance(val, (UUID, Decimal)):
                    item[col.name] = str(val)
                else:
                    item[col.name] = val
            serialized.append(item)
        digest = hashlib.sha256(
            json.dumps(serialized, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
        snapshot[model.__tablename__] = (len(rows), digest)
    return snapshot


# ==============================================================================
# 1. P3 写动作盘点 & 路径对齐校验
# ==============================================================================


def test_p3_write_actions_path_coverage_inventory(api_database: str) -> None:
    """硬断言 P3 全部 10 个路由模块的 46 个写动作及 Stage 5B 5 个 medium 动作 100% 登记."""
    app = create_app(api_database)
    try:
        p3_actions: set[str] = set()
        medium_actions_in_stage5b: set[str] = set()
        stage5b_modules = {
            tax,
            exp_claims_policies,
            exp_loans_trips_budgets,
            twin_state_drifts,
            twin_scenarios,
        }
        for mod in _P3_ROUTER_MODULES:
            for route in mod.router.routes:
                meta = getattr(route.endpoint, API_METADATA_KEY, None)
                if meta is None or meta.risk_tier == "none":
                    continue
                p3_actions.add(meta.action)
                if mod in stage5b_modules and meta.risk_tier == "medium":
                    medium_actions_in_stage5b.add(meta.action)

        openapi_actions: set[str] = set()
        for ops in app.openapi()["paths"].values():
            for method, operation in ops.items():
                if method in {"post", "put", "patch", "delete"}:
                    x_meta = operation.get("x-crosserp")
                    if x_meta is not None and x_meta["riskTier"] != "none":
                        openapi_actions.add(x_meta["action"])
    finally:
        app.state.database_engine.dispose()

    assert p3_actions.issubset(openapi_actions)
    assert len(p3_actions) == 46
    assert medium_actions_in_stage5b == STAGE5B_MEDIUM_ACTIONS
    for action, reason in P3_WRITE_ACTION_REASONS.items():
        assert isinstance(reason, str) and len(reason.strip()) >= 8, action
    assert p3_actions == set(P3_WRITE_ACTION_REASONS), (
        f"未登记={sorted(p3_actions - set(P3_WRITE_ACTION_REASONS))}, "
        f"多余={sorted(set(P3_WRITE_ACTION_REASONS) - p3_actions)}"
    )
    # P3 写动作(除期初导入复用 IngestBatch.create 外)均不与 P2 通用单行投射别名冲突.
    registered_projections = {
        action
        for _entity, action in ingest_project._ACTION_DEFINITIONS
        if action in {"SalesOrder.ingest", "TrackingEvent.ingest", "FreightCheck.billed"}
    }
    assert p3_actions.isdisjoint(registered_projections)


# ==============================================================================
# 2. 唯一写账出口 AST 扫描 + 未审批禁过账 403 + 借贷逐分平衡红线
# ==============================================================================


def test_p3_single_voucher_write_exit_ast_and_approval_balance_redlines(
    json_client: TestClient, api_engine: Any
) -> None:
    """AST 断言唯一写账出口, 验证未审批禁过账 403 与全库过账/冲销凭证万分位借贷平衡."""
    repo_src = Path(__file__).resolve().parents[2] / "src" / "crosserp"
    allowed_voucher_writers = {
        "ledger/write_service.py",
        "vouchers/service.py",
        "db/schema.py",
    }
    violations: list[str] = []

    for py_file in sorted(repo_src.rglob("*.py")):
        rel_path = py_file.relative_to(repo_src).as_posix()
        if rel_path in allowed_voucher_writers:
            continue
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func_node = node.func
                func_name = (
                    func_node.id
                    if isinstance(func_node, ast.Name)
                    else (func_node.attr if isinstance(func_node, ast.Attribute) else "")
                )
                if func_name in {"Voucher", "VoucherLine"}:
                    violations.append(f"{rel_path}:{node.lineno} 直接构造 {func_name}(")
                if func_name == "update" and node.args:
                    arg0 = node.args[0]
                    arg_name = (
                        arg0.id
                        if isinstance(arg0, ast.Name)
                        else (arg0.attr if isinstance(arg0, ast.Attribute) else "")
                    )
                    if arg_name in {"Voucher", "VoucherLine"}:
                        violations.append(f"{rel_path}:{node.lineno} 直接调用 update({arg_name})")
            elif isinstance(node, ast.Assign):
                val = node.value
                if isinstance(val, ast.Constant) and val.value in {"posted", "reversed"}:
                    for target in node.targets:
                        if isinstance(target, ast.Attribute) and target.attr == "state":
                            violations.append(
                                f"{rel_path}:{node.lineno} 直接赋值 .state = {val.value!r}"
                            )

    assert violations == [], f"发现绕开唯一写账出口的非法写账代码: {violations}"

    # 业务红线: 未审批禁过账 403 & 万分位借贷差 0.0001 拦截 422 & 过账/冲销借贷平衡
    store = _seed_store(api_engine, "红线校验店", currency="USD")
    initiator_id, initiator_name = _create_user_with_access(
        api_engine, prefix="gl-red-init", roles=(Role.ADMIN.value,)
    )
    approver_id, approver_name = _create_user_with_access(
        api_engine, prefix="gl-red-appr", roles=(Role.FINANCE.value,)
    )
    _add_workflow_rule(api_engine, "voucher", approver_id)

    now = datetime.now(UTC)
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        session.add(
            AccountingPeriod(
                period="2026-10",
                status="open",
                checklist_json=[],
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        session.add(
            ProfitSnapshot(
                id=uuid4(),
                period="2026-10",
                internal_sku="SKU-RED-1",
                store_id=store.id,
                revenue=Decimal("100.0000"),
                fees=Decimal("-10.0000"),
                refunds=Decimal("0.0000"),
                cogs=Decimal("30.0000"),
                freight=Decimal("5.0000"),
                ads=Decimal("5.0000"),
                profit=Decimal("50.0000"),
                currency="USD",
                calc_version="v1",
                inputs_hash="a" * 64,
                qty_sold=1,
                qty_refunded=0,
                qty_net=1,
                promotion=Decimal("0"),
                ads_included=True,
                status="ok",
            )
        )
        draft_v = create_balanced_voucher_draft(
            session,
            store_id=store.id,
            period="2026-10",
            source_type="manual",
            source_id="redline-direct-1",
            currency="USD",
            origin="human",
            created_by=str(initiator_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=(
                VoucherLineDraft(
                    1,
                    "platform_receivable",
                    "1122",
                    "应收",
                    Decimal("12.3456"),
                    Decimal("0"),
                    "d",
                    "s",
                ),
                VoucherLineDraft(
                    2, "sales_revenue", "6001", "收入", Decimal("0"), Decimal("12.3456"), "c", "s"
                ),
            ),
            allow_closed_period=False,
            provenance_json=None,
        )
        draft_v_id = draft_v.id

    # 未审批调用唯一写账过账出口必须抛出 403 FORBIDDEN 且不改 state
    with Session(api_engine) as session:
        with pytest.raises(APIError) as exc_none:
            post_approved_voucher(
                session, voucher_id=draft_v_id, approval=None, allow_closed_period=False
            )
        assert exc_none.value.status_code == 403
        assert exc_none.value.code is ErrorCode.FORBIDDEN

        for bad_state in ("pending", "rejected"):
            bad_app = Approval(
                id=uuid4(),
                target_type="Voucher",
                target_id=str(draft_v_id),
                approval_type="voucher",
                risk_tier="high",
                requested_by=str(initiator_id),
                requested_at=now,
                state=bad_state,
                payload_hash="c" * 64,
                resolution={},
            )
            with pytest.raises(APIError) as exc_bad:
                post_approved_voucher(
                    session,
                    voucher_id=draft_v_id,
                    approval=bad_app,
                    allow_closed_period=False,
                )
            assert exc_bad.value.status_code == 403
            assert exc_bad.value.code is ErrorCode.FORBIDDEN

    # 通过 HTTP 验证借贷差 0.0001 拒绝 422, 审批过账后与冲销过账均逐分平衡
    csrf_init = _login_web_human(json_client, initiator_name)
    unbalanced = json_client.patch(
        f"/api/v1/finance/vouchers/{draft_v_id}",
        json={
            "expectedVersion": 1,
            "lines": [
                {
                    "accountKey": "platform_receivable",
                    "debit": {"amountMinor": 10001, "currency": "USD"},
                    "credit": {"amountMinor": 0, "currency": "USD"},
                },
                {
                    "accountKey": "sales_revenue",
                    "debit": {"amountMinor": 0, "currency": "USD"},
                    "credit": {"amountMinor": 10000, "currency": "USD"},
                },
            ],
        },
        headers={"X-CSRF-Token": csrf_init, "Idempotency-Key": "red-unbal-1"},
    )
    assert unbalanced.status_code == 422
    assert unbalanced.json()["code"] == "LEDGER_UNBALANCED"

    sub_resp = json_client.post(
        f"/api/v1/finance/vouchers/{draft_v_id}/submit",
        json={"expectedVersion": 1, "comment": "红线过账"},
        headers={"X-CSRF-Token": csrf_init, "Idempotency-Key": "red-sub-1"},
    )
    assert sub_resp.status_code == 200, sub_resp.text
    app_id = sub_resp.json()["approvalId"]

    csrf_appr = _login_web_human(json_client, approver_name)
    dec_resp = json_client.post(
        f"/api/v1/approvals/{app_id}/decide",
        json={"decision": "approve", "comment": "批准过账"},
        headers={"X-CSRF-Token": csrf_appr, "Idempotency-Key": "red-dec-1"},
    )
    assert dec_resp.status_code == 200, dec_resp.text

    csrf_init = _login_web_human(json_client, initiator_name)
    rev_resp = json_client.post(
        f"/api/v1/finance/vouchers/{draft_v_id}/reverse",
        json={"targetPeriod": "2026-10", "reason": "红线冲销"},
        headers={"X-CSRF-Token": csrf_init, "Idempotency-Key": "red-rev-1"},
    )
    assert rev_resp.status_code == 200, rev_resp.text
    rev_id = UUID(rev_resp.json()["id"])

    sub_rev = json_client.post(
        f"/api/v1/finance/vouchers/{rev_id}/submit",
        json={"expectedVersion": 1, "comment": "红字冲销过账"},
        headers={"X-CSRF-Token": csrf_init, "Idempotency-Key": "red-rev-sub-1"},
    )
    assert sub_rev.status_code == 200, sub_rev.text
    rev_app_id = sub_rev.json()["approvalId"]

    csrf_appr = _login_web_human(json_client, approver_name)
    dec_rev = json_client.post(
        f"/api/v1/approvals/{rev_app_id}/decide",
        json={"decision": "approve", "comment": "批准冲销"},
        headers={"X-CSRF-Token": csrf_appr, "Idempotency-Key": "red-rev-dec-1"},
    )
    assert dec_rev.status_code == 200, dec_rev.text

    with Session(api_engine) as fresh:
        orig_row = fresh.get(Voucher, draft_v_id)
        rev_row = fresh.get(Voucher, rev_id)
        assert orig_row is not None and orig_row.state == "reversed" and orig_row.docstatus == 2
        assert rev_row is not None and rev_row.state == "posted" and rev_row.docstatus == 1
        assert orig_row.reversed_by_voucher_id == rev_row.id
        _assert_all_posted_vouchers_balanced(fresh)
        assert verify_chain(fresh).ok


# ==============================================================================
# 3. 总账凭证 & 期初建账导入路径三态(Human / Main Agent / Subagent)一致性
# ==============================================================================


def test_p3_gl_voucher_and_opening_import_three_paths_consistency(
    json_client: TestClient, api_engine: Any, monkeypatch: Any
) -> None:
    """校验总账凭证与期初导入路径在网页真人、主智能体与子智能体上的一致性、幂等与审计链."""
    store_ok = _seed_store(api_engine, "总账允许店", currency="USD")
    store_oob = _seed_store(api_engine, "总账越界店", currency="USD")
    wh_ok = _seed_warehouse(api_engine, "期初允许仓", kind="domestic", country="CN")

    now = datetime.now(UTC)
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        session.add(
            AccountingPeriod(
                period="2026-10",
                status="open",
                checklist_json=[],
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        for st in (store_ok, store_oob):
            session.add(
                ProfitSnapshot(
                    id=uuid4(),
                    period="2026-10",
                    internal_sku=f"SKU-{st.name}",
                    store_id=st.id,
                    revenue=Decimal("200.0000"),
                    fees=Decimal("-20.0000"),
                    refunds=Decimal("0.0000"),
                    cogs=Decimal("80.0000"),
                    freight=Decimal("10.0000"),
                    ads=Decimal("10.0000"),
                    profit=Decimal("80.0000"),
                    currency="USD",
                    calc_version="v1",
                    inputs_hash="a" * 64,
                    qty_sold=4,
                    qty_refunded=0,
                    qty_net=4,
                    promotion=Decimal("0"),
                    ads_included=True,
                    status="ok",
                )
            )

    fin_id, fin_name = _create_user_with_access(
        api_engine,
        prefix="p3-gl-fin",
        roles=(Role.FINANCE.value,),
        permissions=(
            "journal_entry:read",
            "journal_entry:create",
            "journal_entry:write",
            "journal_entry:submit",
            "journal_entry:export",
            "approval:create",
        ),
        store_ids=[store_ok.id],
        warehouse_ids=[wh_ok.id],
    )
    approver_id, approver_name = _create_user_with_access(
        api_engine,
        prefix="p3-gl-appr",
        roles=(Role.ADMIN.value,),
    )
    _viewer_id, viewer_name = _create_user_with_access(
        api_engine, prefix="p3-gl-viewer", roles=(Role.VIEWER.value,)
    )

    with Session(api_engine) as session, session.begin():
        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="p3-gl-fin-store-scope",
                role_id=None,
                entity="Voucher",
                scope_type="storeIds",
                values=[str(store_ok.id)],
                updated_by=fin_id,
                updated_at=now,
            )
        )

    main_agent = _make_agent_principal(
        fin_id,
        roles=(Role.FINANCE.value,),
        delegation_id="dlg-gl-main-001",
        agent_id="p3-gl-main-agent",
        is_subagent=False,
    )
    sub_agent = _make_agent_principal(
        fin_id,
        roles=(Role.FINANCE.value,),
        delegation_id="dlg-gl-sub-001",
        agent_id="p3-gl-sub-agent",
        is_subagent=True,
    )

    # 1. Voucher.from_profit 幂等隔离与 AI 待确认门控:
    # Human 直接生草稿; Main Agent / Subagent 共用同键互不可见且进入 awaiting_initiator
    shared_idem_key = "p3-gl-shared-from-profit"

    csrf_h = _login_web_human(json_client, fin_name)
    r_h = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": str(store_ok.id), "period": "2026-10"},
        headers={
            "X-CSRF-Token": csrf_h,
            "Idempotency-Key": shared_idem_key,
            "X-Request-ID": "req-gl-fp-h",
        },
    )
    assert r_h.status_code == 200, r_h.text
    assert r_h.json()["status"] == "draft"
    assert r_h.json()["applied"] is True
    v_h_id = UUID(r_h.json()["id"])

    _use_agent_principal(json_client, monkeypatch, main_agent)
    r_m = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": str(store_ok.id), "period": "2026-10"},
        headers={"Idempotency-Key": shared_idem_key, "X-Request-ID": "req-gl-fp-m"},
    )
    assert r_m.status_code == 200, r_m.text
    assert r_m.json()["state"] == "awaiting_initiator"
    assert r_m.json()["applied"] is False

    _use_agent_principal(json_client, monkeypatch, sub_agent)
    r_s = json_client.post(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": str(store_ok.id), "period": "2026-10"},
        headers={"Idempotency-Key": shared_idem_key, "X-Request-ID": "req-gl-fp-s"},
    )
    assert r_s.status_code == 200, r_s.text
    assert r_s.json()["state"] == "awaiting_initiator"
    assert r_s.json()["applied"] is False
    assert r_s.json()["approvalId"] != r_m.json()["approvalId"]

    # 2. 有审批流时, 三类主体提交 Voucher.submit 均进入 pending, 批准后一致过账
    with Session(api_engine) as session, session.begin():
        draft_lines = (
            VoucherLineDraft(
                1, "platform_receivable", "1122", "应收", Decimal("100"), Decimal("0"), "d", "s"
            ),
            VoucherLineDraft(
                2, "sales_revenue", "6001", "收入", Decimal("0"), Decimal("100"), "c", "s"
            ),
        )
        v_m = create_balanced_voucher_draft(
            session,
            store_id=store_ok.id,
            period="2026-10",
            source_type="manual",
            source_id="3p-m-1",
            currency="USD",
            origin="human",
            created_by=str(fin_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=draft_lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v_s = create_balanced_voucher_draft(
            session,
            store_id=store_ok.id,
            period="2026-10",
            source_type="manual",
            source_id="3p-s-1",
            currency="USD",
            origin="human",
            created_by=str(fin_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=draft_lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v2_h = create_balanced_voucher_draft(
            session,
            store_id=store_ok.id,
            period="2026-10",
            source_type="manual",
            source_id="3p-2h-1",
            currency="USD",
            origin="human",
            created_by=str(fin_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=draft_lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v2_m = create_balanced_voucher_draft(
            session,
            store_id=store_ok.id,
            period="2026-10",
            source_type="manual",
            source_id="3p-2m-1",
            currency="USD",
            origin="human",
            created_by=str(fin_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=draft_lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v2_s = create_balanced_voucher_draft(
            session,
            store_id=store_ok.id,
            period="2026-10",
            source_type="manual",
            source_id="3p-2s-1",
            currency="USD",
            origin="human",
            created_by=str(fin_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=draft_lines,
            allow_closed_period=False,
            provenance_json=None,
        )
        v_m_id, v_s_id = v_m.id, v_s.id
        v2_h_id, v2_m_id, v2_s_id = v2_h.id, v2_m.id, v2_s.id

    _add_workflow_rule(api_engine, "voucher", approver_id)
    csrf_h = _login_web_human(json_client, fin_name)
    pend_h = json_client.post(
        f"/api/v1/finance/vouchers/{v_h_id}/submit",
        json={"expectedVersion": 1},
        headers={"X-CSRF-Token": csrf_h, "Idempotency-Key": "p3-gl-pend-h"},
    )
    assert pend_h.status_code == 200, pend_h.text
    assert pend_h.json()["state"] == "pending"

    _use_agent_principal(json_client, monkeypatch, main_agent)
    pend_m = json_client.post(
        f"/api/v1/finance/vouchers/{v_m_id}/submit",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "p3-gl-pend-m"},
    )
    assert pend_m.status_code == 200, pend_m.text
    assert pend_m.json()["state"] == "pending"

    _use_agent_principal(json_client, monkeypatch, sub_agent)
    pend_s = json_client.post(
        f"/api/v1/finance/vouchers/{v_s_id}/submit",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "p3-gl-pend-s"},
    )
    assert pend_s.status_code == 200, pend_s.text
    assert pend_s.json()["state"] == "pending"

    csrf_appr = _login_web_human(json_client, approver_name)
    for app_id in (
        pend_h.json()["approvalId"],
        pend_m.json()["approvalId"],
        pend_s.json()["approvalId"],
    ):
        dec = json_client.post(
            f"/api/v1/approvals/{app_id}/decide",
            json={"decision": "approve", "comment": "同意过账"},
            headers={"X-CSRF-Token": csrf_appr},
        )
        assert dec.status_code == 200, dec.text

    # 3. 关闭审批规则后测试 Voucher.submit 双轨:
    # Human 直接 auto_effective 过账; Main Agent / Subagent 进入 awaiting_initiator 需真人确认过账
    _disable_workflow_rule(api_engine, "voucher")
    csrf_h = _login_web_human(json_client, fin_name)
    sub_h = json_client.post(
        f"/api/v1/finance/vouchers/{v2_h_id}/submit",
        json={"expectedVersion": 1},
        headers={
            "X-CSRF-Token": csrf_h,
            "Idempotency-Key": "p3-gl-sub-same",
            "X-Request-ID": "req-gl-sub-h",
        },
    )
    assert sub_h.status_code == 200, sub_h.text
    assert sub_h.json()["applied"] is True
    assert sub_h.json()["state"] == "auto_effective"

    _use_agent_principal(json_client, monkeypatch, main_agent)
    sub_m = json_client.post(
        f"/api/v1/finance/vouchers/{v2_m_id}/submit",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "p3-gl-sub-same", "X-Request-ID": "req-gl-sub-m"},
    )
    assert sub_m.status_code == 200, sub_m.text
    assert sub_m.json()["applied"] is False
    assert sub_m.json()["state"] == "awaiting_initiator"

    _use_agent_principal(json_client, monkeypatch, sub_agent)
    sub_s = json_client.post(
        f"/api/v1/finance/vouchers/{v2_s_id}/submit",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "p3-gl-sub-same", "X-Request-ID": "req-gl-sub-s"},
    )
    assert sub_s.status_code == 200, sub_s.text
    assert sub_s.json()["applied"] is False
    assert sub_s.json()["state"] == "awaiting_initiator"

    # 发起人本人确认 Main Agent 与 Subagent 提交的凭证
    csrf_h = _login_web_human(json_client, fin_name)
    for app_id in (sub_m.json()["approvalId"], sub_s.json()["approvalId"]):
        cf = json_client.post(
            f"/api/v1/approvals/{app_id}/initiator-confirm",
            json={"confirmed": True},
            headers={"X-CSRF-Token": csrf_h},
        )
        assert cf.status_code == 200, cf.text
        assert cf.json()["status"] == "initiator_confirmed"

    # 3. 拒绝码一致性: 越界店铺 403 DATA_SCOPE_DENIED, 无权限 viewer 404, critical 导出 AI 403
    for actor_kind, setup_fn in (
        ("human", lambda: _login_web_human(json_client, fin_name)),
        ("main", lambda: _use_agent_principal(json_client, monkeypatch, main_agent)),
        ("sub", lambda: _use_agent_principal(json_client, monkeypatch, sub_agent)),
    ):
        token = setup_fn()
        headers = {"X-CSRF-Token": token} if actor_kind == "human" else {}
        oob_resp = json_client.post(
            "/api/v1/finance/vouchers/from-profit",
            json={"storeId": str(store_oob.id), "period": "2026-10"},
            headers={**headers, "Idempotency-Key": f"gl-oob-{actor_kind}"},
        )
        assert oob_resp.status_code == 403
        assert oob_resp.json()["code"] == "DATA_SCOPE_DENIED"
        if actor_kind != "human":
            exp_ai = json_client.post(
                f"/api/v1/finance/vouchers/{v_h_id}/exports",
                json={"targetId": "kingdee_xlsx"},
                headers={"Idempotency-Key": f"gl-exp-{actor_kind}"},
            )
            assert exp_ai.status_code == 403
            assert exp_ai.json()["code"] == "AI_AUTONOMY_CAPPED"

    csrf_viewer = _login_web_human(json_client, viewer_name)
    assert (
        json_client.post(
            "/api/v1/finance/vouchers/from-profit",
            json={"storeId": str(store_ok.id), "period": "2026-10"},
            headers={"X-CSRF-Token": csrf_viewer, "Idempotency-Key": "gl-viewer-1"},
        ).status_code
        == 404
    )

    # 4. 期初建账导入路径: CSV 导入 -> AI 试算(low) -> AI 启用被拒 403 -> 真人启用过账
    csv_opening = (
        "rowType,accountKey,side,amount,currency,warehouseId,internalSku,qty,lotNo\n"
        "balance,inventory,debit,300.0000,CNY,,,,\n"
        "balance,opening_equity,credit,300.0000,CNY,,,,\n"
        f"stock,,,300.0000,,{wh_ok.id},SKU-OPEN-3P,15,LOT-3P-01\n"
    ).encode()

    # 清除 Voucher 范围限制以便期初导入后跨模块验证(期初不绑定单店)
    with Session(api_engine) as session, session.begin():
        session.query(IamDataScopeRule).filter(
            IamDataScopeRule.name == "p3-gl-fin-store-scope"
        ).delete()

    _use_agent_principal(json_client, monkeypatch, sub_agent)
    imp_sub = json_client.post(
        "/api/v1/accounting/opening/imports",
        data={"meta": json.dumps({"asOf": "2026-10-31", "period": "2026-10"})},
        files={"file": ("opening_sub.csv", csv_opening, "text/csv")},
        headers={"Idempotency-Key": "open-imp-sub-1", "X-Request-ID": "req-open-imp-sub"},
    )
    assert imp_sub.status_code == 201, imp_sub.text
    # IngestBatch.create 为 high 风险, Subagent 提交进入 awaiting_initiator
    assert imp_sub.json()["applied"] is False
    assert imp_sub.json()["state"] == "awaiting_initiator"
    imp_app_id = imp_sub.json()["approvalId"]

    csrf_h = _login_web_human(json_client, fin_name)
    cf_imp = json_client.post(
        f"/api/v1/approvals/{imp_app_id}/initiator-confirm",
        json={"confirmed": True},
        headers={"X-CSRF-Token": csrf_h},
    )
    assert cf_imp.status_code == 200, cf_imp.text

    batches = json_client.get("/api/v1/accounting/opening?period=2026-10")
    assert batches.status_code == 200
    opening_id = batches.json()["items"][0]["id"]

    # Main Agent 执行试算(low 风险直接生效)
    _use_agent_principal(json_client, monkeypatch, main_agent)
    trial_m = json_client.post(
        "/api/v1/accounting/opening/trial",
        json={"openingId": opening_id},
        headers={"Idempotency-Key": "open-trial-m", "X-Request-ID": "req-open-trial-m"},
    )
    assert trial_m.status_code == 200, trial_m.text
    assert trial_m.json()["balanced"] is True

    # Main Agent / Subagent 执行期初启用(critical)均返回 403 AI_AUTONOMY_CAPPED
    for actor_p, tag in ((main_agent, "m"), (sub_agent, "s")):
        _use_agent_principal(json_client, monkeypatch, actor_p)
        act_ai = json_client.post(
            "/api/v1/accounting/opening/activate",
            json={"openingId": opening_id},
            headers={"Idempotency-Key": f"open-act-ai-{tag}"},
        )
        assert act_ai.status_code == 403
        assert act_ai.json()["code"] == "AI_AUTONOMY_CAPPED"

    # 真人启用期初 -> 生成并过账期初凭证 + 写入期初库存结存
    csrf_h = _login_web_human(json_client, fin_name)
    act_h = json_client.post(
        "/api/v1/accounting/opening/activate",
        json={"openingId": opening_id},
        headers={
            "X-CSRF-Token": csrf_h,
            "Idempotency-Key": "open-act-h",
            "X-Request-ID": "req-open-act-h",
        },
    )
    assert act_h.status_code == 200, act_h.text
    assert act_h.json()["status"] == "activated"

    with Session(api_engine) as fresh:
        for vid in (v_h_id, v_m_id, v_s_id, v2_h_id, v2_m_id, v2_s_id):
            v_row = fresh.get(Voucher, vid)
            assert v_row is not None and v_row.state == "posted"
        _assert_all_posted_vouchers_balanced(fresh)
        assert verify_chain(fresh).ok
        _assert_audit_entry(
            fresh,
            request_id="req-gl-fp-h",
            action="Voucher.from_profit",
            entity_type="Voucher",
            expected_actor_type="human",
            expected_on_behalf_of=None,
            expected_delegation_id=None,
            expected_is_subagent=False,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-gl-fp-m",
            action="Voucher.from_profit",
            entity_type="Voucher",
            expected_actor_type="agent",
            expected_on_behalf_of=fin_id,
            expected_delegation_id="dlg-gl-main-001",
            expected_is_subagent=False,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-gl-fp-s",
            action="Voucher.from_profit",
            entity_type="Voucher",
            expected_actor_type="agent",
            expected_on_behalf_of=fin_id,
            expected_delegation_id="dlg-gl-sub-001",
            expected_is_subagent=True,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-open-trial-m",
            action="OpeningBatch.trial",
            entity_type="OpeningBatch",
            expected_actor_type="agent",
            expected_on_behalf_of=fin_id,
            expected_delegation_id="dlg-gl-main-001",
            expected_is_subagent=False,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-open-act-h",
            action="OpeningBatch.activate",
            entity_type="OpeningBatch",
            expected_actor_type="human",
            expected_on_behalf_of=None,
            expected_delegation_id=None,
            expected_is_subagent=False,
        )

    _cleanup_teardown_constraints(api_engine)


# ==============================================================================
# 4. 资金异常打标、结算导入清分与核销过账一致性
# ==============================================================================


def test_p3_funds_settlement_import_issue_tag_and_clearing_consistency(
    json_client: TestClient, api_engine: Any, monkeypatch: Any
) -> None:
    """结合结算导入批次校验 ReconIssue.tag / Settlement.split_draft_voucher / Clearing.submit."""
    store_ok = _seed_store(api_engine, "资金允许店", currency="USD")
    store_oob = _seed_store(api_engine, "资金越界店", currency="USD")

    admin_id, admin_name = _create_user_with_access(
        api_engine,
        prefix="p3-funds-adm",
        roles=(Role.ADMIN.value,),
        permissions=("sku.cost:read",),
        store_ids=[store_ok.id],
    )
    _viewer_id, viewer_name = _create_user_with_access(
        api_engine, prefix="p3-funds-viewer", roles=(Role.VIEWER.value,)
    )

    now = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        session.add(
            AccountingPeriod(
                period="2026-10",
                status="open",
                checklist_json=[],
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        session.add(
            MappingRule(
                id=uuid4(),
                rule_key=f"fee-{uuid4().hex[:8]}",
                rule_version="v1",
                kind="fee",
                body_json={
                    "amountType": "ItemPrice",
                    "amountDescription": "Principal",
                    "feeCategory": "principal",
                },
                status="active",
                verified=True,
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            FxRateDaily(
                id=uuid4(),
                rate_date=date(2026, 10, 10),
                from_ccy="USD",
                to_ccy="CNY",
                rate_num=71,
                rate_den=10,
                source="manual",
                status="approved",
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            FxRateDaily(
                id=uuid4(),
                rate_date=date(2026, 10, 12),
                from_ccy="USD",
                to_ccy="CNY",
                rate_num=72,
                rate_den=10,
                source="manual",
                status="approved",
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            FxRate(
                id=uuid4(),
                period="2026-10",
                from_ccy="USD",
                to_ccy="CNY",
                rate=Decimal("7.1000"),
                source="manual",
            )
        )
        imp_batch = ImportBatch(
            id=uuid4(),
            connector_id="amazon_settlement",
            connector_version="v1",
            file_name="p3-settle-import.csv",
            file_sha256=uuid4().hex + uuid4().hex,
            imported_at=now,
            row_count=3,
            status="projected",
            error_count=0,
            source="file",
            kind="settlement",
            created_by=admin_id,
        )
        session.add(imp_batch)
        session.flush()

        issue_h = Issue(
            kind="AMOUNT_MISMATCH",
            severity="warning",
            detail_json={"store_id": str(store_ok.id), "batch_id": str(imp_batch.id)},
            status="open",
            created_at=now,
        )
        issue_m = Issue(
            kind="AMOUNT_MISMATCH",
            severity="warning",
            detail_json={"store_id": str(store_ok.id), "batch_id": str(imp_batch.id)},
            status="open",
            created_at=now,
        )
        issue_s = Issue(
            kind="AMOUNT_MISMATCH",
            severity="warning",
            detail_json={"store_id": str(store_ok.id), "batch_id": str(imp_batch.id)},
            status="open",
            created_at=now,
        )
        issue_oob = Issue(
            kind="AMOUNT_MISMATCH",
            severity="error",
            detail_json={"store_id": str(store_oob.id), "batch_id": str(imp_batch.id)},
            status="open",
            created_at=now,
        )
        session.add_all([issue_h, issue_m, issue_s, issue_oob])

        settle_clr = Settlement(
            id=uuid4(),
            store_id=store_ok.id,
            platform="amazon",
            external_id="STL-3P-CLR-1",
            period_start=now,
            period_end=now,
            total=Decimal("100.0000"),
            currency="USD",
            source_batch_id=imp_batch.id,
        )
        settle_sub = Settlement(
            id=uuid4(),
            store_id=store_ok.id,
            platform="amazon",
            external_id="STL-3P-SUB-1",
            period_start=now,
            period_end=now,
            total=Decimal("50.0000"),
            currency="USD",
            source_batch_id=imp_batch.id,
        )
        session.add_all([settle_clr, settle_sub])
        session.flush()
        session.add_all(
            [
                SettlementLine(
                    id=uuid4(),
                    settlement_id=settle_clr.id,
                    transaction_type="Order",
                    amount_type="ItemPrice",
                    amount_description="Principal",
                    amount=Decimal("100.0000"),
                ),
                SettlementLine(
                    id=uuid4(),
                    settlement_id=settle_sub.id,
                    transaction_type="Order",
                    amount_type="ItemPrice",
                    amount_description="Principal",
                    amount=Decimal("50.0000"),
                ),
            ]
        )
        cash_clr = CashTransaction(
            id=uuid4(),
            store_id=store_ok.id,
            account_id="BANK-USD-1",
            currency="USD",
            amount=Decimal("100.0000"),
            base_amount=Decimal("720.0000"),
            value_date=date(2026, 10, 12),
            counterparty="Amazon Payout",
            reference_no="PAYOUT-STL-3P-CLR-1",
            status="unmatched",
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        cash_sub = CashTransaction(
            id=uuid4(),
            store_id=store_ok.id,
            account_id="BANK-USD-1",
            currency="USD",
            amount=Decimal("50.0000"),
            base_amount=Decimal("360.0000"),
            value_date=date(2026, 10, 12),
            counterparty="Amazon Payout 2",
            reference_no="PAYOUT-STL-3P-SUB-1",
            status="unmatched",
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        session.add_all([cash_clr, cash_sub])
        session.flush()

        for entity_name in ("ReconIssue", "Settlement", "Clearing"):
            session.add(
                IamDataScopeRule(
                    id=uuid4(),
                    name=f"p3-funds-{entity_name}-{uuid4().hex[:6]}",
                    role_id=None,
                    entity=entity_name,
                    scope_type="storeIds",
                    values=[str(store_ok.id)],
                    updated_by=admin_id,
                    updated_at=now,
                )
            )
        issue_h_id, issue_m_id, issue_s_id, issue_oob_id = (
            issue_h.id,
            issue_m.id,
            issue_s.id,
            issue_oob.id,
        )
        settle_clr_id, settle_sub_id = settle_clr.id, settle_sub.id
        cash_clr_id, cash_sub_id = cash_clr.id, cash_sub.id

    main_agent = _make_agent_principal(
        admin_id,
        roles=(Role.ADMIN.value,),
        delegation_id="dlg-funds-main-001",
        agent_id="p3-funds-main",
        is_subagent=False,
    )
    sub_agent = _make_agent_principal(
        admin_id,
        roles=(Role.ADMIN.value,),
        delegation_id="dlg-funds-sub-001",
        agent_id="p3-funds-sub",
        is_subagent=True,
    )

    # 1. ReconIssue.tag (low 风险): Human / Main Agent / Subagent 一致生效 + 越界 403 + 幂等隔离
    for actor_tag, iid, setup_fn, req_id in (
        ("human", issue_h_id, lambda: _login_web_human(json_client, admin_name), "req-tag-h"),
        (
            "main",
            issue_m_id,
            lambda: _use_agent_principal(json_client, monkeypatch, main_agent),
            "req-tag-m",
        ),
        (
            "sub",
            issue_s_id,
            lambda: _use_agent_principal(json_client, monkeypatch, sub_agent),
            "req-tag-s",
        ),
    ):
        tok = setup_fn()
        hdrs = {"X-CSRF-Token": tok} if actor_tag == "human" else {}
        resp = json_client.post(
            f"/api/v1/finance/issues/{iid}/tag",
            json={"tags": ["fee_spike", "fx_gap"], "expectedVersion": 0},
            headers={**hdrs, "Idempotency-Key": "p3-tag-shared", "X-Request-ID": req_id},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "tagged"
        assert resp.json()["tags"] == ["fee_spike", "fx_gap"]

        oob = json_client.post(
            f"/api/v1/finance/issues/{issue_oob_id}/tag",
            json={"tags": ["fee_spike"]},
            headers={**hdrs, "Idempotency-Key": f"p3-tag-oob-{actor_tag}"},
        )
        assert oob.status_code == 403
        assert oob.json()["code"] == "DATA_SCOPE_DENIED"

    csrf_v = _login_web_human(json_client, viewer_name)
    assert (
        json_client.post(
            f"/api/v1/finance/issues/{issue_h_id}/tag",
            json={"tags": ["fee_spike"]},
            headers={"X-CSRF-Token": csrf_v, "Idempotency-Key": "p3-tag-viewer"},
        ).status_code
        == 404
    )

    # 2. Settlement.split_draft_voucher & Clearing.submit (Human 自动过账 vs Subagent 双轨确认)
    csrf_h = _login_web_human(json_client, admin_name)
    split_h = json_client.post(
        f"/api/v1/finance/settlements/{settle_clr_id}/split/draft-voucher",
        json={"expectedVersion": 0},
        headers={
            "X-CSRF-Token": csrf_h,
            "Idempotency-Key": "p3-split-shared",
            "X-Request-ID": "req-split-h",
        },
    )
    assert split_h.status_code == 200, split_h.text
    assert split_h.json()["applied"] is True

    clr_h = json_client.post(
        "/api/v1/finance/clearing/submit",
        json={"settlementId": str(settle_clr_id), "cashTxnIds": [str(cash_clr_id)]},
        headers={
            "X-CSRF-Token": csrf_h,
            "Idempotency-Key": "p3-clr-shared",
            "X-Request-ID": "req-clr-h",
        },
    )
    assert clr_h.status_code == 200, clr_h.text
    assert clr_h.json()["status"] == "posted"

    _use_agent_principal(json_client, monkeypatch, sub_agent)
    split_s = json_client.post(
        f"/api/v1/finance/settlements/{settle_sub_id}/split/draft-voucher",
        json={"expectedVersion": 0},
        headers={"Idempotency-Key": "p3-split-shared", "X-Request-ID": "req-split-s"},
    )
    assert split_s.status_code == 200, split_s.text
    assert split_s.json()["applied"] is False
    assert split_s.json()["state"] == "awaiting_initiator"

    csrf_h = _login_web_human(json_client, admin_name)
    cf_split = json_client.post(
        f"/api/v1/approvals/{split_s.json()['approvalId']}/initiator-confirm",
        json={"confirmed": True},
        headers={"X-CSRF-Token": csrf_h},
    )
    assert cf_split.status_code == 200, cf_split.text

    _use_agent_principal(json_client, monkeypatch, sub_agent)
    clr_s = json_client.post(
        "/api/v1/finance/clearing/submit",
        json={"settlementId": str(settle_sub_id), "cashTxnIds": [str(cash_sub_id)]},
        headers={"Idempotency-Key": "p3-clr-shared", "X-Request-ID": "req-clr-s"},
    )
    assert clr_s.status_code == 200, clr_s.text
    assert clr_s.json()["applied"] is False
    assert clr_s.json()["state"] == "awaiting_initiator"

    csrf_h = _login_web_human(json_client, admin_name)
    cf_clr = json_client.post(
        f"/api/v1/approvals/{clr_s.json()['approvalId']}/initiator-confirm",
        json={"confirmed": True},
        headers={"X-CSRF-Token": csrf_h},
    )
    assert cf_clr.status_code == 200, cf_clr.text

    with Session(api_engine) as fresh:
        assert fresh.get(CashTransaction, cash_clr_id).status == "matched"  # type: ignore[union-attr]
        assert fresh.get(CashTransaction, cash_sub_id).status == "matched"  # type: ignore[union-attr]
        _assert_all_posted_vouchers_balanced(fresh)
        assert verify_chain(fresh).ok
        _assert_audit_entry(
            fresh,
            request_id="req-tag-h",
            action="ReconIssue.tag",
            entity_type="ReconIssue",
            expected_actor_type="human",
            expected_on_behalf_of=None,
            expected_delegation_id=None,
            expected_is_subagent=False,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-tag-m",
            action="ReconIssue.tag",
            entity_type="ReconIssue",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-funds-main-001",
            expected_is_subagent=False,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-tag-s",
            action="ReconIssue.tag",
            entity_type="ReconIssue",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-funds-sub-001",
            expected_is_subagent=True,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-clr-s",
            action="Clearing.submit",
            entity_type="Clearing",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-funds-sub-001",
            expected_is_subagent=True,
        )

    with Session(api_engine) as session, session.begin():
        session.execute(delete(ActionExecution))


# ==============================================================================
# 5. 费用报销提交 & 税务双路径一致性
# ==============================================================================


def test_p3_expense_claim_and_tax_dual_path_consistency(
    json_client: TestClient, api_engine: Any, monkeypatch: Any
) -> None:
    """校验 ExpenseClaim.create/submit/pay 与 VatReturn.submit 在真人/主/子智能体下的一致性."""
    emp_id, emp_name = _create_user_with_access(
        api_engine,
        prefix="p3-exp-emp",
        roles=("employee",),
        permissions=("expense_claim:submit", "approval:create"),
    )
    other_emp_id, _ = _create_user_with_access(
        api_engine, prefix="p3-exp-other", roles=("employee",)
    )
    approver_id, approver_name = _create_user_with_access(
        api_engine,
        prefix="p3-exp-appr",
        roles=(Role.FINANCE.value,),
        permissions=("approval:approve", "expense_claim:read"),
    )
    cashier_id, cashier_name = _create_user_with_access(
        api_engine,
        prefix="p3-exp-cashier",
        roles=("cashier",),
    )
    tax_admin_id, tax_admin_name = _create_user_with_access(
        api_engine,
        prefix="p3-tax-adm",
        roles=(Role.ADMIN.value,),
    )
    store_uk = _seed_store(api_engine, "英国VAT店", marketplace="UK", currency="GBP")
    store_oob = _seed_store(api_engine, "越界VAT店", marketplace="DE", currency="EUR")

    now = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        session.add(
            AccountingPeriod(
                period="2026-11",
                status="open",
                checklist_json=[],
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        budget = Budget(
            id=uuid4(),
            department="dept_ops",
            period="2026-11",
            currency="CNY",
            amount=Decimal("1000.0000"),
            used=Decimal("0.0000"),
            status="active",
            adjustments_json=[],
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        session.add(budget)
        session.add(
            TaxSiteConfig(
                id=uuid4(),
                company_id=None,
                store_id=store_uk.id,
                site="GB",
                liability="seller_self",
                vat_rate_num=20,
                vat_rate_den=100,
                cn_export_mode="none",
                effective_from=date(2026, 1, 1),
                approved_by=None,
                status="active",
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        vat_h = VatReturn(
            id=uuid4(),
            store_id=store_uk.id,
            country="GB",
            period="2026-11",
            currency="GBP",
            amount=Decimal("120.0000"),
            platform_collected=False,
            accrual_only=True,
            status="draft",
            details_json={},
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        vat_s = VatReturn(
            id=uuid4(),
            store_id=store_uk.id,
            country="GB",
            period="2026-11",
            currency="GBP",
            amount=Decimal("80.0000"),
            platform_collected=False,
            accrual_only=True,
            status="draft",
            details_json={},
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        vat_oob = VatReturn(
            id=uuid4(),
            store_id=store_oob.id,
            country="DE",
            period="2026-11",
            currency="EUR",
            amount=Decimal("50.0000"),
            platform_collected=False,
            accrual_only=True,
            status="draft",
            details_json={},
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        session.add_all([vat_h, vat_s, vat_oob])

        session.add(
            IamDataScopeRule(
                id=uuid4(),
                name="p3-vat-store-scope",
                role_id=None,
                entity="VatReturn",
                scope_type="storeIds",
                values=[str(store_uk.id)],
                updated_by=tax_admin_id,
                updated_at=now,
            )
        )
        budget_id = budget.id
        vat_h_id, vat_s_id, vat_oob_id = vat_h.id, vat_s.id, vat_oob.id

    _add_workflow_rule(api_engine, "expenseclaim", approver_id)

    main_emp = _make_agent_principal(
        emp_id,
        roles=("employee",),
        delegation_id="dlg-exp-main-001",
        agent_id="p3-exp-main",
        is_subagent=False,
    )
    sub_emp = _make_agent_principal(
        emp_id,
        roles=("employee",),
        delegation_id="dlg-exp-sub-001",
        agent_id="p3-exp-sub",
        is_subagent=True,
    )

    # 1. 报销单新建(high): 真人建草稿, Main Agent / Subagent 待确认; 越权为他人建单均 403
    csrf_emp = _login_web_human(json_client, emp_name)
    c_h = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_ops",
            "budgetId": str(budget_id),
            "currency": "CNY",
            "lines": [
                {"category": "travel", "amount": {"amountMinor": 100_0000, "currency": "CNY"}}
            ],
        },
        headers={
            "X-CSRF-Token": csrf_emp,
            "Idempotency-Key": "p3-exp-c-shared",
            "X-Request-ID": "req-exp-c-h",
        },
    )
    assert c_h.status_code == 201, c_h.text
    claim_h_id = UUID(c_h.json()["id"])

    _use_agent_principal(json_client, monkeypatch, main_emp)
    c_m = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_ops",
            "budgetId": str(budget_id),
            "currency": "CNY",
            "lines": [
                {"category": "travel", "amount": {"amountMinor": 120_0000, "currency": "CNY"}}
            ],
        },
        headers={"Idempotency-Key": "p3-exp-c-shared", "X-Request-ID": "req-exp-c-m"},
    )
    assert c_m.status_code == 201, c_m.text
    assert c_m.json()["applied"] is False
    assert c_m.json()["state"] == "pending"

    # 为他人建单均返回 403 DATA_SCOPE_DENIED
    cross_m = json_client.post(
        "/api/v1/expense/claims",
        json={
            "employeeId": str(other_emp_id),
            "department": "dept_ops",
            "currency": "CNY",
            "lines": [
                {"category": "office", "amount": {"amountMinor": 20_0000, "currency": "CNY"}}
            ],
        },
        headers={"Idempotency-Key": "p3-exp-cross-m"},
    )
    assert cross_m.status_code == 403
    assert cross_m.json()["code"] == "DATA_SCOPE_DENIED"

    # 真人提交 + 子智能体提交(共用同一 Idempotency-Key 验证隔离) -> 均进入 pending
    csrf_emp = _login_web_human(json_client, emp_name)
    sub_h = json_client.post(
        f"/api/v1/expense/claims/{claim_h_id}/submit",
        json={"expectedVersion": 1, "comment": "员工本人提交"},
        headers={
            "X-CSRF-Token": csrf_emp,
            "Idempotency-Key": "p3-exp-sub-shared",
            "X-Request-ID": "req-exp-sub-h",
        },
    )
    assert sub_h.status_code == 200, sub_h.text
    assert sub_h.json()["state"] == "pending"

    # 另建一条草稿供 Subagent 提交
    c_s_draft = json_client.post(
        "/api/v1/expense/claims",
        json={
            "department": "dept_ops",
            "budgetId": str(budget_id),
            "currency": "CNY",
            "lines": [
                {"category": "travel", "amount": {"amountMinor": 150_0000, "currency": "CNY"}}
            ],
        },
        headers={"X-CSRF-Token": csrf_emp, "Idempotency-Key": "p3-exp-c-for-sub"},
    )
    assert c_s_draft.status_code == 201
    claim_s_id = UUID(c_s_draft.json()["id"])

    _use_agent_principal(json_client, monkeypatch, sub_emp)
    sub_s = json_client.post(
        f"/api/v1/expense/claims/{claim_s_id}/submit",
        json={"expectedVersion": 1, "comment": "子智能体代提"},
        headers={"Idempotency-Key": "p3-exp-sub-shared", "X-Request-ID": "req-exp-sub-s"},
    )
    assert sub_s.status_code == 200, sub_s.text
    assert sub_s.json()["state"] == "pending"

    # 审批通过前预算未占用
    with Session(api_engine) as fresh:
        assert fresh.get(Budget, budget_id).used == Decimal("0.0000")  # type: ignore[union-attr]

    # 审批人批准两张报销单 -> approved 且预算合计占 250.0000
    csrf_appr = _login_web_human(json_client, approver_name)
    for app_id in (sub_h.json()["approvalId"], sub_s.json()["approvalId"]):
        dec = json_client.post(
            f"/api/v1/approvals/{app_id}/decide",
            json={"decision": "approve", "comment": "同意报销"},
            headers={"X-CSRF-Token": csrf_appr},
        )
        assert dec.status_code == 200, dec.text

    # AI 调用 ExpenseClaim.pay (critical) 拦截 403 AI_AUTONOMY_CAPPED; 出纳真人打款生过账凭证
    cashier_agent = _make_agent_principal(
        cashier_id,
        roles=("cashier",),
        delegation_id="dlg-cashier-sub",
        agent_id="p3-cashier-sub",
        is_subagent=True,
    )
    _use_agent_principal(json_client, monkeypatch, cashier_agent)
    ai_pay = json_client.post(
        f"/api/v1/expense/claims/{claim_h_id}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11"},
        headers={"Idempotency-Key": "p3-exp-pay-ai"},
    )
    assert ai_pay.status_code == 403
    assert ai_pay.json()["code"] == "AI_AUTONOMY_CAPPED"

    csrf_cashier = _login_web_human(json_client, cashier_name)
    pay_ok = json_client.post(
        f"/api/v1/expense/claims/{claim_h_id}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11"},
        headers={"X-CSRF-Token": csrf_cashier, "Idempotency-Key": "p3-exp-pay-h"},
    )
    assert pay_ok.status_code == 200, pay_ok.text
    assert pay_ok.json()["status"] == "paid"

    # 2. 税务 VatReturn.submit (无 WorkflowRule 时 Human 直接生成草稿凭证, Subagent 待确认)
    tax_sub_agent = _make_agent_principal(
        tax_admin_id,
        roles=(Role.ADMIN.value,),
        delegation_id="dlg-tax-sub-001",
        agent_id="p3-tax-sub",
        is_subagent=True,
    )
    csrf_tax = _login_web_human(json_client, tax_admin_name)
    vat_resp_h = json_client.post(
        f"/api/v1/tax/vat-returns/{vat_h_id}/submit",
        json={"expectedVersion": 1, "comment": "真人VAT提交"},
        headers={
            "X-CSRF-Token": csrf_tax,
            "Idempotency-Key": "p3-vat-shared",
            "X-Request-ID": "req-vat-h",
        },
    )
    assert vat_resp_h.status_code == 200, vat_resp_h.text
    assert vat_resp_h.json()["status"] == "filed"

    _use_agent_principal(json_client, monkeypatch, tax_sub_agent)
    vat_resp_s = json_client.post(
        f"/api/v1/tax/vat-returns/{vat_s_id}/submit",
        json={"expectedVersion": 1, "comment": "子智能体VAT提交"},
        headers={"Idempotency-Key": "p3-vat-shared", "X-Request-ID": "req-vat-s"},
    )
    assert vat_resp_s.status_code == 200, vat_resp_s.text
    assert vat_resp_s.json()["applied"] is False
    assert vat_resp_s.json()["state"] == "awaiting_initiator"

    # 越界店铺 VAT 提交拦截 403 DATA_SCOPE_DENIED
    vat_oob_resp = json_client.post(
        f"/api/v1/tax/vat-returns/{vat_oob_id}/submit",
        json={"expectedVersion": 1},
        headers={"Idempotency-Key": "p3-vat-oob"},
    )
    assert vat_oob_resp.status_code == 403
    assert vat_oob_resp.json()["code"] == "DATA_SCOPE_DENIED"

    csrf_tax = _login_web_human(json_client, tax_admin_name)
    cf_vat = json_client.post(
        f"/api/v1/approvals/{vat_resp_s.json()['approvalId']}/initiator-confirm",
        json={"confirmed": True},
        headers={"X-CSRF-Token": csrf_tax},
    )
    assert cf_vat.status_code == 200, cf_vat.text

    vat_h_vid = vat_resp_h.json()["voucherId"]
    sub_vat_vch = json_client.post(
        f"/api/v1/finance/vouchers/{vat_h_vid}/submit",
        json={"expectedVersion": 1},
        headers={"X-CSRF-Token": csrf_tax, "Idempotency-Key": "p3-vat-vch-sub"},
    )
    assert sub_vat_vch.status_code == 200, sub_vat_vch.text

    with Session(api_engine) as fresh:
        assert fresh.get(Budget, budget_id).used == Decimal("250.0000")  # type: ignore[union-attr]
        assert fresh.get(VatReturn, vat_h_id).status == "filed"  # type: ignore[union-attr]
        assert fresh.get(VatReturn, vat_s_id).status == "filed"  # type: ignore[union-attr]
        _assert_all_vouchers_balanced(fresh)
        _assert_all_posted_vouchers_balanced(fresh)
        assert verify_chain(fresh).ok
        _assert_audit_entry(
            fresh,
            request_id="req-exp-sub-s",
            action="ExpenseClaim.submit",
            entity_type="ExpenseClaim",
            expected_actor_type="agent",
            expected_on_behalf_of=emp_id,
            expected_delegation_id="dlg-exp-sub-001",
            expected_is_subagent=True,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-vat-s",
            action="VatReturn.submit",
            entity_type="VatReturn",
            expected_actor_type="agent",
            expected_on_behalf_of=tax_admin_id,
            expected_delegation_id="dlg-tax-sub-001",
            expected_is_subagent=True,
        )

    _cleanup_teardown_constraints(api_engine)


# ==============================================================================
# 6. Stage 5B 全部 5 个 medium 动作双路径一致性 + 24h 撤销闭环
# ==============================================================================


def test_p3_stage5b_all_five_medium_actions_undo_and_drift_consistency(
    json_client: TestClient, api_engine: Any, monkeypatch: Any
) -> None:
    """覆盖 Stage 5B 全部 5 个 medium 动作的双路径执行、24h AgentUndo 撤销及超期 409."""
    admin_id, admin_name = _create_user_with_access(
        api_engine,
        prefix="p3-med-adm",
        roles=(Role.ADMIN.value,),
    )
    uploader_id, _ = _create_user_with_access(
        api_engine,
        prefix="p3-med-up",
        roles=(Role.ADMIN.value,),
    )
    store = _seed_store(api_engine, "Medium撤销店", currency="USD")
    wh = _seed_warehouse(api_engine, "Medium允许仓", kind="fba", country="US")

    now = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        session.add(
            AccountingPeriod(
                period="2026-11",
                status="open",
                checklist_json=[],
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            )
        )
        listing = Listing(
            id=uuid4(),
            store_id=store.id,
            platform_sku="PSKU-MED-1",
            asin="B00OLD001",
            price=Decimal("39.9900"),
            currency="USD",
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        bal = StockBalance(
            id=uuid4(),
            warehouse_id=wh.id,
            internal_sku="ISKU-MED-1",
            batch_id=None,
            batch_key="",
            on_hand=50,
            reserved=0,
            balance_amount_minor=Decimal("250.0000"),
            currency="CNY",
            moving_avg_unit_cost="5.0000",
            is_sellable=True,
            version=1,
            updated_at=now,
        )
        voucher = create_balanced_voucher_draft(
            session,
            store_id=store.id,
            period="2026-11",
            source_type="manual",
            source_id="med-drift-vch",
            currency="USD",
            origin="human",
            created_by=str(admin_id),
            on_behalf_of=None,
            reverses_voucher_id=None,
            adjusts_voucher_id=None,
            lines=(
                VoucherLineDraft(
                    1, "platform_receivable", "1122", "应收", Decimal("50"), Decimal("0"), "d", "s"
                ),
                VoucherLineDraft(
                    2, "sales_revenue", "6001", "收入", Decimal("0"), Decimal("50"), "c", "s"
                ),
            ),
            allow_closed_period=False,
            provenance_json=None,
        )
        rebate = ExportRebateCase(
            id=uuid4(),
            case_no="REB-MED-001",
            store_id=store.id,
            period="2026-11",
            currency="CNY",
            rebate_amount=Decimal("1500.0000"),
            status="collecting",
            completeness="incomplete",
            docs_json=[],
            validation_summary_json={},
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        src_batch = ImportBatch(
            id=uuid4(),
            connector_id="amazon_inv",
            connector_version="1.0",
            file_name="med-source.csv",
            imported_at=now,
            row_count=1,
            status="done",
            error_count=0,
            source="file",
            kind="inventory",
            created_by=uploader_id,
        )
        session.add_all([listing, bal, rebate, src_batch])
        session.flush()

        drift_resolve_inv = TwinDrift(
            id=uuid4(),
            handler="agent",
            agent_attempts=0,
            money_impact=True,
            entity_type="StockBalance",
            entity_id=bal.id,
            warehouse_id=wh.id,
            field="on_hand",
            system_value_json=50,
            external_value_json=46,
            external_source="amazon_sp_api",
            detected_at=now,
            status="open",
            version=1,
            created_by=admin_id,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        drift_accept_non = TwinDrift(
            id=uuid4(),
            handler="agent",
            agent_attempts=0,
            money_impact=False,
            entity_type="Listing",
            entity_id=listing.id,
            store_id=store.id,
            field="asin",
            system_value_json="B00OLD001",
            external_value_json="B00NEW001",
            external_source="amazon_sp_api",
            detected_at=now,
            status="open",
            version=1,
            created_by=admin_id,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        drift_escalate_money = TwinDrift(
            id=uuid4(),
            handler="agent",
            agent_attempts=0,
            money_impact=True,
            entity_type="Voucher",
            entity_id=voucher.id,
            store_id=store.id,
            field="total_debit",
            system_value_json="50.0000",
            external_value_json="75.0000",
            external_source="amazon_sp_api",
            detected_at=now,
            status="open",
            version=1,
            created_by=admin_id,
            created_at=now,
            updated_at=now,
            provenance_json={"batchId": str(src_batch.id)},
        )
        session.add_all([drift_resolve_inv, drift_accept_non, drift_escalate_money])
        session.flush()
        rebate_id = rebate.id
        d_res_id = drift_resolve_inv.id
        d_acc_id = drift_accept_non.id
        d_esc_id = drift_escalate_money.id

    main_agent = _make_agent_principal(
        admin_id,
        roles=(Role.ADMIN.value,),
        delegation_id="dlg-med-main-001",
        agent_id="p3-med-main",
        is_subagent=False,
    )
    sub_agent = _make_agent_principal(
        admin_id,
        roles=(Role.ADMIN.value,),
        delegation_id="dlg-med-sub-001",
        agent_id="p3-med-sub",
        is_subagent=True,
    )

    # 1. ExportRebateCase.documents (Main Agent)
    _use_agent_principal(json_client, monkeypatch, main_agent)
    r_doc = json_client.post(
        f"/api/v1/tax/export-rebates/{rebate_id}/documents",
        files={"file": ("customs_med.pdf", b"%PDF-1.4-med", "application/pdf")},
        data={"meta": json.dumps({"docType": "customs_declaration", "expectedVersion": 1})},
        headers={"Idempotency-Key": "p3-med-doc-1", "X-Request-ID": "req-med-doc"},
    )
    assert r_doc.status_code == 200, r_doc.text
    undo_doc_id = UUID(r_doc.json()["undoId"])

    # 2. TravelRequest.create (Subagent)
    _use_agent_principal(json_client, monkeypatch, sub_agent)
    r_trip = json_client.post(
        "/api/v1/expense/trips",
        json={
            "department": "dept_ops",
            "destination": "宁波",
            "purpose": "港口验货",
            "startDate": "2026-12-01",
            "endDate": "2026-12-03",
            "budget": {"amountMinor": 1500_0000, "currency": "CNY"},
        },
        headers={"Idempotency-Key": "p3-med-trip-1", "X-Request-ID": "req-med-trip"},
    )
    assert r_trip.status_code == 201, r_trip.text
    trip_id = UUID(r_trip.json()["id"])
    undo_trip_id = UUID(r_trip.json()["undoId"])

    # 3. TwinDrift.resolve (Subagent -> 钱账仅生成 StockCount 草稿, 不改余额)
    r_res = json_client.post(
        f"/api/v1/twin/drifts/{d_res_id}/resolve",
        json={"expectedVersion": 1, "note": "盘点核对差异"},
        headers={"Idempotency-Key": "p3-med-res-1", "X-Request-ID": "req-med-res"},
    )
    assert r_res.status_code == 200, r_res.text
    assert r_res.json()["draftKind"] == "StockCount"
    draft_sc_id = UUID(r_res.json()["draftId"])
    undo_res_id = UUID(r_res.json()["undoId"])

    # 4. TwinDrift.accept (Main Agent -> 非钱账接受成功; 钱账 accept 被拒 403 RISK_BLOCKED)
    _use_agent_principal(json_client, monkeypatch, main_agent)
    r_acc_blocked = json_client.post(
        f"/api/v1/twin/drifts/{d_esc_id}/accept",
        json={"expectedVersion": 1, "reason": "尝试忽略钱账差"},
        headers={"Idempotency-Key": "p3-med-acc-blk"},
    )
    assert r_acc_blocked.status_code == 403
    assert r_acc_blocked.json()["code"] == "RISK_BLOCKED"

    r_acc = json_client.post(
        f"/api/v1/twin/drifts/{d_acc_id}/accept",
        json={"expectedVersion": 1, "reason": "平台异步缓存"},
        headers={"Idempotency-Key": "p3-med-acc-1", "X-Request-ID": "req-med-acc"},
    )
    assert r_acc.status_code == 200, r_acc.text
    undo_acc_id = UUID(r_acc.json()["undoId"])

    # 5. TwinDrift.escalate (Subagent -> 溯源 ImportBatch.created_by 写 Notification)
    _use_agent_principal(json_client, monkeypatch, sub_agent)
    r_esc = json_client.post(
        f"/api/v1/twin/drifts/{d_esc_id}/escalate",
        json={
            "expectedVersion": 1,
            "reason": "需来源上传人复核",
            "attempts": [{"step": "compare_voucher"}],
            "evidence": [{"batchId": str(src_batch.id)}],
        },
        headers={"Idempotency-Key": "p3-med-esc-1", "X-Request-ID": "req-med-esc"},
    )
    assert r_esc.status_code == 200, r_esc.text
    assert r_esc.json()["assigneeUserId"] == str(uploader_id)
    notif_id = UUID(r_esc.json()["notificationId"])
    undo_esc_id = UUID(r_esc.json()["undoId"])

    # AI 调用 24h undo(critical) 被拒 403 AI_AUTONOMY_CAPPED
    undo_ai_blocked = json_client.post(
        f"/api/v1/agent/suggestions/{undo_doc_id}/undo",
        headers={"Idempotency-Key": "p3-med-undo-ai"},
    )
    assert undo_ai_blocked.status_code == 403
    assert undo_ai_blocked.json()["code"] == "AI_AUTONOMY_CAPPED"

    # 校验全部 5 个 medium 动作的 AgentUndo 落库、24h deadline 与审计字段
    with Session(api_engine) as fresh:
        for uid in (undo_doc_id, undo_trip_id, undo_res_id, undo_acc_id, undo_esc_id):
            undo_row = fresh.get(AgentUndo, uid)
            assert undo_row is not None and undo_row.undone_at is None
            assert undo_row.deadline_at > now
        assert fresh.get(Notification, notif_id) is not None
        assert fresh.get(StockCount, draft_sc_id) is not None
        assert fresh.get(TravelRequest, trip_id) is not None
        _assert_audit_entry(
            fresh,
            request_id="req-med-doc",
            action="ExportRebateCase.documents",
            entity_type="ExportRebateCase",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-med-main-001",
            expected_is_subagent=False,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-med-trip",
            action="TravelRequest.create",
            entity_type="TravelRequest",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-med-sub-001",
            expected_is_subagent=True,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-med-res",
            action="TwinDrift.resolve",
            entity_type="TwinDrift",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-med-sub-001",
            expected_is_subagent=True,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-med-acc",
            action="TwinDrift.accept",
            entity_type="TwinDrift",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-med-main-001",
            expected_is_subagent=False,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-med-esc",
            action="TwinDrift.escalate",
            entity_type="TwinDrift",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-med-sub-001",
            expected_is_subagent=True,
        )

    # 真人网页登录依次撤销全部 5 个 Stage 5B medium 动作
    csrf_adm = _login_web_human(json_client, admin_name)
    for idx, uid in enumerate(
        (undo_doc_id, undo_trip_id, undo_res_id, undo_acc_id, undo_esc_id), start=1
    ):
        undo_ok = json_client.post(
            f"/api/v1/agent/suggestions/{uid}/undo",
            headers={"X-CSRF-Token": csrf_adm, "Idempotency-Key": f"p3-med-undo-{idx}"},
        )
        assert undo_ok.status_code == 200, undo_ok.text
        assert undo_ok.json()["undone"] is True

    with Session(api_engine) as fresh:
        rebate_after = fresh.get(ExportRebateCase, rebate_id)
        assert rebate_after is not None and rebate_after.docs_json == []
        assert fresh.get(TravelRequest, trip_id) is None
        assert fresh.get(StockCount, draft_sc_id) is None
        assert fresh.get(Notification, notif_id) is None
        assert fresh.get(TwinDrift, d_res_id).status == "open"  # type: ignore[union-attr]
        assert fresh.get(TwinDrift, d_acc_id).status == "open"  # type: ignore[union-attr]
        assert fresh.get(TwinDrift, d_esc_id).status == "open"  # type: ignore[union-attr]

    # 额外验证超 24h 撤销拦截 409 UNDO_EXPIRED
    _use_agent_principal(json_client, monkeypatch, sub_agent)
    r_trip_exp = json_client.post(
        "/api/v1/expense/trips",
        json={"destination": "义乌", "budgetMinor": 500_0000},
        headers={"Idempotency-Key": "p3-med-trip-exp"},
    )
    assert r_trip_exp.status_code == 201
    exp_undo_id = UUID(r_trip_exp.json()["undoId"])
    with Session(api_engine) as session, session.begin():
        row_exp = session.get(AgentUndo, exp_undo_id)
        assert row_exp is not None
        row_exp.deadline_at = datetime.now(UTC) - timedelta(minutes=1)

    csrf_adm = _login_web_human(json_client, admin_name)
    expired_resp = json_client.post(
        f"/api/v1/agent/suggestions/{exp_undo_id}/undo",
        headers={"X-CSRF-Token": csrf_adm, "Idempotency-Key": "p3-med-undo-expired"},
    )
    assert expired_resp.status_code == 409
    assert expired_resp.json()["code"] == "UNDO_EXPIRED"

    # 真人可执行钱账 TwinDrift.accept(AI 被拒的钱账偏差, escalate->2, undo->3)
    acc_h = json_client.post(
        f"/api/v1/twin/drifts/{d_esc_id}/accept",
        json={"expectedVersion": 3, "reason": "财务确认时间差"},
        headers={"X-CSRF-Token": csrf_adm, "Idempotency-Key": "p3-med-acc-human"},
    )
    assert acc_h.status_code == 200, acc_h.text
    assert acc_h.json()["status"] == "accepted"

    with Session(api_engine) as fresh:
        assert verify_chain(fresh).ok


# ==============================================================================
# 7. 数字孪生推演副本零正式库写入 + promote 逐条重验权限与只建草稿
# ==============================================================================


def test_p3_twin_simulate_zero_formal_writes_and_promote_draft_only(
    json_client: TestClient, api_engine: Any, monkeypatch: Any
) -> None:
    """校验 TwinScenario.simulate 零正式业务表写入, promote 逐条重验权限/范围且仅建草稿."""
    now = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
    admin_id, admin_name = _create_user_with_access(
        api_engine, prefix="p3-twin-adm", roles=(Role.ADMIN.value,)
    )
    approver_id, approver_name = _create_user_with_access(
        api_engine, prefix="p3-twin-appr", roles=(Role.FINANCE.value,)
    )

    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        store = Store(
            id=uuid4(),
            platform="amazon",
            marketplace="US",
            name="孪生红线店",
            currency="USD",
            legal_entity="主体甲",
        )
        wh_a = Warehouse(
            id=uuid4(),
            name="孪生主仓A",
            kind="fba",
            country="US",
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        wh_b = Warehouse(
            id=uuid4(),
            name="孪生备仓B",
            kind="3pl",
            country="US",
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        supplier = Supplier(
            id=uuid4(),
            name="孪生红线供应商",
            currency="CNY",
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
        period = AccountingPeriod(
            id=uuid4(),
            period="2026-11",
            status="open",
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([store, wh_a, wh_b, supplier, period])
        session.flush()
        sku = Sku(
            id=uuid4(),
            store_id=store.id,
            platform_sku="PSKU-TWIN-RED",
            internal_sku="SKU-TWIN-RED",
            title="孪生红线商品",
            aliases_json=[],
            active=True,
            created_at=now,
            updated_at=now,
        )
        listing = Listing(
            id=uuid4(),
            store_id=store.id,
            platform_sku="PSKU-TWIN-RED",
            price=Decimal("100.0000"),
            currency="CNY",
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        bal = StockBalance(
            id=uuid4(),
            warehouse_id=wh_a.id,
            internal_sku="SKU-TWIN-RED",
            batch_id=None,
            batch_key="",
            on_hand=20,
            reserved=0,
            balance_amount_minor=Decimal("800.0000"),
            currency="CNY",
            moving_avg_unit_cost="40.0000",
            is_sellable=True,
            version=1,
            updated_at=now,
        )
        session.add_all([sku, listing, bal])
        session.flush()
        store_id, wh_a_id, wh_b_id, supplier_id, listing_id = (
            store.id,
            wh_a.id,
            wh_b.id,
            supplier.id,
            listing.id,
        )

    purchaser_id, _purchaser_name = _create_user_with_access(
        api_engine,
        prefix="p3-twin-pur",
        roles=("warehouse_logistics",),
        permissions=(
            "report:read",
            "report:create",
            "report:submit",
            "purchase_order:create",
            "stock_reconciliation:create",
        ),
        warehouse_ids=[wh_a_id],
    )
    other_pur_id, _ = _create_user_with_access(
        api_engine,
        prefix="p3-twin-oob",
        roles=("warehouse_logistics",),
        permissions=(
            "report:read",
            "report:create",
            "report:submit",
            "purchase_order:create",
        ),
        warehouse_ids=[wh_b_id],
    )
    no_po_id, _ = _create_user_with_access(
        api_engine,
        prefix="p3-twin-nopo",
        roles=(Role.OPERATOR.value,),
        permissions=("report:read", "report:create", "report:submit"),
    )

    with Session(api_engine) as session, session.begin():
        for role_slug in (Role.OPERATOR.value, "warehouse_logistics"):
            role_row = session.scalar(select(IamRole).where(IamRole.slug == role_slug))
            assert role_row is not None
            session.add(
                IamDataScopeRule(
                    id=uuid4(),
                    name=f"p3-twin-{role_slug}-all",
                    role_id=role_row.id,
                    entity="TwinScenario",
                    scope_type="all",
                    values=[],
                    updated_by=admin_id,
                    updated_at=now,
                )
            )

    with Session(api_engine) as before_sess:
        before_fp = _formal_tables_fingerprint(before_sess)

    # 1. Human / Main Agent / Subagent 执行快照、建推演与模拟 -> 全正式表 100% 零变化
    admin_main = _make_agent_principal(
        admin_id,
        roles=(Role.ADMIN.value,),
        delegation_id="dlg-twin-main-001",
        agent_id="p3-twin-main",
        is_subagent=False,
    )
    admin_sub = _make_agent_principal(
        admin_id,
        roles=(Role.ADMIN.value,),
        delegation_id="dlg-twin-sub-001",
        agent_id="p3-twin-sub",
        is_subagent=True,
    )

    sim_actions = [
        {
            "actionId": "PurchaseOrder.create",
            "params": {
                "supplierId": str(supplier_id),
                "warehouseId": str(wh_a_id),
                "currency": "CNY",
                "lines": [{"internalSku": "SKU-TWIN-RED", "qty": 10, "unitPrice": "40.0000"}],
            },
        },
        {
            "actionId": "Listing.update",
            "params": {"listingId": str(listing_id), "price": "120.0000"},
        },
    ]

    for tag, setup_fn in (
        ("h", lambda: _login_web_human(json_client, admin_name)),
        ("m", lambda: _use_agent_principal(json_client, monkeypatch, admin_main)),
        ("s", lambda: _use_agent_principal(json_client, monkeypatch, admin_sub)),
    ):
        tok = setup_fn()
        hdrs = {"X-CSRF-Token": tok} if tag == "h" else {}
        snap = json_client.post(
            "/api/v1/twin/snapshots",
            json={"kind": "manual", "scope": ["all"]},
            headers={
                **hdrs,
                "Idempotency-Key": f"twin-snap-{tag}",
                "X-Request-ID": f"req-snap-{tag}",
            },
        )
        assert snap.status_code == 200, snap.text
        scen = json_client.post(
            "/api/v1/twin/scenarios",
            json={"name": f"推演-{tag}", "baseSnapshotId": snap.json()["id"]},
            headers={
                **hdrs,
                "Idempotency-Key": f"twin-scen-{tag}",
                "X-Request-ID": f"req-scen-{tag}",
            },
        )
        assert scen.status_code == 200, scen.text
        scen_id = scen.json()["id"]

        sim = json_client.post(
            f"/api/v1/twin/scenarios/{scen_id}/simulate",
            json={"expectedVersion": 1, "actions": sim_actions},
            headers={
                **hdrs,
                "Idempotency-Key": f"twin-sim-{tag}",
                "X-Request-ID": f"req-sim-{tag}",
            },
        )
        assert sim.status_code == 200, sim.text
        assert sim.json()["status"] == "simulated"

        # 推演内禁止过账/付款/结账 -> 409 SCENARIO_READ_ONLY
        for forbidden_act in ("Voucher.post", "AccountingPeriod.close", "ExpenseClaim.pay"):
            blk = json_client.post(
                f"/api/v1/twin/scenarios/{scen_id}/simulate",
                json={"actions": [{"actionId": forbidden_act, "params": {}}]},
                headers={**hdrs, "Idempotency-Key": f"twin-blk-{tag}-{forbidden_act}"},
            )
            assert blk.status_code == 409
            assert blk.json()["code"] == "SCENARIO_READ_ONLY"

    with Session(api_engine) as after_sim_sess:
        after_sim_fp = _formal_tables_fingerprint(after_sim_sess)
        assert after_sim_fp == before_fp, "TwinScenario.simulate 绝对禁止写入任何正式业务表"

    # 2. promote 逐条重验发起人权限与数据范围(缺权限 404, 越界仓 403, critical AI 403)
    pur_human = Principal(user_id=purchaser_id, roles=frozenset({"warehouse_logistics"}))
    _use_human_principal(json_client, monkeypatch, pur_human)
    pur_scen = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "采购推演转草稿"},
        headers={"Idempotency-Key": "twin-pur-scen"},
    ).json()
    pur_scen_id = pur_scen["id"]
    assert (
        json_client.post(
            f"/api/v1/twin/scenarios/{pur_scen_id}/simulate",
            json={
                "actions": [
                    sim_actions[0],
                    {
                        "actionId": "StockCount.create",
                        "params": {"warehouseId": str(wh_a_id), "deltaQty": 3},
                    },
                ]
            },
            headers={"Idempotency-Key": "twin-pur-sim"},
        ).status_code
        == 200
    )

    # 缺 purchase_order:create -> 404 FORBIDDEN
    _use_human_principal(
        json_client,
        monkeypatch,
        Principal(user_id=no_po_id, roles=frozenset({Role.OPERATOR.value})),
    )
    denied_perm = json_client.post(
        f"/api/v1/twin/scenarios/{pur_scen_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "twin-prom-noperm"},
    )
    assert denied_perm.status_code == 404
    assert denied_perm.json()["code"] == "FORBIDDEN"

    # 缺 wh_a 仓库范围 -> 403 DATA_SCOPE_DENIED
    _use_human_principal(
        json_client,
        monkeypatch,
        Principal(user_id=other_pur_id, roles=frozenset({"warehouse_logistics"})),
    )
    denied_scope = json_client.post(
        f"/api/v1/twin/scenarios/{pur_scen_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "twin-prom-oob"},
    )
    assert denied_scope.status_code == 403
    assert denied_scope.json()["code"] == "DATA_SCOPE_DENIED"

    # 3. 带审批流时, purchaser 提交 promote -> pending -> 审批通过仅建草稿, 不写流水/过账
    _add_workflow_rule(api_engine, "twinscenario", approver_id)
    _use_human_principal(json_client, monkeypatch, pur_human)
    prom_h = json_client.post(
        f"/api/v1/twin/scenarios/{pur_scen_id}/promote",
        json={"actionIndexes": [0, 1], "expectedVersion": 2},
        headers={"Idempotency-Key": "twin-prom-h-ok", "X-Request-ID": "req-prom-h"},
    )
    assert prom_h.status_code == 200, prom_h.text
    assert prom_h.json()["state"] == "pending"
    prom_app_id = prom_h.json()["approvalId"]

    csrf_appr = _login_web_human(json_client, approver_name)
    dec_prom = json_client.post(
        f"/api/v1/approvals/{prom_app_id}/decide",
        json={"decision": "approve", "comment": "同意生成草稿"},
        headers={"X-CSRF-Token": csrf_appr},
    )
    assert dec_prom.status_code == 200, dec_prom.text

    # 4. 无审批流时, Subagent promote 仅进入 awaiting_initiator,
    # 发起人确认后仅生成草稿(state='draft'), 且 AI 不可 promote critical 动作.
    _disable_workflow_rule(api_engine, "twinscenario")
    _use_agent_principal(json_client, monkeypatch, admin_sub)
    sub_scen = json_client.post(
        "/api/v1/twin/scenarios",
        json={"name": "子智能体转草稿"},
        headers={"Idempotency-Key": "twin-sub-scen"},
    ).json()
    sub_scen_id = sub_scen["id"]
    assert (
        json_client.post(
            f"/api/v1/twin/scenarios/{sub_scen_id}/simulate",
            json={
                "actions": [
                    {
                        "actionId": "ReconIssue.draft_voucher",
                        "params": {
                            "storeId": str(store_id),
                            "period": "2026-11",
                            "amount": "66.0000",
                        },
                    },
                    {"actionId": "DemandFactor.approve", "params": {}},
                ]
            },
            headers={"Idempotency-Key": "twin-sub-sim"},
        ).status_code
        == 200
    )

    cap_resp = json_client.post(
        f"/api/v1/twin/scenarios/{sub_scen_id}/promote",
        json={"actionIndexes": [1]},
        headers={"Idempotency-Key": "twin-sub-cap"},
    )
    assert cap_resp.status_code == 403
    assert cap_resp.json()["code"] == "AI_AUTONOMY_CAPPED"

    prom_sub = json_client.post(
        f"/api/v1/twin/scenarios/{sub_scen_id}/promote",
        json={"actionIndexes": [0]},
        headers={"Idempotency-Key": "twin-sub-prom", "X-Request-ID": "req-prom-sub"},
    )
    assert prom_sub.status_code == 200, prom_sub.text
    assert prom_sub.json()["state"] == "awaiting_initiator"
    assert prom_sub.json()["applied"] is False

    csrf_adm = _login_web_human(json_client, admin_name)
    cf_sub = json_client.post(
        f"/api/v1/approvals/{prom_sub.json()['approvalId']}/initiator-confirm",
        json={"confirmed": True},
        headers={"X-CSRF-Token": csrf_adm},
    )
    assert cf_sub.status_code == 200, cf_sub.text

    with Session(api_engine) as fresh:
        pos = list(fresh.scalars(select(PurchaseOrder)))
        scs = list(fresh.scalars(select(StockCount)))
        vouchers = list(fresh.scalars(select(Voucher)))
        assert len(pos) == 1 and pos[0].status == "draft"
        assert len(scs) == 1 and scs[0].status == "draft"
        assert len(vouchers) == 1 and vouchers[0].state == "draft" and vouchers[0].docstatus == 0
        assert vouchers[0].total_debit == Decimal("66.0000")
        assert vouchers[0].total_credit == Decimal("66.0000")
        assert fresh.scalar(select(func.count()).select_from(StockMovement)) == 0
        assert verify_chain(fresh).ok
        _assert_audit_entry(
            fresh,
            request_id="req-sim-m",
            action="TwinScenario.simulate",
            entity_type="TwinScenario",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-twin-main-001",
            expected_is_subagent=False,
        )
        _assert_audit_entry(
            fresh,
            request_id="req-prom-sub",
            action="TwinScenario.promote",
            entity_type="TwinScenario",
            expected_actor_type="agent",
            expected_on_behalf_of=admin_id,
            expected_delegation_id="dlg-twin-sub-001",
            expected_is_subagent=True,
        )
