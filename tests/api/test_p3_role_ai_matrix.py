"""P3 全 86 接口 × 21 角色 × AI 开关矩阵与数据范围/职责分离回归测试。"""

# 中文注释、文档字符串与提示文本沿用项目中文标点口径。
# ruff: noqa: RUF001, RUF002, RUF003

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from crosserp.api.routers import _platform_common
from crosserp.approval.service import approve as issue_approval_token
from crosserp.approval.service import create as create_approval_record
from crosserp.approval.service import submit as submit_approval_record
from crosserp.auth.roles import Role
from crosserp.core.money import to_amount_minor
from crosserp.db.repo.imports import (
    insert_import_batch,
    insert_raw_row,
    insert_settlement,
    insert_settlement_line,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AccountingPeriod,
    AgentUndo,
    Approval,
    AppUser,
    Batch,
    Budget,
    Carrier,
    CashTransaction,
    EmployeeAdvance,
    ExpenseClaim,
    ExpensePolicy,
    ExportRebateCase,
    FxRate,
    FxRateDaily,
    FxRevaluation,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    Issue,
    LandedCostAllocation,
    LandedCostCharge,
    LandedCostVoucher,
    MappingRule,
    OpeningBatch,
    ProfitSnapshot,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    SalesOrder,
    SalesOrderLine,
    Settlement,
    Shipment,
    ShipmentLine,
    Sku,
    SkuCost,
    StockBalance,
    Store,
    Supplier,
    SupplierStatement,
    TravelRequest,
    TwinDrift,
    TwinScenario,
    TwinSnapshot,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    VatReturn,
    Voucher,
    VoucherLine,
    Warehouse,
    WorkflowRule,
)
from crosserp.iam.catalog import load_role_templates
from crosserp.iam.service import IAMService
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.ledger.write_service import (
    create_balanced_voucher_draft,
    post_approved_voucher,
    resolve_posting_accounts,
)
from crosserp.platform.dispatcher import ActionDispatcher
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.vouchers.model import VoucherLineDraft
from crosserp.vouchers.service import voucher_payload
from crosserp.web.app import create_app

P3_PREFIXES = (
    "/api/v1/accounting",
    "/api/v1/tax",
    "/api/v1/expense",
    "/api/v1/budget",
    "/api/v1/twin",
)

P3_FINANCE_PATHS = frozenset(
    {
        "/api/v1/finance/settlements/{id}/split",
        "/api/v1/finance/settlements/{id}/split/draft-voucher",
        "/api/v1/finance/issues/{id}/tag",
        "/api/v1/finance/ar",
        "/api/v1/finance/ar/aging",
        "/api/v1/finance/ap",
        "/api/v1/finance/ap/aging",
        "/api/v1/finance/clearing",
        "/api/v1/finance/clearing/submit",
        "/api/v1/finance/cash",
        "/api/v1/finance/vouchers",
        "/api/v1/finance/vouchers/{id}",
        "/api/v1/finance/vouchers/{id}/submit",
        "/api/v1/finance/vouchers/from-profit",
        "/api/v1/finance/vouchers/from-order",
        "/api/v1/finance/voucher-rules",
        "/api/v1/finance/vouchers/{id}/exports",
        "/api/v1/finance/vouchers/{id}/reverse",
    }
)

# 仅限 multipart/form-data 文件上传接口，由同文件 test_p3_multipart_21_roles_and_ai_matrix
# 完成 401 / 21 角色 × Human / Agent(on/off) / 委托权限收窄 / 数据范围全路径校验。
NON_APPLICABLE_OPERATIONS: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/tax/export-rebates/{id}/documents"): (
        "multipart/form-data 文件上传接口，由同文件 "
        "test_p3_multipart_21_roles_and_ai_matrix 专测覆盖"
    ),
    ("POST", "/api/v1/accounting/opening/imports"): (
        "multipart/form-data 文件上传接口，由同文件 "
        "test_p3_multipart_21_roles_and_ai_matrix 专测覆盖"
    ),
}

_ORIGINAL_GET_PRINCIPAL = _platform_common.get_principal
_ORIGINAL_DISPATCHER_INIT = ActionDispatcher.__init__
_TEST_PASSWORD = "Matrix-p3-password-123"

_OWNED_STORE_ROLES = frozenset(
    {"store_operator", "advertising", "customer_service", "external_viewer"}
)
_WAREHOUSE_ONLY_ROLES = frozenset({"warehouse_logistics"})
_UNIMPLEMENTED_WH_ROLES = frozenset(
    {
        "operations_manager",
        "product_developer",
        "purchaser",
        "cashier",
        "hr_admin",
        "employee",
        "department_manager",
    }
)
_ALL_SCOPE_ROLES = frozenset(
    {
        "admin",
        "owner_manager",
        "accountant",
        "finance_manager",
        "auditor_template",
        "auditor",
        "finance",
        "operator",
        "viewer",
    }
)
_EXP_DEPT_ROLES = frozenset({"operations_manager", "department_manager"})
_EXP_SELF_ROLES = frozenset({"employee"})
_EXP_PAY_ROLES = frozenset({"cashier"})


@dataclass(frozen=True)
class PreparedRequest:
    """单次 HTTP 请求参数包。"""

    path: str
    json: dict[str, Any] | None = None
    headers: dict[str, str] | None = None


@dataclass(frozen=True)
class OperationDriver:
    """单个 P3 OpenAPI 操作的泛化测试驱动配置。"""

    method: str
    path: str
    permission: str
    risk_tier: str
    success_status: int
    prepare: Callable[[Session, SeedContext, bool], PreparedRequest]
    scope_mode: str = "store_list"
    early_critical_agent_guard: bool = False


@dataclass
class SeedContext:
    """P3 测试基础种子与自增计数上下文。"""

    store_a_id: UUID
    store_b_id: UUID
    wh_1_id: UUID
    wh_1b_id: UUID
    wh_2_id: UUID
    sku_a_code: str
    sku_b_code: str
    batch_a_id: UUID
    supplier_id: UUID
    carrier_id: UUID
    po_id: UUID
    receipt_id: UUID
    statement_id: UUID
    shipment_id: UUID
    lcv_id: UUID
    sales_order_id: UUID
    order_id: UUID
    settlement_id: UUID
    issue_id: UUID
    cash_txn_id: UUID
    voucher_draft_id: UUID
    voucher_posted_id: UUID
    fx_reval_id: UUID
    opening_balanced_id: UUID
    opening_draft_id: UUID
    closed_period: str
    vat_return_id: UUID
    rebate_case_id: UUID
    policy_id: UUID
    budget_id: UUID
    claim_draft_id: UUID
    claim_approved_id: UUID
    loan_draft_id: UUID
    loan_paid_id: UUID
    trip_draft_id: UUID
    trip_approved_id: UUID
    twin_drift_id: UUID
    twin_snapshot_id: UUID
    twin_scenario_id: UUID
    admin_user_id: UUID
    other_user_id: UUID
    current_user_id: UUID
    counter: int = 0
    period_seq: int = 0
    cogs_seq: int = 0

    def next_seq(self) -> int:
        self.counter += 1
        return self.counter

    def next_period(self) -> str:
        self.period_seq += 1
        year = 2032 + (self.period_seq // 12)
        month = (self.period_seq % 12) + 1
        return f"{year:04d}-{month:02d}"

    def next_cogs_period(self) -> str:
        self.cogs_seq += 1
        year = 2027 + (self.cogs_seq // 12)
        month = (self.cogs_seq % 12) + 1
        return f"{year:04d}-{month:02d}"


def _set_principal(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, principal: Principal | None
) -> None:
    if principal is None:
        app.dependency_overrides.pop(get_principal, None)
        monkeypatch.setattr(_platform_common, "get_principal", _ORIGINAL_GET_PRINCIPAL)
        return
    app.dependency_overrides[get_principal] = lambda: principal
    monkeypatch.setattr(_platform_common, "get_principal", lambda _request: principal)


def _create_role_user(
    session: Session,
    *,
    username: str,
    role_slugs: tuple[str, ...],
    granted_stores: tuple[UUID, ...] = (),
    granted_warehouses: tuple[UUID, ...] = (),
) -> AppUser:
    now = datetime.now(UTC)
    user = create_user(session, username=username, password=_TEST_PASSWORD, roles=())
    for role_slug in role_slugs:
        session.add(UserRole(user_id=user.id, role=role_slug, granted_at=now))
    for store_id in granted_stores:
        session.add(
            UserStoreGrant(
                user_id=user.id,
                store_id=store_id,
                granted_by=user.id,
                granted_at=now,
            )
        )
    for wh_id in granted_warehouses:
        session.add(
            UserWarehouseGrant(
                user_id=user.id,
                warehouse_id=wh_id,
                granted_by=user.id,
                granted_at=now,
            )
        )
    session.flush()
    return user


def _allow_permissions(session: Session, user_id: UUID, *permissions: str) -> None:
    now = datetime.now(UTC)
    session.add_all(
        IamPermissionOverride(
            user_id=user_id,
            permission=permission,
            effect="allow",
            reason="p3 matrix test grant",
            data_scopes=[],
            created_at=now,
        )
        for permission in permissions
    )


def _make_principal(
    user: AppUser,
    role_slug: str,
    *,
    agent: bool = False,
    agent_id: str = "p3-matrix-agent",
    represented_permissions: frozenset[str] | None = None,
) -> Principal:
    return Principal(
        user_id=user.id,
        roles=frozenset({role_slug}),
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id=agent_id if agent else None,
        on_behalf_of=user.id if agent else None,
        channel="mcp" if agent else "web",
        run_id=f"p3-run-{user.id.hex[:8]}" if agent else None,
        represented_permissions=represented_permissions,
    )


def _idem_header(ctx: SeedContext, tag: str) -> dict[str, str]:
    return {"Idempotency-Key": f"p3m-{tag}-{ctx.next_seq()}-{uuid4().hex[:6]}"}


def _ensure_warehouse(
    session: Session, *, name: str, kind: str = "domestic", country: str = "CN"
) -> UUID:
    existing = session.scalar(select(Warehouse).where(Warehouse.name == name))
    if existing is not None:
        return existing.id
    now = datetime.now(UTC)
    wh_id = uuid4()
    session.add(
        Warehouse(
            id=wh_id,
            name=name,
            kind=kind,
            country=country,
            owner="matrix",
            status="active",
            version=1,
            created_by=None,
            created_at=now,
            updated_at=now,
        )
    )
    session.flush()
    return wh_id


def _ensure_transit_warehouse(session: Session) -> None:
    if session.get(Warehouse, TRANSIT_WAREHOUSE_ID) is not None:
        return
    now = datetime.now(UTC)
    session.add(
        Warehouse(
            id=TRANSIT_WAREHOUSE_ID,
            name="头程在途仓",
            kind="transit",
            country="INTL",
            owner="system",
            status="active",
            version=1,
            created_by=None,
            created_at=now,
            updated_at=now,
        )
    )
    session.flush()


def _mint_posted_voucher(
    session: Session,
    *,
    store_id: UUID | None,
    period: str,
    lines: tuple[VoucherLineDraft, ...],
    source_type: str = "manual_seed",
    source_id: str | None = None,
    currency: str = "CNY",
    actor_id: str = "seed",
) -> Voucher:
    now = datetime.now(UTC)
    v = create_balanced_voucher_draft(
        session,
        store_id=store_id,
        period=period,
        source_type=source_type,
        source_id=source_id or f"src-{uuid4().hex[:10]}",
        currency=currency,
        origin="human",
        created_by=actor_id,
        on_behalf_of=None,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=lines,
        allow_closed_period=False,
        provenance_json={},
    )
    ap = Approval(
        id=uuid4(),
        target_type="Voucher",
        target_id=str(v.id),
        state="auto_effective",
        payload_hash=v.inputs_hash,
        requested_by=actor_id,
        requested_at=now,
        approver="system",
        decided_at=now,
        version=1,
        approval_type="voucher",
        risk_tier="high",
        actor_type="human",
        resolution={"mode": "auto_effective"},
        content_hash=v.inputs_hash,
        approver_ids=[],
        current_step=0,
    )
    session.add(ap)
    session.flush()
    post_approved_voucher(session, voucher_id=v.id, approval=ap, allow_closed_period=False)
    return v


def _mint_draft_voucher(
    session: Session,
    ctx: SeedContext,
    *,
    store_id: UUID | None,
    period: str = "2026-10",
    currency: str = "CNY",
) -> Voucher:
    accounts = resolve_posting_accounts(allow_placeholder=False)
    bank = accounts["bank_deposit"]
    rev = accounts["sales_revenue"]
    return create_balanced_voucher_draft(
        session,
        store_id=store_id,
        period=period,
        source_type="manual_seed",
        source_id=f"draft-{ctx.next_seq()}-{uuid4().hex[:6]}",
        currency=currency,
        origin="human",
        created_by=str(ctx.current_user_id),
        on_behalf_of=None,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=(
            VoucherLineDraft(
                1, bank.key, bank.code, bank.name, Decimal("100.0000"), Decimal("0"), "借", "s"
            ),
            VoucherLineDraft(
                2, rev.key, rev.code, rev.name, Decimal("0"), Decimal("100.0000"), "贷", "s"
            ),
        ),
        allow_closed_period=False,
        provenance_json={},
    )


def _mint_shipment(
    session: Session,
    ctx: SeedContext,
    *,
    origin_wh: UUID,
    dest_wh: UUID,
    sku_code: str,
) -> Shipment:
    now = datetime.now(UTC)
    ship_id = uuid4()
    ship = Shipment(
        id=ship_id,
        carrier_id=ctx.carrier_id,
        origin_warehouse_id=origin_wh,
        destination_warehouse_id=dest_wh,
        eta=date(2026, 12, 15),
        status="arrived",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(ship)
    session.flush()
    session.add(
        ShipmentLine(
            id=uuid4(),
            shipment_id=ship_id,
            line_no=1,
            internal_sku=sku_code,
            qty=10,
            batch_id=ctx.batch_a_id,
            move_amount_minor=Decimal("100.0000"),
        )
    )
    session.flush()
    return ship


def _mint_lcv(
    session: Session,
    ctx: SeedContext,
    *,
    store_id: UUID | None = None,
    shipment_id: UUID | None = None,
) -> LandedCostVoucher:
    now = datetime.now(UTC)
    lcv_id = uuid4()
    lcv = LandedCostVoucher(
        id=lcv_id,
        shipment_id=shipment_id or ctx.shipment_id,
        store_id=store_id,
        period="2026-10",
        basis="qty",
        status="draft",
        docstatus=0,
        total_cost=Decimal("100.0000"),
        tail_difference=Decimal("0.0000"),
        currency="CNY",
        voucher_id=None,
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(lcv)
    session.flush()
    session.add(
        LandedCostCharge(
            id=uuid4(),
            lcv_id=lcv_id,
            charge_type="freight",
            currency="CNY",
            amount_fc=Decimal("100.0000"),
            rate_text="1",
            amount_cny=Decimal("100.0000"),
            basis="qty",
            created_at=now,
        )
    )
    session.add(
        LandedCostAllocation(
            id=uuid4(),
            lcv_id=lcv_id,
            batch_id=ctx.batch_a_id,
            internal_sku=ctx.sku_a_code,
            warehouse_id=ctx.wh_1b_id,
            weight=10,
            qty_total=10,
            qty_sold=0,
            qty_on_hand=10,
            amount=Decimal("100.0000"),
            to_stock=Decimal("100.0000"),
            to_cogs=Decimal("0.0000"),
            tail_flag=False,
            created_at=now,
        )
    )
    session.flush()
    return lcv


def _mint_settlement(
    session: Session,
    ctx: SeedContext,
    *,
    store_id: UUID,
    currency: str = "CNY",
    total: Decimal = Decimal("500.0000"),
    period_end: datetime | None = None,
) -> Settlement:
    seq = ctx.next_seq()
    p_end = period_end or datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
    external_id = f"EXT-SET-{seq}-{uuid4().hex[:6]}"
    batch = insert_import_batch(
        session,
        connector_id="amazon.settlement_v2",
        connector_version="0.1.0",
        file_name=f"{external_id}.tsv",
        file_sha256=None,
        imported_at=p_end,
    )
    settle = insert_settlement(
        session,
        store_id=store_id,
        platform="amazon",
        external_id=external_id,
        period_start=p_end - timedelta(days=10),
        period_end=p_end,
        deposit_date=None,
        total=total,
        currency=currency,
        source_batch_id=batch.id,
    )
    raw = insert_raw_row(
        session,
        batch_id=batch.id,
        row_no=1,
        payload={"external-id": external_id, "amount": str(total)},
    )
    insert_settlement_line(
        session,
        settlement_id=settle.id,
        transaction_type="Order",
        order_id=f"AMZ-ORD-{seq}",
        order_item_code=None,
        sku=ctx.sku_a_code,
        qty=1,
        amount_type="ItemPrice",
        amount_description="Principal",
        amount=total,
        posted_at=p_end - timedelta(days=1),
        raw_row_id=raw.id,
    )
    session.flush()
    return settle


def _mint_cash_txn(
    session: Session,
    ctx: SeedContext,
    *,
    store_id: UUID,
    amount: Decimal = Decimal("500.0000"),
    currency: str = "CNY",
    reference_no: str | None = None,
) -> CashTransaction:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = CashTransaction(
        id=uuid4(),
        store_id=store_id,
        account_id="CMB-001",
        counterparty="Amazon",
        reference_no=reference_no or f"REF-{seq}",
        currency=currency,
        amount=amount,
        base_amount=amount,
        value_date=date(2026, 10, 22),
        status="unmatched",
        matched_ref=None,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_issue(session: Session, ctx: SeedContext, *, store_id: UUID) -> Issue:
    row = Issue(
        id=uuid4(),
        kind="AMOUNT_MISMATCH",
        severity="warning",
        detail_json={"store_id": str(store_id), "period": "2026-10"},
        status="open",
        created_at=datetime.now(UTC),
    )
    session.add(row)
    session.flush()
    return row


def _mint_sales_order(session: Session, ctx: SeedContext, *, store_id: UUID) -> SalesOrder:
    now = datetime(2026, 10, 15, 10, 0, tzinfo=UTC)
    seq = ctx.next_seq()
    so = SalesOrder(
        id=uuid4(),
        store_id=store_id,
        order_no=f"SO-{seq}-{uuid4().hex[:6]}",
        ordered_at=now,
        status="shipped",
        fulfillment="Merchant",
        currency="CNY",
        refund_amount_minor=Decimal("0.0000"),
        warehouse_id=ctx.wh_1_id,
        provenance_json={},
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(so)
    session.flush()
    session.add(
        SalesOrderLine(
            id=uuid4(),
            order_id=so.id,
            line_no=1,
            internal_sku=ctx.sku_a_code,
            title="P3测试商品A",
            qty=2,
            unit_price_amount=Decimal("100.0000"),
            currency="CNY",
        )
    )
    session.flush()
    return so


def _mint_fx_revaluation(
    session: Session, ctx: SeedContext, *, period: str = "2026-10"
) -> FxRevaluation:
    now = datetime.now(UTC)
    row = FxRevaluation(
        id=uuid4(),
        period=period,
        currency="USD",
        base_currency="CNY",
        base_cny=Decimal("0.0000"),
        revalued_cny=Decimal("0.0000"),
        diff_cny=Decimal("0.0000"),
        rate_text="0.0000",
        reversal_policy="no_reversal",
        status="draft",
        voucher_id=None,
        reversal_voucher_id=None,
        details_json={
            "items": [
                {
                    "accountKey": "platform_receivable",
                    "balanceFc": "100.0000",
                    "baseCny": "710.0000",
                }
            ]
        },
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_opening_batch(
    session: Session, ctx: SeedContext, *, status: str = "balanced"
) -> OpeningBatch:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    year = 2010 + (seq // 12)
    month = (seq % 12) + 1
    period = f"{year:04d}-{month:02d}"
    ob = OpeningBatch(
        id=uuid4(),
        as_of=date(year, month, 1),
        period=period,
        status=status,
        balances_json=[
            {"accountKey": "bank_deposit", "debitMinor": 5_000_000, "creditMinor": 0},
            {"accountKey": "opening_equity", "debitMinor": 0, "creditMinor": 5_000_000},
        ],
        trial_debit=Decimal("500.0000"),
        trial_credit=Decimal("500.0000"),
        stock_total=Decimal("0.0000"),
        voucher_id=None,
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(ob)
    session.flush()
    return ob


def _mint_vat_return(session: Session, ctx: SeedContext, *, store_id: UUID) -> VatReturn:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = VatReturn(
        id=uuid4(),
        store_id=store_id,
        country="GB",
        period=f"{2010 + (seq // 12):04d}-{(seq % 12) + 1:02d}",
        currency="GBP",
        amount=Decimal("100.0000"),
        platform_collected=True,
        accrual_only=True,
        status="draft",
        voucher_id=None,
        submitted_by=None,
        submitted_at=None,
        details_json={"amountCny": "900.0000"},
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_rebate_case(session: Session, ctx: SeedContext, *, store_id: UUID) -> ExportRebateCase:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = ExportRebateCase(
        id=uuid4(),
        case_no=f"REB-M-{seq}-{uuid4().hex[:6]}",
        store_id=store_id,
        purchase_order_id=None,
        sales_order_id=None,
        period="2026-10",
        currency="CNY",
        rebate_amount=Decimal("200.0000"),
        docs_json=[
            {"docType": "customs_declaration", "fileName": "cd.pdf"},
            {"docType": "vat_invoice", "fileName": "inv.pdf"},
            {"docType": "fx_receipt", "fileName": "fx.pdf"},
            {"docType": "bill_of_lading", "fileName": "bl.pdf"},
        ],
        completeness="complete",
        status="complete",
        validation_summary_json={"complete": True},
        filed_by=None,
        filed_at=None,
        filing_ref=None,
        version=1,
        created_by=None,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_policy(session: Session, ctx: SeedContext) -> ExpensePolicy:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = ExpensePolicy(
        id=uuid4(),
        code=f"POL-M-{seq}-{uuid4().hex[:6]}",
        name=f"测试标准-{seq}",
        category="travel",
        currency="CNY",
        cap_amount=Decimal("500.0000"),
        rules_json={},
        active=True,
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_budget(session: Session, ctx: SeedContext, *, department: str = "dept_default") -> Budget:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = Budget(
        id=uuid4(),
        department=department,
        period=f"{2040 + (seq // 12):04d}-{(seq % 12) + 1:02d}",
        currency="CNY",
        amount=Decimal("10000.0000"),
        used=Decimal("100.0000"),
        status="active",
        adjustments_json=[],
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_claim(
    session: Session,
    ctx: SeedContext,
    *,
    employee_id: UUID,
    department: str = "dept_default",
    status: str = "draft",
) -> ExpenseClaim:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = ExpenseClaim(
        id=uuid4(),
        claim_no=f"EXP-M-{seq}-{uuid4().hex[:6]}",
        employee_id=employee_id,
        department=department,
        currency="CNY",
        total=Decimal("100.0000"),
        lines_json=[
            {
                "category": "office",
                "description": "办公用品",
                "amount": {"amountMinor": 1_000_000, "currency": "CNY"},
            }
        ],
        attachments_json=[],
        status=status,
        origin="human",
        budget_id=None,
        travel_request_id=None,
        policy_id=None,
        voucher_id=None,
        paid_by=None,
        paid_at=None,
        payment_account=None,
        version=1,
        created_by=employee_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_loan(
    session: Session,
    ctx: SeedContext,
    *,
    employee_id: UUID,
    department: str = "dept_default",
    status: str = "draft",
) -> EmployeeAdvance:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = EmployeeAdvance(
        id=uuid4(),
        loan_no=f"LN-M-{seq}-{uuid4().hex[:6]}",
        employee_id=employee_id,
        department=department,
        currency="CNY",
        amount=Decimal("200.0000"),
        outstanding=Decimal("200.0000"),
        reason="矩阵差旅借款",
        status=status,
        repayments_json=[],
        offset_claim_id=None,
        voucher_id=None,
        version=1,
        created_by=employee_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_trip(
    session: Session,
    ctx: SeedContext,
    *,
    employee_id: UUID,
    department: str = "dept_default",
    status: str = "draft",
) -> TravelRequest:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    row = TravelRequest(
        id=uuid4(),
        trip_no=f"TRP-M-{seq}-{uuid4().hex[:6]}",
        employee_id=employee_id,
        department=department,
        destination="深圳",
        purpose="仓库巡检",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 3),
        currency="CNY",
        budget=Decimal("500.0000"),
        status=status,
        matched_claim_id=None,
        version=1,
        created_by=employee_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_twin_drift(
    session: Session,
    ctx: SeedContext,
    *,
    store_id: UUID | None,
    warehouse_id: UUID | None,
    money_impact: bool = False,
) -> TwinDrift:
    now = datetime.now(UTC)
    row = TwinDrift(
        id=uuid4(),
        handler="none",
        agent_attempts=0,
        assignee_user_id=ctx.admin_user_id,
        money_impact=money_impact,
        entity_type="Listing",
        entity_id=ctx.store_a_id if store_id else ctx.wh_1_id,
        store_id=store_id,
        warehouse_id=warehouse_id,
        field="price" if money_impact else "title",
        system_value_json="100.0000" if money_impact else "old",
        external_value_json="110.0000" if money_impact else "new",
        external_source="amazon_report",
        detected_at=now,
        status="open",
        correction_ref=None,
        resolution_note=None,
        escalation_json={},
        version=1,
        created_by=ctx.admin_user_id,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _mint_twin_scenario(
    session: Session,
    ctx: SeedContext,
    *,
    store_id: UUID,
    warehouse_id: UUID,
    status: str = "draft",
) -> TwinScenario:
    now = datetime.now(UTC)
    seq = ctx.next_seq()
    baseline = {
        "currency": "CNY",
        "horizonDays": 30,
        "initialStockQty": 100,
        "addedStockQty": 0,
        "dailySalesQty": "3.0000",
        "avgPrice": "100.0000",
        "avgUnitCost": "20.0000",
        "feeRate": "0.1500",
        "baseCash": "1000.0000",
        "extraCashOutflow": "0.0000",
        "extraCost": "0.0000",
        "storeIds": [str(store_id)],
        "warehouseIds": [str(warehouse_id)],
        "stockDays": "30.0000",
        "totalStockQty": 100,
        "cashMinor": 10_000_000,
        "grossProfitMinor": 2_000_000,
        "cash": {"amountMinor": 10_000_000, "currency": "CNY"},
        "grossProfit": {"amountMinor": 2_000_000, "currency": "CNY"},
    }
    row = TwinScenario(
        id=uuid4(),
        name=f"矩阵推演-{seq}",
        base_snapshot_id=ctx.twin_snapshot_id,
        status=status,
        assumptions_json={"storeId": str(store_id), "warehouseId": str(warehouse_id)},
        simulated_actions_json=[
            {
                "actionId": "StockCount.create",
                "params": {"warehouseId": str(warehouse_id), "deltaQty": 2},
                "effect": {"stockQtyDelta": 2},
            }
        ],
        results_json={
            "baseline": baseline,
            "projected": baseline,
            "diff": {
                "currency": "CNY",
                "stockDaysDelta": "0.0000",
                "cashDeltaMinor": 0,
                "grossProfitDeltaMinor": 0,
                "cashDelta": {"amountMinor": 0, "currency": "CNY"},
                "grossProfitDelta": {"amountMinor": 0, "currency": "CNY"},
                "totalStockQtyDelta": 0,
            },
        },
        promoted_refs_json=[],
        owner_id=ctx.admin_user_id,
        version=1,
        created_at=now,
        updated_at=now,
        provenance_json={},
    )
    session.add(row)
    session.flush()
    return row


def _seed_context(session: Session) -> SeedContext:
    now = datetime.now(UTC)
    admin_user = create_user(
        session, username=f"p3-seed-admin-{uuid4().hex[:6]}", password=_TEST_PASSWORD, roles=()
    )
    other_user = create_user(
        session, username=f"p3-seed-other-{uuid4().hex[:6]}", password=_TEST_PASSWORD, roles=()
    )
    session.add(UserRole(user_id=admin_user.id, role=Role.ADMIN.value, granted_at=now))
    session.add(UserRole(user_id=other_user.id, role=Role.FINANCE.value, granted_at=now))
    session.flush()

    store_a = Store(
        id=uuid4(),
        name=f"P3矩阵店A-{uuid4().hex[:6]}",
        platform="amazon",
        marketplace="amazon.com",
        currency="CNY",
        legal_entity="主体A",
    )
    store_b = Store(
        id=uuid4(),
        name=f"P3矩阵店B-{uuid4().hex[:6]}",
        platform="amazon",
        marketplace="amazon.de",
        currency="EUR",
        legal_entity="主体B",
    )
    session.add_all([store_a, store_b])
    session.flush()

    wh_1_id = _ensure_warehouse(session, name=f"P3矩阵仓1A-{uuid4().hex[:6]}")
    wh_1b_id = _ensure_warehouse(session, name=f"P3矩阵仓1B-{uuid4().hex[:6]}")
    wh_2_id = _ensure_warehouse(session, name=f"P3矩阵仓2-{uuid4().hex[:6]}")
    _ensure_transit_warehouse(session)

    sku_a_code = f"P3-SKU-A-{uuid4().hex[:6]}"
    sku_b_code = f"P3-SKU-B-{uuid4().hex[:6]}"
    session.add_all(
        [
            Sku(
                id=uuid4(),
                store_id=store_a.id,
                platform_sku=f"PSKU-{sku_a_code}",
                internal_sku=sku_a_code,
                title="P3测试商品A",
                aliases_json=[],
                active=True,
                created_at=now,
                updated_at=now,
            ),
            Sku(
                id=uuid4(),
                store_id=store_b.id,
                platform_sku=f"PSKU-{sku_b_code}",
                internal_sku=sku_b_code,
                title="P3测试商品B",
                aliases_json=[],
                active=True,
                created_at=now,
                updated_at=now,
            ),
            SkuCost(
                id=uuid4(),
                internal_sku=sku_a_code,
                valid_from=datetime(2026, 1, 1, tzinfo=UTC),
                valid_to=datetime(2027, 1, 1, tzinfo=UTC),
                unit_cost=Decimal("20.0000"),
                currency="CNY",
                freight_per_unit=Decimal("5.0000"),
                period="2026-10",
                source="manual",
                status="effective",
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            ),
        ]
    )
    session.flush()

    batch_a = Batch(
        id=uuid4(),
        batch_no=f"BAT-P3-{uuid4().hex[:6]}",
        internal_sku=sku_a_code,
        expires_at=date(2027, 12, 31),
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(batch_a)
    session.flush()

    # 库存余额 200.0000 CNY，并在 2026-01 写入匹配 1405 凭证，保证任意 2032+ 期间结账对账平衡
    post_stock_movement(
        session,
        warehouse_id=wh_1_id,
        internal_sku=sku_a_code,
        batch_id=batch_a.id,
        qty_delta=10,
        value_delta_minor=2_000_000,
        source_type="opening_seed",
        source_id=uuid4(),
        posted_at=datetime(2026, 1, 15, 8, 0, tzinfo=UTC),
        currency="CNY",
        is_sellable=True,
    )
    accounts = resolve_posting_accounts(allow_placeholder=False)
    _mint_posted_voucher(
        session,
        store_id=None,
        period="2026-01",
        lines=(
            VoucherLineDraft(
                1,
                "inventory",
                accounts["inventory"].code,
                accounts["inventory"].name,
                Decimal("200.0000"),
                Decimal("0"),
                "期初库存",
                "seed-inv",
            ),
            VoucherLineDraft(
                2,
                "opening_equity",
                accounts["opening_equity"].code,
                accounts["opening_equity"].name,
                Decimal("0"),
                Decimal("200.0000"),
                "期初实收资本",
                "seed-eq",
            ),
        ),
    )

    # 日汇率与月汇率（覆盖 2026-10/11 与当日）
    for rate_dt in (
        date(2026, 10, 20),
        date(2026, 10, 31),
        date(2026, 11, 30),
        datetime.now(UTC).date(),
    ):
        for ccy, num in (("USD", 72000), ("EUR", 78000), ("GBP", 90000)):
            session.add(
                FxRateDaily(
                    id=uuid4(),
                    rate_date=rate_dt,
                    from_ccy=ccy,
                    to_ccy="CNY",
                    rate_num=num,
                    rate_den=10000,
                    source="中国货币网中间价",
                    status="approved",
                    requested_by=None,
                    approved_by=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
    for period_txt in ("2026-10", "2026-11"):
        for ccy, rate_val in (
            ("USD", Decimal("7.2000")),
            ("EUR", Decimal("7.8000")),
            ("GBP", Decimal("9.0000")),
        ):
            session.add(
                FxRate(
                    id=uuid4(),
                    period=period_txt,
                    from_ccy=ccy,
                    to_ccy="CNY",
                    rate=rate_val,
                    source="manual",
                )
            )

    supplier = Supplier(
        id=uuid4(),
        name=f"P3供应商-{uuid4().hex[:6]}",
        tax_id="TAX91310000999",
        bank_account="6222021001122999",
        aliases_json=[],
        currency="CNY",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    carrier = Carrier(
        id=uuid4(),
        name=f"P3物流商-{uuid4().hex[:6]}",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add_all([supplier, carrier])
    session.flush()

    po = PurchaseOrder(
        id=uuid4(),
        supplier_id=supplier.id,
        warehouse_id=wh_1_id,
        currency="CNY",
        fx_rate=Decimal("1.0000"),
        total_amount=Decimal("200.0000"),
        base_total_amount=Decimal("200.0000"),
        status="received",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(po)
    session.flush()
    po_line = PurchaseOrderLine(
        id=uuid4(),
        po_id=po.id,
        line_no=1,
        internal_sku=sku_a_code,
        qty=10,
        received_qty=10,
        unit_price="20.0000",
        expected_at=datetime(2026, 12, 1, tzinfo=UTC),
        line_amount=Decimal("200.0000"),
        base_line_amount=Decimal("200.0000"),
    )
    session.add(po_line)
    session.flush()

    receipt = PurchaseReceipt(
        id=uuid4(),
        po_id=po.id,
        supplier_id=supplier.id,
        warehouse_id=wh_1_id,
        occurred_at=datetime(2026, 10, 10, 8, 0, tzinfo=UTC),
        currency="CNY",
        total_amount=Decimal("200.0000"),
        base_total_amount=Decimal("200.0000"),
        status="confirmed",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(receipt)
    session.flush()
    session.add(
        PurchaseReceiptLine(
            id=uuid4(),
            receipt_id=receipt.id,
            po_line_id=po_line.id,
            line_no=1,
            internal_sku=sku_a_code,
            qty=10,
            line_amount=Decimal("200.0000"),
            base_line_amount=Decimal("200.0000"),
        )
    )

    statement = SupplierStatement(
        id=uuid4(),
        supplier_id=supplier.id,
        period="2026-10",
        currency="CNY",
        balance_amount=Decimal("200.0000"),
        status="confirmed",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(statement)

    # 费用映射规则（用于结算清分）
    session.add(
        MappingRule(
            id=uuid4(),
            rule_key=f"fee-{uuid4().hex[:8]}",
            rule_version="v1",
            kind="fee",
            version=1,
            body_json={
                "storeId": str(store_a.id),
                "amountType": "ItemPrice",
                "amountDescription": "Principal",
                "feeCategory": "principal",
                "bucket": "sales_revenue",
            },
            status="active",
            verified=True,
            created_by=admin_user.id,
            created_at=now,
            updated_at=now,
        )
    )

    # 利润快照（用于 vouchers/from-profit）
    session.add(
        ProfitSnapshot(
            id=uuid4(),
            period="2026-10",
            internal_sku=sku_a_code,
            store_id=store_a.id,
            revenue=Decimal("500.0000"),
            fees=Decimal("50.0000"),
            refunds=Decimal("0"),
            cogs=Decimal("100.0000"),
            freight=Decimal("20.0000"),
            ads=Decimal("10.0000"),
            profit=Decimal("320.0000"),
            currency="CNY",
            calc_version="v1",
            inputs_hash=hashlib.sha256(f"prof-{uuid4()}".encode()).hexdigest(),
            qty_sold=5,
            qty_refunded=0,
            qty_net=5,
            status="ok",
        )
    )

    # 已结账期间（用于 reopen-requests）
    closed_period = "2026-08"
    closing_voucher = _mint_posted_voucher(
        session,
        store_id=None,
        period=closed_period,
        source_type="period_closing",
        lines=(
            VoucherLineDraft(
                1,
                "sales_revenue",
                accounts["sales_revenue"].code,
                accounts["sales_revenue"].name,
                Decimal("10.0000"),
                Decimal("0"),
                "结转损益",
                "close-seed",
            ),
            VoucherLineDraft(
                2,
                "current_year_profit",
                accounts["current_year_profit"].code,
                accounts["current_year_profit"].name,
                Decimal("0"),
                Decimal("10.0000"),
                "本年利润",
                "close-seed",
            ),
        ),
        actor_id=str(other_user.id),
    )
    session.add(
        AccountingPeriod(
            id=uuid4(),
            period=closed_period,
            status="closed",
            closing_voucher_id=closing_voucher.id,
            closed_by=other_user.id,
            closed_at=now,
            checklist_json=[],
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
    )

    ctx = SeedContext(
        store_a_id=store_a.id,
        store_b_id=store_b.id,
        wh_1_id=wh_1_id,
        wh_1b_id=wh_1b_id,
        wh_2_id=wh_2_id,
        sku_a_code=sku_a_code,
        sku_b_code=sku_b_code,
        batch_a_id=batch_a.id,
        supplier_id=supplier.id,
        carrier_id=carrier.id,
        po_id=po.id,
        receipt_id=receipt.id,
        statement_id=statement.id,
        shipment_id=uuid4(),
        lcv_id=uuid4(),
        sales_order_id=uuid4(),
        order_id=uuid4(),
        settlement_id=uuid4(),
        issue_id=uuid4(),
        cash_txn_id=uuid4(),
        voucher_draft_id=uuid4(),
        voucher_posted_id=uuid4(),
        fx_reval_id=uuid4(),
        opening_balanced_id=uuid4(),
        opening_draft_id=uuid4(),
        closed_period=closed_period,
        vat_return_id=uuid4(),
        rebate_case_id=uuid4(),
        policy_id=uuid4(),
        budget_id=uuid4(),
        claim_draft_id=uuid4(),
        claim_approved_id=uuid4(),
        loan_draft_id=uuid4(),
        loan_paid_id=uuid4(),
        trip_draft_id=uuid4(),
        trip_approved_id=uuid4(),
        twin_drift_id=uuid4(),
        twin_snapshot_id=uuid4(),
        twin_scenario_id=uuid4(),
        admin_user_id=admin_user.id,
        other_user_id=other_user.id,
        current_user_id=admin_user.id,
    )

    ship = _mint_shipment(session, ctx, origin_wh=wh_1_id, dest_wh=wh_1b_id, sku_code=sku_a_code)
    ctx.shipment_id = ship.id
    ctx.lcv_id = _mint_lcv(session, ctx, store_id=None, shipment_id=ship.id).id
    ctx.sales_order_id = _mint_sales_order(session, ctx, store_id=store_a.id).id
    ctx.settlement_id = _mint_settlement(session, ctx, store_id=store_a.id).id
    ctx.issue_id = _mint_issue(session, ctx, store_id=store_a.id).id
    ctx.cash_txn_id = _mint_cash_txn(session, ctx, store_id=store_a.id).id
    ctx.voucher_draft_id = _mint_draft_voucher(session, ctx, store_id=store_a.id).id
    ctx.voucher_posted_id = _mint_posted_voucher(
        session,
        store_id=store_a.id,
        period="2026-10",
        lines=(
            VoucherLineDraft(
                1,
                "bank_deposit",
                accounts["bank_deposit"].code,
                accounts["bank_deposit"].name,
                Decimal("50.0000"),
                Decimal("0"),
                "过账借",
                "post-seed",
            ),
            VoucherLineDraft(
                2,
                "sales_revenue",
                accounts["sales_revenue"].code,
                accounts["sales_revenue"].name,
                Decimal("0"),
                Decimal("50.0000"),
                "过账贷",
                "post-seed",
            ),
        ),
        actor_id=str(admin_user.id),
    ).id
    ctx.fx_reval_id = _mint_fx_revaluation(session, ctx).id
    ctx.opening_balanced_id = _mint_opening_batch(session, ctx, status="balanced").id
    ctx.opening_draft_id = _mint_opening_batch(session, ctx, status="draft").id
    ctx.vat_return_id = _mint_vat_return(session, ctx, store_id=store_a.id).id
    ctx.rebate_case_id = _mint_rebate_case(session, ctx, store_id=store_a.id).id
    ctx.policy_id = _mint_policy(session, ctx).id
    ctx.budget_id = _mint_budget(session, ctx, department="dept_default").id
    ctx.claim_draft_id = _mint_claim(
        session, ctx, employee_id=admin_user.id, department="dept_default", status="draft"
    ).id
    ctx.claim_approved_id = _mint_claim(
        session, ctx, employee_id=admin_user.id, department="dept_default", status="approved"
    ).id
    ctx.loan_draft_id = _mint_loan(
        session, ctx, employee_id=admin_user.id, department="dept_default", status="draft"
    ).id
    ctx.loan_paid_id = _mint_loan(
        session, ctx, employee_id=admin_user.id, department="dept_default", status="paid"
    ).id
    ctx.trip_draft_id = _mint_trip(
        session, ctx, employee_id=admin_user.id, department="dept_default", status="draft"
    ).id
    ctx.trip_approved_id = _mint_trip(
        session, ctx, employee_id=admin_user.id, department="dept_default", status="approved"
    ).id

    snap = TwinSnapshot(
        id=uuid4(),
        as_of=now,
        kind="manual",
        hash=hashlib.sha256(f"snap-{uuid4()}".encode()).hexdigest(),
        scope_json=[f"store:{store_a.id}", f"warehouse:{wh_1_id}"],
        state_json={"totalStockQty": 10},
        created_by=admin_user.id,
        created_at=now,
        provenance_json={},
    )
    session.add(snap)
    session.flush()
    ctx.twin_snapshot_id = snap.id
    ctx.twin_drift_id = _mint_twin_drift(
        session, ctx, store_id=store_a.id, warehouse_id=wh_1_id, money_impact=False
    ).id
    ctx.twin_scenario_id = _mint_twin_scenario(
        session, ctx, store_id=store_a.id, warehouse_id=wh_1_id
    ).id
    return ctx


def _static_get(path: str) -> Callable[[Session, SeedContext, bool], PreparedRequest]:
    def prepare(_session: Session, _ctx: SeedContext, _fresh: bool) -> PreparedRequest:
        return PreparedRequest(path=path)

    return prepare


# ---------------------------------------------------------------------------
# 各端点 PreparedRequest 构造器
# ---------------------------------------------------------------------------


def _prep_cogs_create(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            "/api/v1/accounting/cogs-runs",
            json={"period": "2026-10", "storeId": str(ctx.store_a_id)},
            headers=_idem_header(ctx, "cogs"),
        )
    period = ctx.next_cogs_period()
    year, month = (int(x) for x in period.split("-"))
    posted_at = datetime(year, month, 10, 8, 0, tzinfo=UTC)
    # 一进一出保持 StockBalance 总额与 1405 完全一致，同时产出该月销售出库成本流水
    post_stock_movement(
        session,
        warehouse_id=ctx.wh_1_id,
        internal_sku=ctx.sku_a_code,
        batch_id=ctx.batch_a_id,
        qty_delta=1,
        value_delta_minor=10_000,
        source_type="opening_seed",
        source_id=uuid4(),
        posted_at=posted_at - timedelta(days=1),
        currency="CNY",
        is_sellable=True,
    )
    post_stock_movement(
        session,
        warehouse_id=ctx.wh_1_id,
        internal_sku=ctx.sku_a_code,
        batch_id=ctx.batch_a_id,
        qty_delta=-1,
        value_delta_minor=-10_000,
        source_type="sales_order_ship",
        source_id=ctx.sales_order_id,
        posted_at=posted_at,
        currency="CNY",
        is_sellable=True,
    )
    return PreparedRequest(
        "/api/v1/accounting/cogs-runs",
        json={"period": period, "storeId": str(ctx.store_a_id)},
        headers=_idem_header(ctx, "cogs"),
    )


def _prep_fx_reval_draft(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    reval_id = _mint_fx_revaluation(session, ctx).id if fresh else ctx.fx_reval_id
    return PreparedRequest(
        f"/api/v1/accounting/fx-revaluations/{reval_id}/draft",
        json={"expectedVersion": 1},
        headers=_idem_header(ctx, "fx"),
    )


def _prep_lcv_create(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/accounting/landed-cost-vouchers",
        json={
            "shipmentId": str(ctx.shipment_id),
            "period": "2026-10",
            "basis": "qty",
            "charges": [
                {"chargeType": "freight", "amount": {"amountMinor": 10000, "currency": "CNY"}}
            ],
        },
        headers=_idem_header(ctx, "lcv-create"),
    )


def _prep_lcv_get(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/accounting/landed-cost-vouchers/{ctx.lcv_id}")


def _prep_lcv_submit(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    lcv_id = _mint_lcv(session, ctx, store_id=None).id if fresh else ctx.lcv_id
    return PreparedRequest(
        f"/api/v1/accounting/landed-cost-vouchers/{lcv_id}/submit",
        json={"expectedVersion": 1},
        headers=_idem_header(ctx, "lcv-sub"),
    )


def _prep_opening_trial(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    ob_id = _mint_opening_batch(session, ctx, status="draft").id if fresh else ctx.opening_draft_id
    return PreparedRequest(
        "/api/v1/accounting/opening/trial",
        json={"openingId": str(ob_id)},
        headers=_idem_header(ctx, "open-trial"),
    )


def _prep_opening_activate(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    ob_id = (
        _mint_opening_batch(session, ctx, status="balanced").id
        if fresh
        else ctx.opening_balanced_id
    )
    return PreparedRequest(
        "/api/v1/accounting/opening/activate",
        json={"openingId": str(ob_id)},
        headers=_idem_header(ctx, "open-act"),
    )


def _prep_period_close(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            "/api/v1/accounting/periods/2031-12/close",
            json={"comment": "矩阵结账确认"},
            headers=_idem_header(ctx, "p-close"),
        )
    period = ctx.next_period()
    # 确保当前累计 StockBalance 与已过账 1405/1402 一致，使 7 项结账清单通过
    total_stock_minor = sum(
        to_amount_minor(row.balance_amount_minor) for row in session.scalars(select(StockBalance))
    )
    inv_lines = session.execute(
        select(VoucherLine.debit, VoucherLine.credit)
        .join(Voucher, Voucher.id == VoucherLine.voucher_id)
        .where(
            Voucher.state == "posted",
            Voucher.period <= period,
            VoucherLine.account_key.in_(("inventory", "inventory_in_transit")),
        )
    ).all()
    gl_inv_minor = sum(to_amount_minor(d) - to_amount_minor(c) for d, c in inv_lines)
    diff_minor = total_stock_minor - gl_inv_minor
    if diff_minor != 0:
        accounts = resolve_posting_accounts(allow_placeholder=False)
        amt = abs(Decimal(diff_minor).scaleb(-4))
        if diff_minor > 0:
            l1 = VoucherLineDraft(
                1,
                "inventory",
                accounts["inventory"].code,
                accounts["inventory"].name,
                amt,
                Decimal("0"),
                "对账调平",
                "reconcile",
            )
            l2 = VoucherLineDraft(
                2,
                "ap",
                accounts["ap"].code,
                accounts["ap"].name,
                Decimal("0"),
                amt,
                "对账调平",
                "reconcile",
            )
        else:
            l1 = VoucherLineDraft(
                1,
                "ap",
                accounts["ap"].code,
                accounts["ap"].name,
                amt,
                Decimal("0"),
                "对账调平",
                "reconcile",
            )
            l2 = VoucherLineDraft(
                2,
                "inventory",
                accounts["inventory"].code,
                accounts["inventory"].name,
                Decimal("0"),
                amt,
                "对账调平",
                "reconcile",
            )
        _mint_posted_voucher(session, store_id=None, period=period, lines=(l1, l2))
    return PreparedRequest(
        f"/api/v1/accounting/periods/{period}/close",
        json={"comment": "矩阵结账确认"},
        headers=_idem_header(ctx, "p-close"),
    )


def _prep_period_reopen(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            f"/api/v1/accounting/periods/{ctx.closed_period}/reopen-requests",
            json={"reason": "补录费用调整", "impact": "重算该期报表"},
            headers=_idem_header(ctx, "p-reopen"),
        )
    period = ctx.next_period()
    accounts = resolve_posting_accounts(allow_placeholder=False)
    cv = _mint_posted_voucher(
        session,
        store_id=None,
        period=period,
        source_type="period_closing",
        lines=(
            VoucherLineDraft(
                1,
                "sales_revenue",
                accounts["sales_revenue"].code,
                accounts["sales_revenue"].name,
                Decimal("10"),
                Decimal("0"),
                "结转",
                "r",
            ),
            VoucherLineDraft(
                2,
                "current_year_profit",
                accounts["current_year_profit"].code,
                accounts["current_year_profit"].name,
                Decimal("0"),
                Decimal("10"),
                "结转",
                "r",
            ),
        ),
        actor_id=str(ctx.other_user_id),
    )
    now = datetime.now(UTC)
    session.add(
        AccountingPeriod(
            id=uuid4(),
            period=period,
            status="closed",
            closing_voucher_id=cv.id,
            closed_by=ctx.other_user_id,
            closed_at=now,
            checklist_json=[],
            version=1,
            created_at=now,
            updated_at=now,
            provenance_json={},
        )
    )
    session.flush()
    return PreparedRequest(
        f"/api/v1/accounting/periods/{period}/reopen-requests",
        json={"reason": "补录费用调整", "impact": "重算该期报表"},
        headers=_idem_header(ctx, "p-reopen"),
    )


def _prep_budget_get(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/budget/budgets/{ctx.budget_id}")


def _prep_budget_patch(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    bid = _mint_budget(session, ctx).id if fresh else ctx.budget_id
    return PreparedRequest(
        f"/api/v1/budget/budgets/{bid}",
        json={"expectedVersion": 1, "amountMinor": 12_000_000},
        headers=_idem_header(ctx, "bud-patch"),
    )


def _prep_budget_adjust(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    bid = _mint_budget(session, ctx).id if fresh else ctx.budget_id
    return PreparedRequest(
        f"/api/v1/budget/budgets/{bid}/adjustments",
        json={"expectedVersion": 1, "deltaMinor": 1_000_000, "reason": "矩阵扩容"},
        headers=_idem_header(ctx, "bud-adj"),
    )


def _prep_claim_create(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/expense/claims",
        json={
            "department": "dept_default",
            "currency": "CNY",
            "lines": [
                {"category": "office", "amount": {"amountMinor": 50_0000, "currency": "CNY"}}
            ],
        },
        headers=_idem_header(ctx, "clm-create"),
    )


def _prep_claim_get(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    cid = (
        _mint_claim(session, ctx, employee_id=ctx.current_user_id).id
        if fresh
        else ctx.claim_draft_id
    )
    return PreparedRequest(f"/api/v1/expense/claims/{cid}")


def _prep_claim_patch(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    cid = (
        _mint_claim(session, ctx, employee_id=ctx.current_user_id).id
        if fresh
        else ctx.claim_draft_id
    )
    return PreparedRequest(
        f"/api/v1/expense/claims/{cid}",
        json={"expectedVersion": 1, "overCapReason": "矩阵修改说明"},
        headers=_idem_header(ctx, "clm-patch"),
    )


def _prep_claim_submit(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    cid = (
        _mint_claim(session, ctx, employee_id=ctx.current_user_id).id
        if fresh
        else ctx.claim_draft_id
    )
    return PreparedRequest(
        f"/api/v1/expense/claims/{cid}/submit",
        json={"expectedVersion": 1, "comment": "提交矩阵审批"},
        headers=_idem_header(ctx, "clm-sub"),
    )


def _prep_claim_pay(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    cid = (
        _mint_claim(session, ctx, employee_id=ctx.current_user_id, status="approved").id
        if fresh
        else ctx.claim_approved_id
    )
    return PreparedRequest(
        f"/api/v1/expense/claims/{cid}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11", "expectedVersion": 1},
        headers=_idem_header(ctx, "clm-pay"),
    )


def _prep_loan_create(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/expense/loans",
        json={
            "department": "dept_default",
            "currency": "CNY",
            "amountMinor": 1_000_000,
            "reason": "矩阵备用金",
        },
        headers=_idem_header(ctx, "ln-create"),
    )


def _prep_loan_get(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    lid = (
        _mint_loan(session, ctx, employee_id=ctx.current_user_id).id if fresh else ctx.loan_draft_id
    )
    return PreparedRequest(f"/api/v1/expense/loans/{lid}")


def _prep_loan_pay(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    lid = (
        _mint_loan(session, ctx, employee_id=ctx.current_user_id, status="approved").id
        if fresh
        else ctx.loan_draft_id
    )
    return PreparedRequest(
        f"/api/v1/expense/loans/{lid}/pay",
        json={"paymentAccount": "CMB-001", "period": "2026-11", "expectedVersion": 1},
        headers=_idem_header(ctx, "ln-pay"),
    )


def _prep_loan_repay(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    lid = (
        _mint_loan(session, ctx, employee_id=ctx.current_user_id, status="paid").id
        if fresh
        else ctx.loan_paid_id
    )
    return PreparedRequest(
        f"/api/v1/expense/loans/{lid}/repay",
        json={"amountMinor": 500_000, "period": "2026-11", "expectedVersion": 1},
        headers=_idem_header(ctx, "ln-repay"),
    )


def _prep_loan_offset(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            f"/api/v1/expense/loans/{ctx.loan_paid_id}/offset",
            json={"claimId": str(ctx.claim_approved_id), "period": "2026-11"},
            headers=_idem_header(ctx, "ln-offset"),
        )
    lid = _mint_loan(session, ctx, employee_id=ctx.current_user_id, status="paid").id
    cid = _mint_claim(session, ctx, employee_id=ctx.current_user_id, status="approved").id
    return PreparedRequest(
        f"/api/v1/expense/loans/{lid}/offset",
        json={"claimId": str(cid), "period": "2026-11", "expectedVersion": 1},
        headers=_idem_header(ctx, "ln-offset"),
    )


def _prep_policy_create(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    seq = ctx.next_seq()
    return PreparedRequest(
        "/api/v1/expense/policies",
        json={
            "code": f"POL-API-{seq}-{uuid4().hex[:5]}",
            "name": f"接口新建标准-{seq}",
            "category": "travel",
            "currency": "CNY",
            "capAmount": {"amountMinor": 3_000_000, "currency": "CNY"},
            "active": True,
        },
        headers=_idem_header(ctx, "pol-create"),
    )


def _prep_policy_patch(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    pid = _mint_policy(session, ctx).id if fresh else ctx.policy_id
    return PreparedRequest(
        f"/api/v1/expense/policies/{pid}",
        json={"name": f"标准更新-{ctx.next_seq()}", "expectedVersion": 1},
        headers=_idem_header(ctx, "pol-patch"),
    )


def _prep_trip_create(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/expense/trips",
        json={
            "department": "dept_default",
            "destination": "广州",
            "purpose": "展会考察",
            "startDate": "2026-11-10",
            "endDate": "2026-11-12",
            "currency": "CNY",
            "budgetMinor": 3_000_000,
        },
        headers=_idem_header(ctx, "trp-create"),
    )


def _prep_trip_submit(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    tid = (
        _mint_trip(session, ctx, employee_id=ctx.current_user_id, status="draft").id
        if fresh
        else ctx.trip_draft_id
    )
    return PreparedRequest(
        f"/api/v1/expense/trips/{tid}/submit",
        json={"expectedVersion": 1},
        headers=_idem_header(ctx, "trp-sub"),
    )


def _prep_trip_match_sugg(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    tid = (
        _mint_trip(session, ctx, employee_id=ctx.current_user_id, status="approved").id
        if fresh
        else ctx.trip_approved_id
    )
    return PreparedRequest(
        f"/api/v1/expense/trips/{tid}/match-suggestion",
        json={"limit": 5},
        headers=_idem_header(ctx, "trp-sugg"),
    )


def _prep_trip_match(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            f"/api/v1/expense/trips/{ctx.trip_approved_id}/match",
            json={"claimId": str(ctx.claim_approved_id)},
            headers=_idem_header(ctx, "trp-match"),
        )
    tid = _mint_trip(session, ctx, employee_id=ctx.current_user_id, status="approved").id
    cid = _mint_claim(session, ctx, employee_id=ctx.current_user_id, status="approved").id
    return PreparedRequest(
        f"/api/v1/expense/trips/{tid}/match",
        json={"claimId": str(cid), "expectedVersion": 1},
        headers=_idem_header(ctx, "trp-match"),
    )


def _prep_clearing_submit(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            "/api/v1/finance/clearing/submit",
            json={"settlementId": str(ctx.settlement_id), "cashTxnIds": [str(ctx.cash_txn_id)]},
            headers=_idem_header(ctx, "clr-sub"),
        )
    settle = _mint_settlement(session, ctx, store_id=ctx.store_a_id)
    cash = _mint_cash_txn(session, ctx, store_id=ctx.store_a_id, reference_no=settle.external_id)
    return PreparedRequest(
        "/api/v1/finance/clearing/submit",
        json={"settlementId": str(settle.id), "cashTxnIds": [str(cash.id)]},
        headers=_idem_header(ctx, "clr-sub"),
    )


def _prep_issue_tag(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    iid = _mint_issue(session, ctx, store_id=ctx.store_a_id).id if fresh else ctx.issue_id
    return PreparedRequest(
        f"/api/v1/finance/issues/{iid}/tag",
        json={"tags": ["fee_spike"], "expectedVersion": 0},
        headers=_idem_header(ctx, "iss-tag"),
    )


def _prep_settle_split(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/finance/settlements/{ctx.settlement_id}/split")


def _prep_settle_draft_vch(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    sid = _mint_settlement(session, ctx, store_id=ctx.store_a_id).id if fresh else ctx.settlement_id
    return PreparedRequest(
        f"/api/v1/finance/settlements/{sid}/split/draft-voucher",
        json={"expectedVersion": 0},
        headers=_idem_header(ctx, "set-vch"),
    )


def _prep_voucher_from_order(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    oid = (
        _mint_sales_order(session, ctx, store_id=ctx.store_a_id).id if fresh else ctx.sales_order_id
    )
    return PreparedRequest(
        "/api/v1/finance/vouchers/from-order",
        json={"ruleCode": "per_order", "orderId": str(oid)},
        headers=_idem_header(ctx, "v-ord"),
    )


def _prep_voucher_from_profit(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            "/api/v1/finance/vouchers/from-profit",
            json={"storeId": str(ctx.store_a_id), "period": "2026-10"},
            headers=_idem_header(ctx, "v-prof"),
        )
    seq = ctx.next_seq()
    period = f"{2015 + (seq // 12):04d}-{(seq % 12) + 1:02d}"
    session.add(
        ProfitSnapshot(
            id=uuid4(),
            period=period,
            internal_sku=ctx.sku_a_code,
            store_id=ctx.store_a_id,
            revenue=Decimal("500.0000"),
            fees=Decimal("50.0000"),
            refunds=Decimal("0"),
            cogs=Decimal("100.0000"),
            freight=Decimal("20.0000"),
            ads=Decimal("10.0000"),
            profit=Decimal("320.0000"),
            currency="CNY",
            calc_version="v1",
            inputs_hash=hashlib.sha256(f"prof-{seq}-{uuid4()}".encode()).hexdigest(),
            qty_sold=5,
            qty_refunded=0,
            qty_net=5,
            status="ok",
        )
    )
    session.flush()
    return PreparedRequest(
        "/api/v1/finance/vouchers/from-profit",
        json={"storeId": str(ctx.store_a_id), "period": period},
        headers=_idem_header(ctx, "v-prof"),
    )


def _prep_voucher_get(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/finance/vouchers/{ctx.voucher_draft_id}")


def _prep_voucher_patch(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    vid = (
        _mint_draft_voucher(session, ctx, store_id=ctx.store_a_id).id
        if fresh
        else ctx.voucher_draft_id
    )
    return PreparedRequest(
        f"/api/v1/finance/vouchers/{vid}",
        json={"period": "2026-11", "expectedVersion": 1},
        headers=_idem_header(ctx, "v-patch"),
    )


def _prep_voucher_submit(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    vid = (
        _mint_draft_voucher(session, ctx, store_id=ctx.store_a_id).id
        if fresh
        else ctx.voucher_draft_id
    )
    return PreparedRequest(
        f"/api/v1/finance/vouchers/{vid}/submit",
        json={"expectedVersion": 1, "comment": "矩阵凭证提交"},
        headers=_idem_header(ctx, "v-sub"),
    )


def _prep_voucher_exports(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            f"/api/v1/finance/vouchers/{ctx.voucher_posted_id}/exports",
            json={"targetId": "kingdee_xlsx"},
            headers=_idem_header(ctx, "v-exp"),
        )
    v_obj = session.get(Voucher, ctx.voucher_posted_id)
    assert v_obj is not None
    p_hash = voucher_payload(v_obj, session)
    exp_app = create_approval_record(
        session,
        target_type="voucher",
        target_id=str(v_obj.id),
        requested_by=f"exp-req-{ctx.next_seq()}",
        payload_hash=p_hash,
    )
    submit_approval_record(session, exp_app)
    approver_uid = (
        ctx.other_user_id if ctx.current_user_id != ctx.other_user_id else ctx.admin_user_id
    )
    raw_token = issue_approval_token(
        session,
        exp_app,
        approver=f"exp-app-{ctx.next_seq()}",
        approver_user_id=approver_uid,
        solo_mode=False,
    )
    return PreparedRequest(
        f"/api/v1/finance/vouchers/{ctx.voucher_posted_id}/exports",
        json={"targetId": "kingdee_xlsx", "approvalToken": raw_token},
        headers=_idem_header(ctx, "v-exp"),
    )


def _prep_voucher_reverse(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    if not fresh:
        return PreparedRequest(
            f"/api/v1/finance/vouchers/{ctx.voucher_posted_id}/reverse",
            json={"targetPeriod": "2026-10", "reason": "矩阵冲销"},
            headers=_idem_header(ctx, "v-rev"),
        )
    accounts = resolve_posting_accounts(allow_placeholder=False)
    pv = _mint_posted_voucher(
        session,
        store_id=ctx.store_a_id,
        period="2026-10",
        lines=(
            VoucherLineDraft(
                1,
                "bank_deposit",
                accounts["bank_deposit"].code,
                accounts["bank_deposit"].name,
                Decimal("30"),
                Decimal("0"),
                "借",
                "r",
            ),
            VoucherLineDraft(
                2,
                "sales_revenue",
                accounts["sales_revenue"].code,
                accounts["sales_revenue"].name,
                Decimal("0"),
                Decimal("30"),
                "贷",
                "r",
            ),
        ),
        actor_id=str(ctx.current_user_id),
    )
    return PreparedRequest(
        f"/api/v1/finance/vouchers/{pv.id}/reverse",
        json={"targetPeriod": "2026-10", "reason": "矩阵冲销"},
        headers=_idem_header(ctx, "v-rev"),
    )


def _prep_rebate_file(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    cid = (
        _mint_rebate_case(session, ctx, store_id=ctx.store_a_id).id if fresh else ctx.rebate_case_id
    )
    return PreparedRequest(
        f"/api/v1/tax/export-rebates/{cid}/file",
        json={"filingRef": f"FIL-{ctx.next_seq()}"},
        headers=_idem_header(ctx, "reb-file"),
    )


def _prep_rebate_validate(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    cid = (
        _mint_rebate_case(session, ctx, store_id=ctx.store_a_id).id if fresh else ctx.rebate_case_id
    )
    return PreparedRequest(
        f"/api/v1/tax/export-rebates/{cid}/validate",
        json={"note": "矩阵校验"},
        headers=_idem_header(ctx, "reb-val"),
    )


def _prep_vat_submit(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    vid = _mint_vat_return(session, ctx, store_id=ctx.store_a_id).id if fresh else ctx.vat_return_id
    return PreparedRequest(
        f"/api/v1/tax/vat-returns/{vid}/submit",
        json={"comment": "矩阵VAT提交"},
        headers=_idem_header(ctx, "vat-sub"),
    )


def _prep_drift_accept(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    did = (
        _mint_twin_drift(
            session, ctx, store_id=ctx.store_a_id, warehouse_id=ctx.wh_1_id, money_impact=False
        ).id
        if fresh
        else ctx.twin_drift_id
    )
    return PreparedRequest(
        f"/api/v1/twin/drifts/{did}/accept",
        json={"reason": "矩阵接受非钱账偏差"},
        headers=_idem_header(ctx, "dr-acc"),
    )


def _prep_drift_escalate(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    did = (
        _mint_twin_drift(
            session, ctx, store_id=ctx.store_a_id, warehouse_id=ctx.wh_1_id, money_impact=False
        ).id
        if fresh
        else ctx.twin_drift_id
    )
    return PreparedRequest(
        f"/api/v1/twin/drifts/{did}/escalate",
        json={"reason": "矩阵升级偏差", "assigneeUserId": str(ctx.admin_user_id)},
        headers=_idem_header(ctx, "dr-esc"),
    )


def _prep_drift_resolve(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    did = (
        _mint_twin_drift(
            session, ctx, store_id=ctx.store_a_id, warehouse_id=ctx.wh_1_id, money_impact=False
        ).id
        if fresh
        else ctx.twin_drift_id
    )
    return PreparedRequest(
        f"/api/v1/twin/drifts/{did}/resolve",
        json={"note": "矩阵纠偏"},
        headers=_idem_header(ctx, "dr-res"),
    )


def _prep_snapshot_create(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/twin/snapshots",
        json={"kind": "manual"},
        headers=_idem_header(ctx, "snap-create"),
    )


def _prep_scenario_create(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(
        "/api/v1/twin/scenarios",
        json={
            "name": f"矩阵推演-{ctx.next_seq()}",
            "assumptions": {"storeId": str(ctx.store_a_id), "warehouseId": str(ctx.wh_1_id)},
        },
        headers=_idem_header(ctx, "scen-create"),
    )


def _prep_scenario_get(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/twin/scenarios/{ctx.twin_scenario_id}")


def _prep_scenario_diff(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/twin/scenarios/{ctx.twin_scenario_id}/diff")


def _prep_scenario_simulate(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    sid = (
        _mint_twin_scenario(session, ctx, store_id=ctx.store_a_id, warehouse_id=ctx.wh_1_id).id
        if fresh
        else ctx.twin_scenario_id
    )
    return PreparedRequest(
        f"/api/v1/twin/scenarios/{sid}/simulate",
        json={
            "actions": [
                {
                    "actionId": "StockCount.create",
                    "params": {"warehouseId": str(ctx.wh_1_id), "deltaQty": 1},
                }
            ]
        },
        headers=_idem_header(ctx, "scen-sim"),
    )


def _prep_scenario_promote(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    sid = (
        _mint_twin_scenario(
            session, ctx, store_id=ctx.store_a_id, warehouse_id=ctx.wh_1_id, status="simulated"
        ).id
        if fresh
        else ctx.twin_scenario_id
    )
    return PreparedRequest(
        f"/api/v1/twin/scenarios/{sid}/promote",
        json={"actionIndexes": [0]},
        headers=_idem_header(ctx, "scen-prom"),
    )


def _prep_scenario_archive(session: Session, ctx: SeedContext, fresh: bool) -> PreparedRequest:
    sid = (
        _mint_twin_scenario(session, ctx, store_id=ctx.store_a_id, warehouse_id=ctx.wh_1_id).id
        if fresh
        else ctx.twin_scenario_id
    )
    return PreparedRequest(
        f"/api/v1/twin/scenarios/{sid}/archive",
        json={"reason": "矩阵归档"},
        headers=_idem_header(ctx, "scen-arch"),
    )


def _prep_twin_state_store(_session: Session, ctx: SeedContext, _fresh: bool) -> PreparedRequest:
    return PreparedRequest(f"/api/v1/twin/state/Store/{ctx.store_a_id}")


_DRIVER_DEFS: tuple[OperationDriver, ...] = (
    # accounting (19 JSON + 1 multipart in NON_APPLICABLE_OPERATIONS = 20)
    OperationDriver(
        "GET",
        "/api/v1/accounting/cogs-runs",
        "stock_ledger:read",
        "none",
        200,
        _static_get("/api/v1/accounting/cogs-runs"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/accounting/cogs-runs",
        "journal_entry:create",
        "high",
        200,
        _prep_cogs_create,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/fx-revaluations",
        "exchange_rate_revaluation:read",
        "none",
        200,
        _static_get("/api/v1/accounting/fx-revaluations"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/accounting/fx-revaluations/{id}/draft",
        "exchange_rate_revaluation:create",
        "high",
        200,
        _prep_fx_reval_draft,
        scope_mode="store_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/gl",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/accounting/gl"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/grni",
        "purchase_receipt:read",
        "none",
        200,
        _static_get("/api/v1/accounting/grni"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/inventory-reconciliation",
        "stock_ledger:report",
        "none",
        200,
        _static_get("/api/v1/accounting/inventory-reconciliation"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/landed-cost-vouchers",
        "landed_cost_voucher:read",
        "none",
        200,
        _static_get("/api/v1/accounting/landed-cost-vouchers"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/accounting/landed-cost-vouchers",
        "landed_cost_voucher:create",
        "high",
        201,
        _prep_lcv_create,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/landed-cost-vouchers/{id}",
        "landed_cost_voucher:read",
        "none",
        200,
        _prep_lcv_get,
        scope_mode="lcv_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/accounting/landed-cost-vouchers/{id}/submit",
        "landed_cost_voucher:submit",
        "high",
        200,
        _prep_lcv_submit,
        scope_mode="lcv_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/opening",
        "journal_entry:create",
        "none",
        200,
        _static_get("/api/v1/accounting/opening"),
        scope_mode="period_dual",
    ),
    OperationDriver(
        "POST",
        "/api/v1/accounting/opening/activate",
        "journal_entry:submit",
        "critical",
        200,
        _prep_opening_activate,
        scope_mode="period_dual",
    ),
    OperationDriver(
        "POST",
        "/api/v1/accounting/opening/trial",
        "journal_entry:create",
        "low",
        200,
        _prep_opening_trial,
        scope_mode="period_dual",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/period-reopen-requests",
        "period_closing_voucher:cancel",
        "none",
        200,
        _static_get("/api/v1/accounting/period-reopen-requests"),
        scope_mode="period_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/periods",
        "period_closing_voucher:read",
        "none",
        200,
        _static_get("/api/v1/accounting/periods"),
        scope_mode="period_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/accounting/periods/{period}/close",
        "period_closing_voucher:approve",
        "critical",
        200,
        _prep_period_close,
        scope_mode="period_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/accounting/periods/{period}/reopen-requests",
        "period_closing_voucher:cancel",
        "critical",
        200,
        _prep_period_reopen,
        scope_mode="period_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/reversals/candidates",
        "journal_entry:write",
        "none",
        200,
        _static_get("/api/v1/accounting/reversals/candidates"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/statements/{kind}",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/accounting/statements/income"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/accounting/trial-balance",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/accounting/trial-balance"),
        scope_mode="store_list",
    ),
    # budget (4)
    OperationDriver(
        "GET",
        "/api/v1/budget/budgets",
        "budget:read",
        "none",
        200,
        _static_get("/api/v1/budget/budgets"),
        scope_mode="exp_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/budget/budgets/{id}",
        "budget:read",
        "none",
        200,
        _prep_budget_get,
        scope_mode="exp_detail",
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/budget/budgets/{id}",
        "budget:write",
        "critical",
        200,
        _prep_budget_patch,
        scope_mode="exp_write",
        early_critical_agent_guard=True,
    ),
    OperationDriver(
        "POST",
        "/api/v1/budget/budgets/{id}/adjustments",
        "budget:submit",
        "high",
        200,
        _prep_budget_adjust,
        scope_mode="exp_write",
    ),
    # expense (20)
    OperationDriver(
        "GET",
        "/api/v1/expense/claims",
        "expense_claim:read",
        "none",
        200,
        _static_get("/api/v1/expense/claims"),
        scope_mode="exp_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/claims",
        "expense_claim:create",
        "high",
        201,
        _prep_claim_create,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/expense/claims/{id}",
        "expense_claim:read",
        "none",
        200,
        _prep_claim_get,
        scope_mode="exp_detail",
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/expense/claims/{id}",
        "expense_claim:write",
        "high",
        200,
        _prep_claim_patch,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/claims/{id}/pay",
        "payment_entry:submit",
        "critical",
        200,
        _prep_claim_pay,
        scope_mode="exp_pay",
        early_critical_agent_guard=True,
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/claims/{id}/submit",
        "expense_claim:submit",
        "high",
        200,
        _prep_claim_submit,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/expense/loans",
        "employee_advance:read",
        "none",
        200,
        _static_get("/api/v1/expense/loans"),
        scope_mode="exp_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/loans",
        "employee_advance:create",
        "high",
        201,
        _prep_loan_create,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/expense/loans/{id}",
        "employee_advance:read",
        "none",
        200,
        _prep_loan_get,
        scope_mode="exp_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/loans/{id}/offset",
        "employee_advance:write",
        "high",
        200,
        _prep_loan_offset,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/loans/{id}/pay",
        "employee_advance:submit",
        "high",
        200,
        _prep_loan_pay,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/loans/{id}/repay",
        "employee_advance:write",
        "critical",
        200,
        _prep_loan_repay,
        scope_mode="exp_write",
        early_critical_agent_guard=True,
    ),
    OperationDriver(
        "GET",
        "/api/v1/expense/policies",
        "expense_claim_type:read",
        "none",
        200,
        _static_get("/api/v1/expense/policies"),
        scope_mode="none",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/policies",
        "expense_claim_type:write",
        "critical",
        201,
        _prep_policy_create,
        scope_mode="none",
        early_critical_agent_guard=True,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/expense/policies/{id}",
        "expense_claim_type:write",
        "critical",
        200,
        _prep_policy_patch,
        scope_mode="none",
        early_critical_agent_guard=True,
    ),
    OperationDriver(
        "GET",
        "/api/v1/expense/trips",
        "travel_request:read",
        "none",
        200,
        _static_get("/api/v1/expense/trips"),
        scope_mode="exp_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/trips",
        "travel_request:create",
        "medium",
        201,
        _prep_trip_create,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/trips/{id}/match",
        "travel_request:write",
        "high",
        200,
        _prep_trip_match,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/trips/{id}/match-suggestion",
        "travel_request:read",
        "low",
        200,
        _prep_trip_match_sugg,
        scope_mode="exp_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/expense/trips/{id}/submit",
        "travel_request:submit",
        "high",
        200,
        _prep_trip_submit,
        scope_mode="exp_write",
    ),
    # finance P3 (19)
    OperationDriver(
        "GET",
        "/api/v1/finance/ap",
        "accounts_payable:read",
        "none",
        200,
        _static_get("/api/v1/finance/ap"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/ap/aging",
        "accounts_payable:read",
        "none",
        200,
        _static_get("/api/v1/finance/ap/aging"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/ar",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/finance/ar"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/ar/aging",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/finance/ar/aging"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/cash",
        "payment_entry:read",
        "none",
        200,
        _static_get("/api/v1/finance/cash"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/clearing",
        "payment_entry:read",
        "none",
        200,
        _static_get("/api/v1/finance/clearing"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/finance/clearing/submit",
        "approval:create",
        "high",
        200,
        _prep_clearing_submit,
        scope_mode="store_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/finance/issues/{id}/tag",
        "integration:write",
        "low",
        200,
        _prep_issue_tag,
        scope_mode="store_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/settlements/{id}/split",
        "payment_reconciliation:read",
        "none",
        200,
        _prep_settle_split,
        scope_mode="store_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/finance/settlements/{id}/split/draft-voucher",
        "journal_entry:create",
        "high",
        200,
        _prep_settle_draft_vch,
        scope_mode="store_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/voucher-rules",
        "journal_entry:read",
        "none",
        200,
        _static_get("/api/v1/finance/voucher-rules"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/vouchers",
        "journal_entry:read",
        "none",
        200,
        _static_get("/api/v1/finance/vouchers"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/finance/vouchers/from-order",
        "journal_entry:create",
        "high",
        200,
        _prep_voucher_from_order,
        scope_mode="store_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/finance/vouchers/from-profit",
        "journal_entry:create",
        "high",
        200,
        _prep_voucher_from_profit,
        scope_mode="store_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/finance/vouchers/{id}",
        "journal_entry:read",
        "none",
        200,
        _prep_voucher_get,
        scope_mode="store_detail",
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/finance/vouchers/{id}",
        "journal_entry:write",
        "high",
        200,
        _prep_voucher_patch,
        scope_mode="store_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/finance/vouchers/{id}/exports",
        "journal_entry:export",
        "critical",
        200,
        _prep_voucher_exports,
        scope_mode="store_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/finance/vouchers/{id}/reverse",
        "journal_entry:write",
        "high",
        200,
        _prep_voucher_reverse,
        scope_mode="store_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/finance/vouchers/{id}/submit",
        "journal_entry:submit",
        "high",
        200,
        _prep_voucher_submit,
        scope_mode="store_write",
    ),
    # tax (5 JSON + 1 multipart in NON_APPLICABLE_OPERATIONS = 6)
    OperationDriver(
        "GET",
        "/api/v1/tax/export-rebates",
        "export_tax_rebate:read",
        "none",
        200,
        _static_get("/api/v1/tax/export-rebates"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/tax/export-rebates/{id}/file",
        "export_tax_rebate:submit",
        "critical",
        200,
        _prep_rebate_file,
        scope_mode="store_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/tax/export-rebates/{id}/validate",
        "export_tax_rebate:write",
        "low",
        200,
        _prep_rebate_validate,
        scope_mode="store_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/tax/vat-returns",
        "vat_return:read",
        "none",
        200,
        _static_get("/api/v1/tax/vat-returns"),
        scope_mode="store_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/tax/vat-returns/{id}/submit",
        "vat_return:write",
        "high",
        200,
        _prep_vat_submit,
        scope_mode="store_write",
    ),
    # twin (15)
    OperationDriver(
        "GET",
        "/api/v1/twin/drifts",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/twin/drifts"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/twin/drifts/{id}/accept",
        "stock_reconciliation:approve",
        "medium",
        200,
        _prep_drift_accept,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/twin/drifts/{id}/escalate",
        "stock_reconciliation:create",
        "medium",
        200,
        _prep_drift_escalate,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/twin/drifts/{id}/resolve",
        "stock_reconciliation:create",
        "medium",
        200,
        _prep_drift_resolve,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/twin/overview",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/twin/overview"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/twin/scenarios",
        "report:create",
        "low",
        200,
        _prep_scenario_create,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/twin/scenarios/{id}",
        "report:read",
        "none",
        200,
        _prep_scenario_get,
        scope_mode="dual_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/twin/scenarios/{id}/archive",
        "report:write",
        "low",
        200,
        _prep_scenario_archive,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/twin/scenarios/{id}/diff",
        "report:read",
        "none",
        200,
        _prep_scenario_diff,
        scope_mode="dual_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/twin/scenarios/{id}/promote",
        "report:submit",
        "high",
        200,
        _prep_scenario_promote,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/twin/scenarios/{id}/simulate",
        "report:create",
        "low",
        200,
        _prep_scenario_simulate,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/twin/snapshots",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/twin/snapshots"),
        scope_mode="dual_list",
    ),
    OperationDriver(
        "POST",
        "/api/v1/twin/snapshots",
        "report:create",
        "low",
        200,
        _prep_snapshot_create,
        scope_mode="dual_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/twin/state/{type}/{id}",
        "authenticated",
        "none",
        200,
        _prep_twin_state_store,
        scope_mode="twin_state_store",
    ),
    OperationDriver(
        "GET",
        "/api/v1/twin/sync-status",
        "report:read",
        "none",
        200,
        _static_get("/api/v1/twin/sync-status"),
        scope_mode="dual_list",
    ),
)

OPERATION_DRIVERS: dict[tuple[str, str], OperationDriver] = {
    (drv.method, drv.path): drv for drv in _DRIVER_DEFS
}


def _discover_openapi_v1_and_p3(
    api_database: str,
) -> tuple[int, dict[tuple[str, str], dict[str, Any]]]:
    app = create_app(api_database)
    spec = app.openapi()
    total_v1 = 0
    p3_routes: dict[tuple[str, str], dict[str, Any]] = {}
    for path, path_item in spec["paths"].items():
        if not path.startswith("/api/v1/"):
            continue
        for method in ("get", "post", "put", "patch", "delete"):
            if method not in path_item:
                continue
            total_v1 += 1
            if path.startswith(P3_PREFIXES) or path in P3_FINANCE_PATHS:
                p3_routes[(method.upper(), path)] = path_item[method]["x-crosserp"]
    return total_v1, p3_routes


def _expected_outcome(
    driver: OperationDriver,
    role_slug: str,
    role_permissions: frozenset[str],
    *,
    is_agent: bool,
    ai_enabled: bool,
) -> tuple[int, str | None]:
    if driver.permission != "authenticated" and driver.permission not in role_permissions:
        return 404, None

    mode = driver.scope_mode
    if mode == "twin_state_store":
        if "report:read" not in role_permissions:
            return 404, None
        if role_slug not in (_ALL_SCOPE_ROLES | _OWNED_STORE_ROLES):
            return 404, None
        return driver.success_status, None

    if mode in {"dual_list", "dual_detail", "dual_write", "lcv_detail", "lcv_write", "period_dual"}:
        if role_slug in _UNIMPLEMENTED_WH_ROLES:
            return 403, "SCOPE_DIMENSION_UNIMPLEMENTED"
        if mode == "dual_detail" and role_slug not in _ALL_SCOPE_ROLES:
            return 404, None
        if mode == "dual_write" and role_slug not in _ALL_SCOPE_ROLES:
            return 403, "DATA_SCOPE_DENIED"
        if mode == "lcv_detail" and role_slug not in (_ALL_SCOPE_ROLES | _WAREHOUSE_ONLY_ROLES):
            return 404, None
        if mode == "lcv_write" and role_slug not in (_ALL_SCOPE_ROLES | _WAREHOUSE_ONLY_ROLES):
            return 403, "DATA_SCOPE_DENIED"
        if mode == "period_dual" and role_slug not in _ALL_SCOPE_ROLES and driver.method == "POST":
            return 403, "DATA_SCOPE_DENIED"

    elif mode == "store_detail":
        if role_slug not in (_ALL_SCOPE_ROLES | _OWNED_STORE_ROLES):
            return 404, None
    elif mode == "store_write":
        if role_slug not in (_ALL_SCOPE_ROLES | _OWNED_STORE_ROLES):
            return 403, "DATA_SCOPE_DENIED"

    elif mode == "period_write":
        if role_slug not in _ALL_SCOPE_ROLES:
            return 403, "DATA_SCOPE_DENIED"

    elif mode == "exp_detail":
        if role_slug not in (_ALL_SCOPE_ROLES | _EXP_DEPT_ROLES | _EXP_SELF_ROLES):
            return 404, None
    elif mode == "exp_write":
        if role_slug not in (_ALL_SCOPE_ROLES | _EXP_DEPT_ROLES | _EXP_SELF_ROLES):
            return 403, "DATA_SCOPE_DENIED"
    elif mode == "exp_pay":
        if role_slug not in (_ALL_SCOPE_ROLES | _EXP_PAY_ROLES):
            return 403, "DATA_SCOPE_DENIED"

    if is_agent and not ai_enabled and driver.risk_tier != "none":
        if driver.early_critical_agent_guard:
            return 403, "AI_AUTONOMY_CAPPED"
        return 409, "AI_MODE_OFF"
    if is_agent and ai_enabled and driver.risk_tier == "critical":
        return 403, "AI_AUTONOMY_CAPPED"
    return driver.success_status, None


def _send(client: TestClient, method: str, req: PreparedRequest):
    kwargs: dict[str, Any] = {}
    if req.json is not None:
        kwargs["json"] = req.json
    if req.headers is not None:
        kwargs["headers"] = req.headers
    return client.request(method, req.path, **kwargs)


def test_p3_operations_inventory_complete(api_database: str) -> None:
    """精确断言 /api/v1/ 共 410 个接口且 P3 全 86 个接口被互斥覆盖且元数据完整。"""
    total_v1, p3_routes = _discover_openapi_v1_and_p3(api_database)
    assert total_v1 == 410
    assert len(p3_routes) == 86
    assert len(_DRIVER_DEFS) == 84
    assert len(NON_APPLICABLE_OPERATIONS) == 2
    assert set(OPERATION_DRIVERS).isdisjoint(NON_APPLICABLE_OPERATIONS)
    assert set(OPERATION_DRIVERS) | set(NON_APPLICABLE_OPERATIONS) == set(p3_routes)
    for key, meta in p3_routes.items():
        assert meta["entity"], key
        assert meta["action"], key
        assert meta["permission"], key
        assert meta["riskTier"], key
        if key in OPERATION_DRIVERS:
            driver = OPERATION_DRIVERS[key]
            assert meta["permission"] == driver.permission, key
            assert meta["riskTier"] == driver.risk_tier, key


@pytest.fixture
def _p3_voucher_teardown(api_engine: Any) -> Any:
    """配合 api_engine teardown downgrade_base，在降级前为 store_id=None 凭证补齐店铺外键。"""
    yield
    with Session(api_engine) as session, session.begin():
        first_store_id = session.scalar(select(Store.id).limit(1))
        if first_store_id is not None:
            session.execute(
                update(Voucher).where(Voucher.store_id.is_(None)).values(store_id=first_store_id)
            )


@pytest.fixture(autouse=True)
def _isolate_ledger_export_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离凭证导出目录，避免向仓库工作树写出未跟踪文件。"""
    export_dir = tmp_path / "exports"
    monkeypatch.setattr("crosserp.ledger.write_service.ledger_export_dir", lambda: export_dir)


def test_p3_21_roles_and_ai_http_matrix(
    json_client: TestClient,
    api_engine,
    monkeypatch: pytest.MonkeyPatch,
    _p3_voucher_teardown: None,
) -> None:
    """P3 84 JSON 接口 × 21 角色 × Human / Agent(on) / Agent(off) 与委托权限收窄回归矩阵。"""
    app = json_client.app
    iam = IAMService(api_engine)
    expected_roles = {role.value for role in Role} | set(load_role_templates())
    assert len(expected_roles) == 21
    assert set(iam.roles) == expected_roles

    ai_state = {"enabled": True}

    def _patched_dispatcher_init(self: ActionDispatcher, *args: Any, **kwargs: Any) -> None:
        if not ai_state["enabled"]:
            kwargs["ai_enabled"] = False
            kwargs["ai_mode"] = "off"
        _ORIGINAL_DISPATCHER_INIT(self, *args, **kwargs)

    monkeypatch.setattr(ActionDispatcher, "__init__", _patched_dispatcher_init)

    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        ctx = _seed_context(session)
        seeded_users: dict[str, AppUser] = {}
        for slug in sorted(expected_roles):
            granted_stores = (ctx.store_a_id,) if slug in _OWNED_STORE_ROLES else ()
            granted_warehouses = (
                (ctx.wh_1_id, ctx.wh_1b_id) if slug in _WAREHOUSE_ONLY_ROLES else ()
            )
            user = _create_role_user(
                session,
                username=f"p3m-{slug}",
                role_slugs=(slug,),
                granted_stores=granted_stores,
                granted_warehouses=granted_warehouses,
            )
            seeded_users[slug] = user
            session.expunge(user)

    role_users: dict[str, tuple[AppUser, frozenset[str]]] = {
        slug: (user, iam.current_permissions(_make_principal(user, slug)))
        for slug, user in seeded_users.items()
    }

    # 1) 未登录全部 84 接口返回 401 AUTH_REQUIRED
    _set_principal(app, monkeypatch, None)
    fallback_reqs: dict[tuple[str, str], PreparedRequest] = {}
    with Session(api_engine) as session:
        for key, driver in OPERATION_DRIVERS.items():
            req = driver.prepare(session, ctx, False)
            fallback_reqs[key] = req
            resp = _send(json_client, driver.method, req)
            assert resp.status_code == 401, (driver.method, driver.path, resp.text)
            assert resp.json()["code"] == "AUTH_REQUIRED"

    # 2) 21 角色 × Human 与 Agent(ai_enabled=True) 遍历全 84 接口
    for slug in sorted(expected_roles):
        user, perms = role_users[slug]
        ctx.current_user_id = user.id
        for is_agent in (False, True):
            principal = _make_principal(user, slug, agent=is_agent)
            _set_principal(app, monkeypatch, principal)
            for key, driver in OPERATION_DRIVERS.items():
                expected_status, expected_rule = _expected_outcome(
                    driver, slug, perms, is_agent=is_agent, ai_enabled=True
                )
                needs_fresh = expected_status in {200, 201, 202}
                undo_before = 0
                if needs_fresh:
                    with Session(api_engine) as session, session.begin():
                        req = driver.prepare(session, ctx, True)
                        if is_agent and driver.risk_tier == "medium":
                            undo_before = int(
                                session.scalar(select(func.count()).select_from(AgentUndo)) or 0
                            )
                else:
                    req = fallback_reqs[key]

                resp = _send(json_client, driver.method, req)
                assert resp.status_code == expected_status, (
                    slug,
                    is_agent,
                    driver.method,
                    driver.path,
                    resp.status_code,
                    resp.text,
                )
                if expected_status == 403:
                    body = resp.json()
                    if expected_rule == "SCOPE_DIMENSION_UNIMPLEMENTED":
                        assert body["code"] == "DATA_SCOPE_DENIED", body
                        assert body["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED", body
                    elif expected_rule == "AI_AUTONOMY_CAPPED":
                        assert body["code"] == "AI_AUTONOMY_CAPPED", body
                    else:
                        assert body["code"] == "DATA_SCOPE_DENIED", body
                elif expected_status in {200, 201, 202}:
                    if is_agent and driver.risk_tier == "medium":
                        with Session(api_engine) as check:
                            undo_after = int(
                                check.scalar(select(func.count()).select_from(AgentUndo)) or 0
                            )
                        assert undo_after >= undo_before + 1, (slug, driver.method, driver.path)
                    elif is_agent and driver.risk_tier == "high":
                        payload = resp.json()
                        assert payload["applied"] is False, (driver.path, payload)
                        assert payload.get("approvalId"), (driver.path, payload)
                        assert (payload.get("state") or payload.get("status")) in {
                            "awaiting_initiator",
                            "pending",
                        }, (driver.path, payload)

    # 3) AI 关闭态（ai_enabled=False）：非只读动作返回 409 AI_MODE_OFF
    #    （5 个服务层前置 critical 拦截除外），只读不被阻断，真人可写
    #    注：部分 P3 写权限（如 landed_cost_voucher:create）不在内置 Role.ADMIN 默认模板内，
    #    故为 AI 关闭态专项构造补齐全部 P3 权限的 super_admin，以保证全 84 接口均实测到开关拦截。
    admin_user, admin_perms = role_users[Role.ADMIN.value]
    missing_for_admin = sorted(
        {
            d.permission
            for d in _DRIVER_DEFS
            if d.permission != "authenticated" and d.permission not in admin_perms
        }
    )
    if missing_for_admin:
        with Session(api_engine, expire_on_commit=False) as session, session.begin():
            super_user = _create_role_user(
                session,
                username=f"p3m-super-{uuid4().hex[:6]}",
                role_slugs=(Role.ADMIN.value,),
            )
            _allow_permissions(session, super_user.id, *missing_for_admin)
            session.expunge(super_user)
    else:
        super_user = admin_user
    ctx.current_user_id = super_user.id
    super_agent = _make_principal(super_user, Role.ADMIN.value, agent=True)
    super_human = _make_principal(super_user, Role.ADMIN.value, agent=False)
    ai_state["enabled"] = False
    _set_principal(app, monkeypatch, super_agent)
    for key, driver in OPERATION_DRIVERS.items():
        with Session(api_engine) as session, session.begin():
            req = driver.prepare(session, ctx, True)
        resp = _send(json_client, driver.method, req)
        if driver.risk_tier == "none":
            assert resp.status_code == driver.success_status, (key, resp.text)
        elif driver.early_critical_agent_guard:
            assert resp.status_code == 403, (key, resp.status_code, resp.text)
            assert resp.json()["code"] == "AI_AUTONOMY_CAPPED", resp.json()
        else:
            assert resp.status_code == 409, (key, resp.status_code, resp.text)
            assert resp.json()["code"] == "AI_MODE_OFF", resp.json()

    _set_principal(app, monkeypatch, super_human)
    human_snap = json_client.post(
        "/api/v1/twin/snapshots",
        json={"kind": "manual"},
        headers=_idem_header(ctx, "human-snap-off"),
    )
    assert human_snap.status_code == 200, human_snap.text

    # 4) 委托权限收窄（represented_permissions）：仅放行显式委托集合
    ai_state["enabled"] = True
    narrowed_agent = _make_principal(
        admin_user,
        Role.ADMIN.value,
        agent=True,
        represented_permissions=frozenset({"journal_entry:read", "vat_return:read"}),
    )
    _set_principal(app, monkeypatch, narrowed_agent)
    assert json_client.get("/api/v1/finance/vouchers").status_code == 200
    assert json_client.get("/api/v1/tax/vat-returns").status_code == 200
    assert json_client.get("/api/v1/tax/export-rebates").status_code == 404
    assert json_client.get("/api/v1/expense/claims").status_code == 404
    assert (
        json_client.post(
            "/api/v1/twin/snapshots",
            json={"kind": "manual"},
            headers=_idem_header(ctx, "narrow-snap"),
        ).status_code
        == 404
    )


def test_p3_multipart_21_roles_and_ai_matrix(
    json_client: TestClient,
    api_engine,
    monkeypatch: pytest.MonkeyPatch,
    _p3_voucher_teardown: None,
) -> None:
    """专测 2 个 multipart/form-data 接口的 401/21 角色/AI 开关/委托收窄/范围隔离。"""
    app = json_client.app
    iam = IAMService(api_engine)
    expected_roles = sorted({role.value for role in Role} | set(load_role_templates()))
    assert len(expected_roles) == 21

    ai_state = {"enabled": True}

    def _patched_dispatcher_init(self: ActionDispatcher, *args: Any, **kwargs: Any) -> None:
        if not ai_state["enabled"]:
            kwargs["ai_enabled"] = False
            kwargs["ai_mode"] = "off"
        _ORIGINAL_DISPATCHER_INIT(self, *args, **kwargs)

    monkeypatch.setattr(ActionDispatcher, "__init__", _patched_dispatcher_init)

    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        ctx = _seed_context(session)
        rebate_b_id = _mint_rebate_case(session, ctx, store_id=ctx.store_b_id).id
        seeded_users: dict[str, AppUser] = {}
        for slug in expected_roles:
            granted_stores = (ctx.store_a_id,) if slug in _OWNED_STORE_ROLES else ()
            granted_warehouses = (
                (ctx.wh_1_id, ctx.wh_1b_id) if slug in _WAREHOUSE_ONLY_ROLES else ()
            )
            user = _create_role_user(
                session,
                username=f"p3mp-{slug}",
                role_slugs=(slug,),
                granted_stores=granted_stores,
                granted_warehouses=granted_warehouses,
            )
            seeded_users[slug] = user
            session.expunge(user)

    role_users = {
        slug: (user, iam.current_permissions(_make_principal(user, slug)))
        for slug, user in seeded_users.items()
    }

    opening_payload = json.dumps(
        {
            "asOf": "2026-06-30",
            "period": "2026-06",
            "balances": [
                {
                    "accountKey": "bank_deposit",
                    "side": "debit",
                    "amountMinor": 1_000_000,
                    "currency": "CNY",
                },
                {
                    "accountKey": "opening_equity",
                    "side": "credit",
                    "amountMinor": 1_000_000,
                    "currency": "CNY",
                },
            ],
        }
    ).encode("utf-8")

    # 1) 未登录 401
    _set_principal(app, monkeypatch, None)
    assert (
        json_client.post(
            f"/api/v1/tax/export-rebates/{ctx.rebate_case_id}/documents",
            files={"file": ("cd.pdf", b"%PDF-1.4", "application/pdf")},
        ).status_code
        == 401
    )
    assert (
        json_client.post(
            "/api/v1/accounting/opening/imports",
            files={"file": ("opening.json", opening_payload, "application/json")},
        ).status_code
        == 401
    )

    # 2) 21 角色 × Human / Agent(on)
    for slug in expected_roles:
        user, perms = role_users[slug]
        for is_agent in (False, True):
            _set_principal(app, monkeypatch, _make_principal(user, slug, agent=is_agent))

            # A. POST /api/v1/tax/export-rebates/{id}/documents (export_tax_rebate:write, medium)
            with Session(api_engine) as session, session.begin():
                case_id = _mint_rebate_case(session, ctx, store_id=ctx.store_a_id).id
            undo_before = 0
            if is_agent:
                with Session(api_engine) as s:
                    undo_before = int(s.scalar(select(func.count()).select_from(AgentUndo)) or 0)
            resp_doc = json_client.post(
                f"/api/v1/tax/export-rebates/{case_id}/documents",
                files={"file": (f"cd-{ctx.next_seq()}.pdf", b"%PDF-1.4", "application/pdf")},
                data={"meta": json.dumps({"docType": "customs_declaration"})},
                headers=_idem_header(ctx, "mp-doc"),
            )
            if "export_tax_rebate:write" not in perms:
                assert resp_doc.status_code == 404, (slug, is_agent, resp_doc.text)
            elif slug not in (_ALL_SCOPE_ROLES | _OWNED_STORE_ROLES):
                assert resp_doc.status_code == 403
                assert resp_doc.json()["code"] == "DATA_SCOPE_DENIED"
            else:
                assert resp_doc.status_code == 200, (slug, is_agent, resp_doc.text)
                if is_agent:
                    with Session(api_engine) as s:
                        undo_after = int(s.scalar(select(func.count()).select_from(AgentUndo)) or 0)
                    assert undo_after >= undo_before + 1

            # B. POST /api/v1/accounting/opening/imports (journal_entry:create, high)
            open_seq = ctx.next_seq()
            period_open = f"{2020 + (open_seq // 12):04d}-{(open_seq % 12) + 1:02d}"
            imp_bytes = json.dumps(
                {
                    "asOf": f"{period_open}-28",
                    "period": period_open,
                    "balances": [
                        {
                            "accountKey": "bank_deposit",
                            "side": "debit",
                            "amountMinor": 1_000_000,
                            "currency": "CNY",
                        },
                        {
                            "accountKey": "opening_equity",
                            "side": "credit",
                            "amountMinor": 1_000_000,
                            "currency": "CNY",
                        },
                    ],
                }
            ).encode("utf-8")
            resp_imp = json_client.post(
                "/api/v1/accounting/opening/imports",
                files={"file": (f"open-{ctx.next_seq()}.json", imp_bytes, "application/json")},
                headers=_idem_header(ctx, "mp-imp"),
            )
            if "journal_entry:create" not in perms:
                assert resp_imp.status_code == 404, (slug, is_agent, resp_imp.text)
            elif slug in _UNIMPLEMENTED_WH_ROLES:
                assert resp_imp.status_code == 403
                assert resp_imp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"
            elif slug not in _ALL_SCOPE_ROLES:
                assert resp_imp.status_code == 403
                assert resp_imp.json()["code"] == "DATA_SCOPE_DENIED"
            else:
                assert resp_imp.status_code == 201, (slug, is_agent, resp_imp.text)
                if is_agent:
                    assert resp_imp.json()["applied"] is False

    # 3) AI 关闭态 409 AI_MODE_OFF + 委托收窄 404 + 跨店越权 403
    admin_user, _ = role_users[Role.ADMIN.value]
    ai_state["enabled"] = False
    _set_principal(app, monkeypatch, _make_principal(admin_user, Role.ADMIN.value, agent=True))
    off_doc = json_client.post(
        f"/api/v1/tax/export-rebates/{ctx.rebate_case_id}/documents",
        files={"file": ("off.pdf", b"%PDF", "application/pdf")},
        headers=_idem_header(ctx, "mp-off-doc"),
    )
    assert off_doc.status_code == 409 and off_doc.json()["code"] == "AI_MODE_OFF"
    off_imp = json_client.post(
        "/api/v1/accounting/opening/imports",
        files={"file": ("off.json", opening_payload, "application/json")},
        headers=_idem_header(ctx, "mp-off-imp"),
    )
    assert off_imp.status_code == 409 and off_imp.json()["code"] == "AI_MODE_OFF"

    ai_state["enabled"] = True
    _set_principal(
        app,
        monkeypatch,
        _make_principal(
            admin_user,
            Role.ADMIN.value,
            agent=True,
            represented_permissions=frozenset({"vat_return:read"}),
        ),
    )
    assert (
        json_client.post(
            f"/api/v1/tax/export-rebates/{ctx.rebate_case_id}/documents",
            files={"file": ("narrow.pdf", b"%PDF", "application/pdf")},
            headers=_idem_header(ctx, "mp-narrow-doc"),
        ).status_code
        == 404
    )
    assert (
        json_client.post(
            "/api/v1/accounting/opening/imports",
            files={"file": ("narrow.json", opening_payload, "application/json")},
            headers=_idem_header(ctx, "mp-narrow-imp"),
        ).status_code
        == 404
    )

    # store_operator 拥有 store_a 写权限，对 store_b 退税单传证必须 403 DATA_SCOPE_DENIED
    with Session(api_engine) as session, session.begin():
        scoped_op = _create_role_user(
            session,
            username=f"p3mp-scoped-{uuid4().hex[:6]}",
            role_slugs=("store_operator",),
            granted_stores=(ctx.store_a_id,),
        )
        _allow_permissions(session, scoped_op.id, "export_tax_rebate:write")
        session.expunge(scoped_op)
    _set_principal(app, monkeypatch, _make_principal(scoped_op, "store_operator"))
    cross_doc = json_client.post(
        f"/api/v1/tax/export-rebates/{rebate_b_id}/documents",
        files={"file": ("cross.pdf", b"%PDF", "application/pdf")},
        headers=_idem_header(ctx, "mp-cross-doc"),
    )
    assert cross_doc.status_code == 403 and cross_doc.json()["code"] == "DATA_SCOPE_DENIED"


def test_p3_scope_isolation_and_sod_guards(
    json_client: TestClient,
    api_engine,
    monkeypatch: pytest.MonkeyPatch,
    _p3_voucher_teardown: None,
) -> None:
    """专项验证店铺/仓库/个人与部门费用/打款账户/孪生回查/钱账偏差与反结账双重职责分离。"""
    app = json_client.app
    now = datetime.now(UTC)
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        ctx = _seed_context(session)
        # 1) 店铺+仓库受限用户：仅 store_a 与 wh_1（无 store_b、无 wh_1b/wh_2）
        scoped_op = _create_role_user(
            session,
            username="p3-iso-dual",
            role_slugs=("store_operator", "warehouse_logistics"),
            granted_stores=(ctx.store_a_id,),
            granted_warehouses=(ctx.wh_1_id,),
        )
        _allow_permissions(
            session,
            scoped_op.id,
            "journal_entry:read",
            "journal_entry:write",
            "vat_return:read",
            "vat_return:write",
            "export_tax_rebate:read",
            "export_tax_rebate:write",
            "landed_cost_voucher:read",
            "landed_cost_voucher:submit",
            "report:read",
            "report:submit",
            "stock_reconciliation:approve",
        )
        vch_b = _mint_draft_voucher(session, ctx, store_id=ctx.store_b_id)
        vat_b = _mint_vat_return(session, ctx, store_id=ctx.store_b_id)
        reb_b = _mint_rebate_case(session, ctx, store_id=ctx.store_b_id)
        drift_money = _mint_twin_drift(
            session, ctx, store_id=ctx.store_a_id, warehouse_id=ctx.wh_1_id, money_impact=True
        )
        drift_b = _mint_twin_drift(
            session, ctx, store_id=ctx.store_b_id, warehouse_id=ctx.wh_2_id, money_impact=False
        )

        # 2) exp.scope: 员工 A (dept_alpha)、员工 B (dept_beta)、主管、出纳 (CMB-ALPHA)
        emp_a = _create_role_user(session, username="p3-emp-a", role_slugs=("employee",))
        emp_b = _create_role_user(session, username="p3-emp-b", role_slugs=("employee",))
        dept_mgr = _create_role_user(
            session, username="p3-dept-mgr", role_slugs=("department_manager",)
        )
        _allow_permissions(session, dept_mgr.id, "expense_claim:write")
        cashier = _create_role_user(session, username="p3-cashier", role_slugs=("cashier",))

        dept_role = session.scalar(select(IamRole).where(IamRole.slug == "department_manager"))
        cashier_role = session.scalar(select(IamRole).where(IamRole.slug == "cashier"))
        assert dept_role is not None and cashier_role is not None
        session.add_all(
            [
                IamDataScopeRule(
                    name="p3-iso-dept-alpha",
                    entity="ExpenseClaim",
                    role_id=dept_role.id,
                    scope_type="department",
                    values=["dept_alpha"],
                    updated_at=now,
                ),
                IamDataScopeRule(
                    name="p3-iso-cashier-cmb",
                    entity="ExpenseClaim",
                    role_id=cashier_role.id,
                    scope_type="paymentAccount",
                    values=["CMB-ALPHA"],
                    updated_at=now,
                ),
            ]
        )

        claim_a_alpha = _mint_claim(
            session, ctx, employee_id=emp_a.id, department="dept_alpha", status="approved"
        )
        claim_b_beta = _mint_claim(
            session, ctx, employee_id=emp_b.id, department="dept_beta", status="draft"
        )

        # 3) 期末结账与反结账双重职责分离：closer -> requester -> third_approver
        closer = _create_role_user(
            session, username="p3-closer", role_slugs=("finance", "finance_manager")
        )
        requester = _create_role_user(
            session, username="p3-requester", role_slugs=("finance", "finance_manager")
        )
        third_approver = _create_role_user(
            session, username="p3-third", role_slugs=("finance", "finance_manager")
        )
        _allow_permissions(
            session, closer.id, "period_closing_voucher:read", "period_closing_voucher:approve"
        )
        _allow_permissions(
            session, requester.id, "period_closing_voucher:read", "period_closing_voucher:cancel"
        )
        session.add(
            WorkflowRule(
                id=uuid4(),
                approval_type="accountingperiod",
                version=1,
                steps_json=[{"kind": "role", "role": "finance"}],
                enabled=True,
                updated_by=closer.id,
                updated_at=now,
            )
        )
        session.flush()
        for u in (scoped_op, emp_a, emp_b, dept_mgr, cashier, closer, requester, third_approver):
            session.expunge(u)
        vch_b_id, vat_b_id, reb_b_id = vch_b.id, vat_b.id, reb_b.id
        drift_money_id, drift_b_id = drift_money.id, drift_b.id
        claim_a_id, claim_b_id = claim_a_alpha.id, claim_b_beta.id

    # A. 店铺与双仓范围隔离
    _set_principal(
        app,
        monkeypatch,
        Principal(user_id=scoped_op.id, roles=frozenset({"store_operator", "warehouse_logistics"})),
    )
    assert json_client.get(f"/api/v1/finance/vouchers/{vch_b_id}").status_code == 404
    assert (
        json_client.patch(
            f"/api/v1/finance/vouchers/{vch_b_id}",
            json={"period": "2026-11", "expectedVersion": 1},
            headers=_idem_header(ctx, "iso-vch-b"),
        ).status_code
        == 403
    )
    assert (
        json_client.post(
            f"/api/v1/tax/vat-returns/{vat_b_id}/submit",
            json={},
            headers=_idem_header(ctx, "iso-vat-b"),
        ).status_code
        == 403
    )
    assert (
        json_client.post(
            f"/api/v1/tax/export-rebates/{reb_b_id}/validate",
            json={},
            headers=_idem_header(ctx, "iso-reb-b"),
        ).status_code
        == 403
    )
    # LCV 目的仓是 wh_1b，scoped_op 只有 wh_1 -> get 404, submit 403
    assert (
        json_client.get(f"/api/v1/accounting/landed-cost-vouchers/{ctx.lcv_id}").status_code == 404
    )
    assert (
        json_client.post(
            f"/api/v1/accounting/landed-cost-vouchers/{ctx.lcv_id}/submit",
            json={"expectedVersion": 1},
            headers=_idem_header(ctx, "iso-lcv"),
        ).status_code
        == 403
    )
    # Twin 状态回查跨店返回 404，列表不包含越界偏差
    assert json_client.get(f"/api/v1/twin/state/Store/{ctx.store_b_id}").status_code == 404
    assert json_client.get(f"/api/v1/twin/state/Warehouse/{ctx.wh_2_id}").status_code == 404
    drift_ids = {item["id"] for item in json_client.get("/api/v1/twin/drifts").json()["items"]}
    assert str(drift_b_id) not in drift_ids

    # Twin 钱账偏差拒绝 AI accept (403 RISK_BLOCKED)
    _set_principal(
        app,
        monkeypatch,
        Principal(
            user_id=scoped_op.id,
            roles=frozenset({"store_operator", "warehouse_logistics"}),
            actor_type=ActorType.AGENT,
            agent_id="p3-iso-agent",
            on_behalf_of=scoped_op.id,
            channel="mcp",
        ),
    )
    money_accept = json_client.post(
        f"/api/v1/twin/drifts/{drift_money_id}/accept",
        json={"reason": "AI尝试确认钱账偏差"},
        headers=_idem_header(ctx, "iso-money-acc"),
    )
    assert money_accept.status_code == 403 and money_accept.json()["code"] == "RISK_BLOCKED"

    # B. exp.scope 个人 / 部门 / 出纳打款白名单隔离
    _set_principal(app, monkeypatch, _make_principal(emp_a, "employee"))
    assert json_client.get(f"/api/v1/expense/claims/{claim_a_id}").status_code == 200
    assert json_client.get(f"/api/v1/expense/claims/{claim_b_id}").status_code == 404
    assert (
        json_client.patch(
            f"/api/v1/expense/claims/{claim_b_id}",
            json={"expectedVersion": 1, "overCapReason": "越权改他人"},
            headers=_idem_header(ctx, "iso-emp-patch"),
        ).status_code
        == 403
    )

    _set_principal(app, monkeypatch, _make_principal(dept_mgr, "department_manager"))
    assert json_client.get(f"/api/v1/expense/claims/{claim_a_id}").status_code == 200
    assert json_client.get(f"/api/v1/expense/claims/{claim_b_id}").status_code == 404
    assert (
        json_client.patch(
            f"/api/v1/expense/claims/{claim_b_id}",
            json={"expectedVersion": 1, "overCapReason": "跨部门改"},
            headers=_idem_header(ctx, "iso-dept-patch"),
        ).status_code
        == 403
    )

    _set_principal(app, monkeypatch, _make_principal(cashier, "cashier"))
    bad_pay = json_client.post(
        f"/api/v1/expense/claims/{claim_a_id}/pay",
        json={"paymentAccount": "CMB-OTHER", "period": "2026-11", "expectedVersion": 1},
        headers=_idem_header(ctx, "iso-cash-deny"),
    )
    assert bad_pay.status_code == 403 and bad_pay.json()["code"] == "DATA_SCOPE_DENIED"
    ok_pay = json_client.post(
        f"/api/v1/expense/claims/{claim_a_id}/pay",
        json={"paymentAccount": "CMB-ALPHA", "period": "2026-11", "expectedVersion": 1},
        headers=_idem_header(ctx, "iso-cash-ok"),
    )
    assert ok_pay.status_code == 200, ok_pay.text

    # C. 期末结账与反结账双重职责分离
    with Session(api_engine) as session, session.begin():
        p_req = _prep_period_close(session, ctx, True)
    reopen_period = p_req.path.split("/")[-2]
    _set_principal(app, monkeypatch, _make_principal(closer, "finance_manager"))
    close_ok = _send(json_client, "POST", p_req)
    assert close_ok.status_code == 200, close_ok.text
    assert close_ok.json()["status"] == "closed"

    # 原结账人不能自己申请反结账？实际校验在审批阶段剔除原结账人 + 申请人；
    # 此处由 requester 发起申请，验证 closer 与 requester 均不可审批，仅 third_approver 可批
    _set_principal(app, monkeypatch, _make_principal(requester, "finance_manager"))
    reopen_resp = json_client.post(
        f"/api/v1/accounting/periods/{reopen_period}/reopen-requests",
        json={"reason": "补录审计调整", "impact": "重算报表"},
        headers=_idem_header(ctx, "iso-reopen-req"),
    )
    assert reopen_resp.status_code == 200, reopen_resp.text
    reopen_app_id = reopen_resp.json()["approvalId"]

    for blocked_actor in (closer, requester):
        _set_principal(app, monkeypatch, _make_principal(blocked_actor, "finance_manager"))
        self_or_closer = json_client.post(
            f"/api/v1/approvals/{reopen_app_id}/decide",
            json={"decision": "approve", "comment": "越权自批"},
        )
        assert self_or_closer.status_code == 404

    _set_principal(app, monkeypatch, _make_principal(third_approver, "finance_manager"))
    third_ok = json_client.post(
        f"/api/v1/approvals/{reopen_app_id}/decide",
        json={"decision": "approve", "comment": "第三合资格人批准反结账"},
    )
    assert third_ok.status_code == 200, third_ok.text
    assert third_ok.json()["status"] == "approved"
