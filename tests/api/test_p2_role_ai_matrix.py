"""P2 全 115 接口 × 21 角色 × AI 开关矩阵与数据范围/脱敏回归测试。"""

# 中文注释、文档字符串与提示文本沿用项目中文标点口径。
# ruff: noqa: RUF002, RUF003

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from crosserp.api.routers import _platform_common
from crosserp.auth.roles import Role
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    AgentUndo,
    AppUser,
    Batch,
    Carrier,
    DemandFactor,
    EntityVersion,
    FileObject,
    FreightCheck,
    IamPermissionOverride,
    InventoryAlert,
    InventoryDoc,
    InventoryDocLine,
    Notification,
    NotifyChannel,
    NotifyRule,
    NotifySubscriptionSet,
    OrderException,
    PurchaseContract,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    PurchaseReturn,
    PurchaseReturnLine,
    RateCard,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    Report,
    ReportRun,
    Rfq,
    RfqLine,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    SalesReturnLine,
    Shipment,
    ShipmentLine,
    Sku,
    SkuCost,
    StockCount,
    StockCountLine,
    Store,
    Supplier,
    SupplierScore,
    SupplierStatement,
    TrackingEvent,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.iam.catalog import load_role_templates
from crosserp.iam.service import IAMService
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.dispatcher import ActionDispatcher
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

P2_PREFIXES = (
    "/api/v1/sales",
    "/api/v1/inventory",
    "/api/v1/logistics",
    "/api/v1/procurement",
    "/api/v1/notify",
    "/api/v1/dashboard",
    "/api/v1/reports",
)
_ORIGINAL_GET_PRINCIPAL = _platform_common.get_principal
_ORIGINAL_DISPATCHER_INIT = ActionDispatcher.__init__
_TEST_PASSWORD = "Matrix-p2-password-123"
_OWNED_STORE_ROLES = frozenset(
    {"store_operator", "advertising", "customer_service", "external_viewer"}
)
_WAREHOUSE_ONLY_ROLES = frozenset({"warehouse_logistics"})
_UNIMPLEMENTED_SCOPE_ROLES = frozenset(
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


@dataclass(frozen=True)
class PreparedRequest:
    """单次 HTTP 请求参数包。"""

    path: str
    json: dict[str, Any] | None = None
    headers: dict[str, str] | None = None


@dataclass(frozen=True)
class OperationDriver:
    """单个 P2 OpenAPI 操作的泛化测试驱动配置。"""

    method: str
    path: str
    permission: str
    risk_tier: str
    success_status: int
    prepare: Callable[[Session, SeedContext, bool], PreparedRequest]
    scope_mode: str = "dual"
    target_model: type[Any] | None = None
    state_check: Callable[[Session, str], bool] | None = None


@dataclass
class SeedContext:
    """P2 测试基础种子与自增计数上下文。"""

    store_a_id: UUID
    store_b_id: UUID
    wh_1_id: UUID
    wh_1b_id: UUID
    wh_2_id: UUID
    sku_a_code: str
    sku_b_code: str
    batch_a_id: UUID
    batch_b_id: UUID
    admin_user_id: UUID
    other_user_id: UUID
    current_user_id: UUID
    files_dir: Path
    carrier_id: UUID
    rate_card_id: UUID
    supplier_id: UUID
    contract_id: UUID
    po_draft_id: UUID
    po_approved_id: UUID
    po_received_id: UUID
    rfq_id: UUID
    statement_id: UUID
    alert_id: UUID
    stock_count_id: UUID
    inv_doc_id: UUID
    transfer_doc_id: UUID
    demand_factor_id: UUID
    plan_id: UUID
    plan_line_id: UUID
    shipment_planned_id: UUID
    shipment_transit_id: UUID
    freight_check_id: UUID
    tracking_event_id: UUID
    sales_order_unwh_id: UUID
    sales_order_ship_id: UUID
    sales_order_shipped_id: UUID
    sales_exception_id: UUID
    sales_return_id: UUID
    notify_channel_id: UUID
    notify_rule_id: UUID
    notify_message_id: UUID
    report_id: UUID
    report_run_id: UUID
    counter: int = 0

    def next_seq(self) -> int:
        self.counter += 1
        return self.counter

    def next_period(self) -> str:
        seq = self.next_seq()
        year = 2032 + (seq // 12)
        month = (seq % 12) + 1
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
            reason="p2 matrix test grant",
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
    agent_id: str = "p2-matrix-agent",
    represented_permissions: frozenset[str] | None = None,
) -> Principal:
    return Principal(
        user_id=user.id,
        roles=frozenset({role_slug}),
        actor_type=ActorType.AGENT if agent else ActorType.HUMAN,
        agent_id=agent_id if agent else None,
        on_behalf_of=user.id if agent else None,
        channel="mcp" if agent else "web",
        run_id=f"p2-run-{user.id.hex[:8]}" if agent else None,
        represented_permissions=represented_permissions,
    )


def _ensure_warehouse(
    session: Session, *, name: str, kind: str = "domestic", country: str = "CN"
) -> Warehouse:
    now = datetime.now(UTC)
    row = Warehouse(
        id=uuid4(),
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
    session.add(row)
    session.flush()
    _add_baseline_version(
        session,
        entity_type="Warehouse",
        entity_id=row.id,
        after={"id": str(row.id), "name": row.name, "status": row.status, "version": 1},
    )
    session.flush()
    return row


def _ensure_transit_warehouse(session: Session) -> None:
    if session.get(Warehouse, TRANSIT_WAREHOUSE_ID) is not None:
        return
    now = datetime.now(UTC)
    session.add(
        Warehouse(
            id=TRANSIT_WAREHOUSE_ID,
            name="系统在途仓",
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


def _add_baseline_version(
    session: Session, *, entity_type: str, entity_id: UUID, after: dict[str, Any]
) -> None:
    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type=entity_type,
            entity_id=str(entity_id),
            version=1,
            changed_at=datetime.now(UTC),
            actor_type="human",
            actor_id=None,
            action_id=f"{entity_type}.create",
            after_json=after,
        )
    )


def _mint_carrier(session: Session, ctx: SeedContext) -> Carrier:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    row = Carrier(
        id=uuid4(),
        name=f"P2承运商-{seq}",
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_rate_card(session: Session, ctx: SeedContext, carrier_id: UUID) -> RateCard:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    row = RateCard(
        id=uuid4(),
        carrier_id=carrier_id,
        charge_basis="chargeable_weight",
        currency="USD",
        zone=f"US-{seq}",
        bands_json=[{"minInclusive": 0, "maxExclusive": 1000, "unitPrice": "12.5000"}],
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_supplier(session: Session, ctx: SeedContext) -> Supplier:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    row = Supplier(
        id=uuid4(),
        name=f"P2供应商-{seq}",
        currency="CNY",
        tax_id=f"TAX91310000{seq:06d}",
        bank_account=f"6222021001122{seq:06d}",
        aliases_json=[f"ALIAS-{seq}"],
        status="active",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_contract(session: Session, ctx: SeedContext, supplier_id: UUID) -> PurchaseContract:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    row = PurchaseContract(
        id=uuid4(),
        supplier_id=supplier_id,
        title=f"P2年度框架合同-{seq}",
        valid_from=date(2026, 1, 1),
        valid_to=date(2028, 12, 31),
        file_id=None,
        status="draft",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_po(
    session: Session,
    ctx: SeedContext,
    *,
    supplier_id: UUID,
    warehouse_id: UUID,
    sku_code: str,
    status: str = "draft",
    qty: int = 10,
    received_qty: int = 0,
) -> PurchaseOrder:
    now = datetime.now(UTC)
    row = PurchaseOrder(
        id=uuid4(),
        supplier_id=supplier_id,
        warehouse_id=warehouse_id,
        currency="CNY",
        fx_rate=Decimal("1.0000"),
        total_amount=Decimal("100.0000"),
        base_total_amount=Decimal("100.0000"),
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    session.add(
        PurchaseOrderLine(
            id=uuid4(),
            po_id=row.id,
            line_no=1,
            internal_sku=sku_code,
            qty=qty,
            received_qty=received_qty,
            unit_price="10.0000",
            expected_at=datetime(2026, 12, 1, tzinfo=UTC),
            line_amount=Decimal("100.0000"),
            base_line_amount=Decimal("100.0000"),
        )
    )
    session.flush()
    return row


def _mint_received_po_with_receipt(
    session: Session,
    ctx: SeedContext,
    *,
    supplier_id: UUID,
    warehouse_id: UUID,
    sku_code: str,
    qty: int = 5,
) -> PurchaseOrder:
    po = _mint_po(
        session,
        ctx,
        supplier_id=supplier_id,
        warehouse_id=warehouse_id,
        sku_code=sku_code,
        status="received",
        qty=qty,
        received_qty=qty,
    )
    po_line = session.scalar(select(PurchaseOrderLine).where(PurchaseOrderLine.po_id == po.id))
    assert po_line is not None
    now = datetime.now(UTC)
    receipt = PurchaseReceipt(
        id=uuid4(),
        po_id=po.id,
        supplier_id=supplier_id,
        warehouse_id=warehouse_id,
        occurred_at=now,
        currency="CNY",
        total_amount=Decimal("50.0000"),
        base_total_amount=Decimal("50.0000"),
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
            internal_sku=sku_code,
            qty=qty,
            line_amount=Decimal("50.0000"),
            base_line_amount=Decimal("50.0000"),
        )
    )
    session.flush()
    return po


def _mint_purchase_return(
    session: Session,
    ctx: SeedContext,
    *,
    po: PurchaseOrder,
    sku_code: str,
    status: str = "draft",
) -> PurchaseReturn:
    po_line = session.scalar(select(PurchaseOrderLine).where(PurchaseOrderLine.po_id == po.id))
    assert po_line is not None
    now = datetime.now(UTC)
    ret = PurchaseReturn(
        id=uuid4(),
        po_id=po.id,
        supplier_id=po.supplier_id,
        warehouse_id=po.warehouse_id or ctx.wh_1_id,
        currency="CNY",
        total_amount=Decimal("10.0000"),
        base_total_amount=Decimal("10.0000"),
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(ret)
    session.flush()
    session.add(
        PurchaseReturnLine(
            id=uuid4(),
            return_id=ret.id,
            po_line_id=po_line.id,
            line_no=1,
            internal_sku=sku_code,
            qty=1,
            line_amount=Decimal("10.0000"),
            base_line_amount=Decimal("10.0000"),
        )
    )
    session.flush()
    return ret


def _mint_rfq(
    session: Session,
    ctx: SeedContext,
    *,
    supplier_id: UUID,
    sku_code: str,
    status: str = "draft",
) -> Rfq:
    now = datetime.now(UTC)
    rfq = Rfq(
        id=uuid4(),
        supplier_ids_json=[str(supplier_id)],
        due_at=date(2026, 12, 31),
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(rfq)
    session.flush()
    session.add(
        RfqLine(
            id=uuid4(),
            rfq_id=rfq.id,
            line_no=1,
            internal_sku=sku_code,
            qty=5,
        )
    )
    session.flush()
    return rfq


def _mint_statement(
    session: Session,
    ctx: SeedContext,
    *,
    supplier_id: UUID,
    status: str = "draft",
) -> SupplierStatement:
    now = datetime.now(UTC)
    row = SupplierStatement(
        id=uuid4(),
        supplier_id=supplier_id,
        period=ctx.next_period(),
        balance_amount=Decimal("100.0000"),
        currency="CNY",
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_alert(
    session: Session,
    ctx: SeedContext,
    *,
    warehouse_id: UUID,
    sku_code: str,
) -> InventoryAlert:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    row = InventoryAlert(
        id=uuid4(),
        warehouse_id=warehouse_id,
        internal_sku=f"{sku_code}-A{seq}",
        batch_id=None,
        batch_key="",
        kind="low_stock",
        status="open",
        current_qty=2,
        threshold_qty=10,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    _add_baseline_version(
        session,
        entity_type="InventoryAlert",
        entity_id=row.id,
        after={"id": str(row.id), "status": "open", "version": 1},
    )
    session.flush()
    return row


def _mint_stock_count(
    session: Session,
    ctx: SeedContext,
    *,
    warehouse_id: UUID,
    sku_code: str,
    status: str = "draft",
    count_qty: int | None = None,
) -> StockCount:
    now = datetime.now(UTC)
    row = StockCount(
        id=uuid4(),
        warehouse_id=warehouse_id,
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    session.add(
        StockCountLine(
            id=uuid4(),
            count_id=row.id,
            line_no=1,
            internal_sku=sku_code,
            batch_id=None,
            book_qty=10,
            count_qty=count_qty,
        )
    )
    _add_baseline_version(
        session,
        entity_type="StockCount",
        entity_id=row.id,
        after={"id": str(row.id), "status": row.status, "version": 1},
    )
    session.flush()
    return row


def _mint_inv_doc(
    session: Session,
    ctx: SeedContext,
    *,
    kind: str,
    status: str,
    warehouse_id: UUID | None = None,
    source_warehouse_id: UUID | None = None,
    destination_warehouse_id: UUID | None = None,
    sku_code: str,
    qty: int = 1,
) -> InventoryDoc:
    now = datetime.now(UTC)
    doc = InventoryDoc(
        id=uuid4(),
        kind=kind,
        warehouse_id=warehouse_id,
        source_warehouse_id=source_warehouse_id,
        destination_warehouse_id=destination_warehouse_id,
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(doc)
    session.flush()
    line = InventoryDocLine(
        id=uuid4(),
        doc_id=doc.id,
        line_no=1,
        internal_sku=sku_code,
        qty=qty,
        batch_id=None,
        amount_minor=Decimal("10.0000"),
        currency="CNY",
    )
    session.add(line)
    if status == "posted" and kind == "in" and warehouse_id is not None:
        post_stock_movement(
            session,
            warehouse_id=warehouse_id,
            internal_sku=sku_code,
            batch_id=None,
            qty_delta=qty,
            value_delta_minor=100000,
            source_type="inventory_doc_in",
            source_id=doc.id,
            posted_at=now,
            currency="CNY",
            is_sellable=True,
        )
        line.posted_amount_minor = Decimal("10.0000")
    _add_baseline_version(
        session,
        entity_type="InventoryDoc",
        entity_id=doc.id,
        after={"id": str(doc.id), "kind": doc.kind, "status": doc.status, "version": 1},
    )
    session.flush()
    return doc


def _mint_demand_factor(session: Session, ctx: SeedContext, *, proposed_by: UUID) -> DemandFactor:
    now = datetime.now(UTC)
    row = DemandFactor(
        id=uuid4(),
        scope=f"warehouse:{ctx.wh_1_id}",
        scope_kind="warehouse",
        scope_target=str(ctx.wh_1_id),
        multiplier="1.2000",
        valid_from=date(2026, 11, 1),
        valid_to=date(2026, 12, 31),
        status="draft",
        proposed_by=proposed_by,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_plan(
    session: Session,
    ctx: SeedContext,
    *,
    warehouse_id: UUID,
    sku_code: str,
) -> tuple[ReplenishmentPlan, ReplenishmentPlanLine]:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    plan = ReplenishmentPlan(
        id=uuid4(),
        horizon_days=14,
        warehouse_ids_json=[str(warehouse_id)],
        status="ready",
        input_hash=f"p2-plan-{seq}-{uuid4().hex[:8]}",
        created_by=ctx.admin_user_id,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(plan)
    session.flush()
    line = ReplenishmentPlanLine(
        id=uuid4(),
        plan_id=plan.id,
        warehouse_id=warehouse_id,
        internal_sku=sku_code,
        daily_scaled=10000,
        safety_days=7,
        lead_time_days=5,
        available=10,
        in_transit_qty=0,
        open_po_qty=0,
        safety_stock=7,
        multiplier="1.0000",
        suggested_qty=10,
        rounded_qty=10,
        frozen=False,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(line)
    session.flush()
    return plan, line


def _mint_shipment(
    session: Session,
    ctx: SeedContext,
    *,
    carrier_id: UUID,
    origin_warehouse_id: UUID,
    destination_warehouse_id: UUID,
    sku_code: str,
    status: str = "planned",
) -> Shipment:
    now = datetime.now(UTC)
    shipment = Shipment(
        id=uuid4(),
        carrier_id=carrier_id,
        origin_warehouse_id=origin_warehouse_id,
        destination_warehouse_id=destination_warehouse_id,
        eta=date(2026, 12, 15),
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(shipment)
    session.flush()
    move_amt = Decimal("10.0000") if status == "in_transit" else None
    session.add(
        ShipmentLine(
            id=uuid4(),
            shipment_id=shipment.id,
            line_no=1,
            internal_sku=sku_code,
            qty=1,
            batch_id=None,
            move_amount_minor=move_amt,
        )
    )
    if status == "in_transit":
        post_stock_movement(
            session,
            warehouse_id=TRANSIT_WAREHOUSE_ID,
            internal_sku=sku_code,
            batch_id=None,
            qty_delta=1,
            value_delta_minor=100000,
            source_type="shipment_depart_in_transit",
            source_id=shipment.id,
            posted_at=now,
            currency="CNY",
            is_sellable=True,
        )
    session.flush()
    return shipment


def _mint_freight_check(session: Session, shipment_id: UUID) -> FreightCheck:
    now = datetime.now(UTC)
    row = FreightCheck(
        id=uuid4(),
        shipment_id=shipment_id,
        expected_amount=Decimal("100.0000"),
        expected_currency="CNY",
        billed_amount=Decimal("100.0000"),
        billed_currency="CNY",
        status="open",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_tracking_event(session: Session, shipment_id: UUID) -> TrackingEvent:
    now = datetime.now(UTC)
    row = TrackingEvent(
        id=uuid4(),
        shipment_id=shipment_id,
        occurred_at=now,
        status="in_transit",
        location="CN-SZ",
        tags_json=[],
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_sales_order(
    session: Session,
    ctx: SeedContext,
    *,
    store_id: UUID,
    warehouse_id: UUID | None,
    sku_code: str,
    status: str = "pending",
    qty: int = 2,
) -> SalesOrder:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    order = SalesOrder(
        id=uuid4(),
        store_id=store_id,
        warehouse_id=warehouse_id,
        order_no=f"SO-P2-{seq}-{uuid4().hex[:6]}",
        fulfillment="FBM",
        status=status,
        ordered_at=now,
        shipped_at=now if status == "shipped" else None,
        buyer_name="Matrix Buyer",
        buyer_email="buyer@example.invalid",
        currency="USD",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(order)
    session.flush()
    session.add(
        SalesOrderLine(
            id=uuid4(),
            order_id=order.id,
            line_no=1,
            internal_sku=sku_code,
            qty=qty,
            unit_price_amount=Decimal("25.0000"),
            currency="USD",
        )
    )
    session.flush()
    return order


def _mint_order_exception(
    session: Session,
    *,
    order_id: UUID,
    store_id: UUID,
    kind: str = "address_invalid",
) -> OrderException:
    now = datetime.now(UTC)
    row = OrderException(
        id=uuid4(),
        order_id=order_id,
        store_id=store_id,
        kind=kind,
        status="open",
        tags_json=[],
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_sales_return(
    session: Session,
    *,
    order_id: UUID,
    store_id: UUID,
    sku_code: str,
) -> SalesReturn:
    now = datetime.now(UTC)
    ret = SalesReturn(
        id=uuid4(),
        order_id=order_id,
        store_id=store_id,
        warehouse_id=None,
        status="received",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(ret)
    session.flush()
    session.add(
        SalesReturnLine(
            id=uuid4(),
            return_id=ret.id,
            line_no=1,
            internal_sku=sku_code,
            qty=1,
        )
    )
    session.flush()
    return ret


def _mint_notify_channel(session: Session, ctx: SeedContext) -> NotifyChannel:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    row = NotifyChannel(
        id=uuid4(),
        plugin="webhook",
        name=f"P2渠道-{seq}",
        enabled=True,
        endpoint_url="https://example.invalid/notify",
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_notify_rule(session: Session, ctx: SeedContext) -> NotifyRule:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    row = NotifyRule(
        id=uuid4(),
        event_type=f"matrix.event.{seq}",
        min_severity="info",
        enabled=True,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_notification(session: Session, recipient_user_id: UUID) -> Notification:
    now = datetime.now(UTC)
    row = Notification(
        id=uuid4(),
        recipient_user_id=recipient_user_id,
        kind="inventory_alert",
        status="unread",
        ref_entity="SalesOrder",
        ref_id=str(uuid4()),
        payload_json={"title": "P2测试通知"},
        created_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_report(
    session: Session,
    ctx: SeedContext,
    *,
    source_entity: str = "SalesOrder",
    columns: list[dict[str, Any]] | None = None,
) -> Report:
    seq = ctx.next_seq()
    now = datetime.now(UTC)
    row = Report(
        id=uuid4(),
        name=f"P2报表-{seq}",
        source_entity=source_entity,
        columns_json=columns or [{"field": "orderNo", "aggregate": "none"}],
        filters_json=[],
        group_by=None,
        owner_id=ctx.admin_user_id,
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _mint_report_run(
    session: Session,
    ctx: SeedContext,
    *,
    report_id: UUID,
    run_by: UUID,
    contains_sensitive: bool = False,
) -> ReportRun:
    now = datetime.now(UTC)
    csv_bytes = b"orderNo\nSO-1\n"
    digest = hashlib.sha256(csv_bytes).hexdigest()
    file_obj = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
    if file_obj is None:
        ctx.files_dir.mkdir(parents=True, exist_ok=True)
        storage_path = ctx.files_dir / f"{digest}.csv"
        storage_path.write_bytes(csv_bytes)
        file_obj = FileObject(
            id=uuid4(),
            sha256=digest,
            filename=f"report-{digest[:8]}.csv",
            content_type="text/csv; charset=utf-8",
            size=len(csv_bytes),
            storage_path=str(storage_path),
            uploaded_by=run_by,
            created_at=now,
        )
        session.add(file_obj)
        session.flush()
    run = ReportRun(
        id=uuid4(),
        report_id=report_id,
        run_by=run_by,
        file_id=file_obj.id,
        row_count=1,
        contains_sensitive=contains_sensitive,
        created_at=now,
    )
    session.add(run)
    session.flush()
    return run


def _seed_context(session: Session, files_dir: Path) -> SeedContext:
    now = datetime.now(UTC)
    admin = _create_role_user(
        session, username=f"p2-admin-{uuid4().hex[:6]}", role_slugs=("admin",)
    )
    other = _create_role_user(
        session, username=f"p2-other-{uuid4().hex[:6]}", role_slugs=("operator",)
    )

    store_a = Store(
        id=uuid4(), platform="amazon", marketplace="US", name="P2-Store-A", currency="USD"
    )
    store_b = Store(
        id=uuid4(), platform="amazon", marketplace="DE", name="P2-Store-B", currency="EUR"
    )
    session.add_all([store_a, store_b])
    session.flush()

    _ensure_transit_warehouse(session)
    wh_1 = _ensure_warehouse(session, name="P2-WH-1")
    wh_1b = _ensure_warehouse(session, name="P2-WH-1B")
    wh_2 = _ensure_warehouse(session, name="P2-WH-2")

    sku_a_code = "P2-SKU-A"
    sku_b_code = "P2-SKU-B"
    session.add_all(
        [
            Sku(
                id=uuid4(),
                store_id=store_a.id,
                platform_sku="P2-PSKU-A",
                internal_sku=sku_a_code,
                title="P2商品A",
                aliases_json=[],
                active=True,
                created_at=now,
                updated_at=now,
            ),
            Sku(
                id=uuid4(),
                store_id=store_b.id,
                platform_sku="P2-PSKU-B",
                internal_sku=sku_b_code,
                title="P2商品B",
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
                unit_cost=Decimal("12.0000"),
                currency="CNY",
                freight_per_unit=Decimal("2.0000"),
                period="2026-11",
                source="manual",
                status="effective",
                version=1,
                created_at=now,
                updated_at=now,
                provenance_json={},
            ),
        ]
    )
    batch_a = Batch(
        id=uuid4(),
        batch_no="BATCH-P2-A",
        internal_sku=sku_a_code,
        expires_at=date(2027, 12, 31),
        version=1,
        created_at=now,
        updated_at=now,
    )
    batch_b = Batch(
        id=uuid4(),
        batch_no="BATCH-P2-B",
        internal_sku=sku_b_code,
        expires_at=date(2027, 12, 31),
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add_all([batch_a, batch_b])
    session.flush()

    # 为 wh_1 / wh_2 注入充足现货流水与结存，保证发货/调拨/退货全流程可运行。
    post_stock_movement(
        session,
        warehouse_id=wh_1.id,
        internal_sku=sku_a_code,
        batch_id=None,
        qty_delta=100000,
        value_delta_minor=1000000000,
        source_type="opening",
        source_id=uuid4(),
        posted_at=now,
        currency="CNY",
        is_sellable=True,
    )
    post_stock_movement(
        session,
        warehouse_id=wh_1.id,
        internal_sku=sku_a_code,
        batch_id=batch_a.id,
        qty_delta=500,
        value_delta_minor=5000000,
        source_type="opening",
        source_id=uuid4(),
        posted_at=now,
        currency="CNY",
        is_sellable=True,
    )
    post_stock_movement(
        session,
        warehouse_id=wh_2.id,
        internal_sku=sku_b_code,
        batch_id=batch_b.id,
        qty_delta=500,
        value_delta_minor=5000000,
        source_type="opening",
        source_id=uuid4(),
        posted_at=now,
        currency="CNY",
        is_sellable=True,
    )

    ctx = SeedContext(
        store_a_id=store_a.id,
        store_b_id=store_b.id,
        wh_1_id=wh_1.id,
        wh_1b_id=wh_1b.id,
        wh_2_id=wh_2.id,
        sku_a_code=sku_a_code,
        sku_b_code=sku_b_code,
        batch_a_id=batch_a.id,
        batch_b_id=batch_b.id,
        admin_user_id=admin.id,
        other_user_id=other.id,
        current_user_id=admin.id,
        files_dir=files_dir,
        carrier_id=uuid4(),
        rate_card_id=uuid4(),
        supplier_id=uuid4(),
        contract_id=uuid4(),
        po_draft_id=uuid4(),
        po_approved_id=uuid4(),
        po_received_id=uuid4(),
        rfq_id=uuid4(),
        statement_id=uuid4(),
        alert_id=uuid4(),
        stock_count_id=uuid4(),
        inv_doc_id=uuid4(),
        transfer_doc_id=uuid4(),
        demand_factor_id=uuid4(),
        plan_id=uuid4(),
        plan_line_id=uuid4(),
        shipment_planned_id=uuid4(),
        shipment_transit_id=uuid4(),
        freight_check_id=uuid4(),
        tracking_event_id=uuid4(),
        sales_order_unwh_id=uuid4(),
        sales_order_ship_id=uuid4(),
        sales_order_shipped_id=uuid4(),
        sales_exception_id=uuid4(),
        sales_return_id=uuid4(),
        notify_channel_id=uuid4(),
        notify_rule_id=uuid4(),
        notify_message_id=uuid4(),
        report_id=uuid4(),
        report_run_id=uuid4(),
    )

    carrier = _mint_carrier(session, ctx)
    rate_card = _mint_rate_card(session, ctx, carrier.id)
    supplier = _mint_supplier(session, ctx)
    contract = _mint_contract(session, ctx, supplier.id)
    po_draft = _mint_po(
        session,
        ctx,
        supplier_id=supplier.id,
        warehouse_id=wh_1.id,
        sku_code=sku_a_code,
        status="draft",
    )
    po_approved = _mint_po(
        session,
        ctx,
        supplier_id=supplier.id,
        warehouse_id=wh_1.id,
        sku_code=sku_a_code,
        status="approved",
        qty=100000,
    )
    po_received = _mint_received_po_with_receipt(
        session, ctx, supplier_id=supplier.id, warehouse_id=wh_1.id, sku_code=sku_a_code, qty=100000
    )
    rfq = _mint_rfq(session, ctx, supplier_id=supplier.id, sku_code=sku_a_code, status="sent")
    statement = _mint_statement(session, ctx, supplier_id=supplier.id, status="draft")
    alert = _mint_alert(session, ctx, warehouse_id=wh_1.id, sku_code=sku_a_code)
    stock_count = _mint_stock_count(
        session, ctx, warehouse_id=wh_1.id, sku_code=sku_a_code, status="counting", count_qty=10
    )
    inv_doc = _mint_inv_doc(
        session, ctx, kind="in", status="draft", warehouse_id=wh_1.id, sku_code=sku_a_code
    )
    transfer_doc = _mint_inv_doc(
        session,
        ctx,
        kind="transfer",
        status="draft",
        source_warehouse_id=wh_1.id,
        destination_warehouse_id=wh_1b.id,
        sku_code=sku_a_code,
    )
    demand_factor = _mint_demand_factor(session, ctx, proposed_by=other.id)
    plan, plan_line = _mint_plan(session, ctx, warehouse_id=wh_1.id, sku_code=sku_a_code)
    shipment_planned = _mint_shipment(
        session,
        ctx,
        carrier_id=carrier.id,
        origin_warehouse_id=wh_1.id,
        destination_warehouse_id=wh_1b.id,
        sku_code=sku_a_code,
        status="planned",
    )
    shipment_transit = _mint_shipment(
        session,
        ctx,
        carrier_id=carrier.id,
        origin_warehouse_id=wh_1.id,
        destination_warehouse_id=wh_1b.id,
        sku_code=sku_a_code,
        status="in_transit",
    )
    freight_check = _mint_freight_check(session, shipment_planned.id)
    tracking_event = _mint_tracking_event(session, shipment_planned.id)
    sales_order_unwh = _mint_sales_order(
        session, ctx, store_id=store_a.id, warehouse_id=None, sku_code=sku_a_code, status="pending"
    )
    sales_order_ship = _mint_sales_order(
        session,
        ctx,
        store_id=store_a.id,
        warehouse_id=wh_1.id,
        sku_code=sku_a_code,
        status="pending",
        qty=1,
    )
    sales_order_shipped = _mint_sales_order(
        session,
        ctx,
        store_id=store_a.id,
        warehouse_id=wh_1.id,
        sku_code=sku_a_code,
        status="shipped",
        qty=10,
    )
    sales_exception = _mint_order_exception(
        session, order_id=sales_order_unwh.id, store_id=store_a.id
    )
    sales_return = _mint_sales_return(
        session, order_id=sales_order_shipped.id, store_id=store_a.id, sku_code=sku_a_code
    )
    notify_channel = _mint_notify_channel(session, ctx)
    notify_rule = _mint_notify_rule(session, ctx)
    notify_message = _mint_notification(session, admin.id)
    report = _mint_report(session, ctx)
    report_run = _mint_report_run(session, ctx, report_id=report.id, run_by=admin.id)

    ctx.carrier_id = carrier.id
    ctx.rate_card_id = rate_card.id
    ctx.supplier_id = supplier.id
    ctx.contract_id = contract.id
    ctx.po_draft_id = po_draft.id
    ctx.po_approved_id = po_approved.id
    ctx.po_received_id = po_received.id
    ctx.rfq_id = rfq.id
    ctx.statement_id = statement.id
    ctx.alert_id = alert.id
    ctx.stock_count_id = stock_count.id
    ctx.inv_doc_id = inv_doc.id
    ctx.transfer_doc_id = transfer_doc.id
    ctx.demand_factor_id = demand_factor.id
    ctx.plan_id = plan.id
    ctx.plan_line_id = plan_line.id
    ctx.shipment_planned_id = shipment_planned.id
    ctx.shipment_transit_id = shipment_transit.id
    ctx.freight_check_id = freight_check.id
    ctx.tracking_event_id = tracking_event.id
    ctx.sales_order_unwh_id = sales_order_unwh.id
    ctx.sales_order_ship_id = sales_order_ship.id
    ctx.sales_order_shipped_id = sales_order_shipped.id
    ctx.sales_exception_id = sales_exception.id
    ctx.sales_return_id = sales_return.id
    ctx.notify_channel_id = notify_channel.id
    ctx.notify_rule_id = notify_rule.id
    ctx.notify_message_id = notify_message.id
    ctx.report_id = report.id
    ctx.report_run_id = report_run.id

    # 初始化 SupplierScore 基线以便 score 列表直接有内容。
    session.add(
        SupplierScore(
            id=uuid4(),
            supplier_id=supplier.id,
            as_of=datetime(2026, 11, 1, tzinfo=UTC),
            period="2026-11",
            status="insufficient_data",
            version=1,
            created_at=now,
            updated_at=now,
        )
    )
    session.flush()
    return ctx


def _static_get(
    path_builder: Callable[[SeedContext], str],
) -> Callable[[Session, SeedContext, bool], PreparedRequest]:
    def prepare(_session: Session, ctx: SeedContext, _mint: bool) -> PreparedRequest:
        return PreparedRequest(path=path_builder(ctx))

    return prepare


# ---------- Dashboard & Reports (10) ----------
def _prep_report_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/reports",
        json={
            "name": f"MatrixReport-{ctx.next_seq()}",
            "sourceEntity": "SalesOrder",
            "columns": [{"field": "orderNo", "aggregate": "none"}],
        },
    )


def _prep_report_run(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    rid = _mint_report(session, ctx).id if mint else ctx.report_id
    return PreparedRequest(path=f"/api/v1/reports/{rid}/run", json={})


def _prep_report_export(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    run_id = (
        _mint_report_run(session, ctx, report_id=ctx.report_id, run_by=ctx.current_user_id).id
        if mint
        else ctx.report_run_id
    )
    return PreparedRequest(path=f"/api/v1/reports/runs/{run_id}/export")


# ---------- Notify (12) ----------
def _prep_notify_channel_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/notify/channels",
        json={
            "plugin": "webhook",
            "name": f"MatrixChannel-{ctx.next_seq()}",
            "endpointUrl": "https://example.invalid/hook",
        },
    )


def _prep_notify_channel_update(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_notify_channel(session, ctx)
        if mint
        else session.get(NotifyChannel, ctx.notify_channel_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/notify/channels/{row.id}",
        json={"expectedVersion": int(row.version), "name": f"UpdatedChannel-{ctx.next_seq()}"},
    )


def _prep_notify_channel_test(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    cid = _mint_notify_channel(session, ctx).id if mint else ctx.notify_channel_id
    return PreparedRequest(path=f"/api/v1/notify/channels/{cid}/test", json={})


def _prep_notify_read_all(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    if mint:
        _mint_notification(session, ctx.current_user_id)
    return PreparedRequest(path="/api/v1/notify/messages/read-all", json={})


def _prep_notify_read_one(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    mid = _mint_notification(session, ctx.current_user_id).id if mint else ctx.notify_message_id
    return PreparedRequest(path=f"/api/v1/notify/messages/{mid}/read", json={})


def _prep_notify_rule_update(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = _mint_notify_rule(session, ctx) if mint else session.get(NotifyRule, ctx.notify_rule_id)
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/notify/rules/{row.id}",
        json={
            "expectedVersion": int(row.version),
            "enabled": True,
            "eventType": row.event_type,
            "minSeverity": "warning",
        },
    )


def _prep_notify_subscriptions_update(
    session: Session, ctx: SeedContext, mint: bool
) -> PreparedRequest:
    set_row = session.get(NotifySubscriptionSet, ctx.current_user_id) if mint else None
    list_version = 0 if set_row is None else int(set_row.list_version)
    return PreparedRequest(
        path="/api/v1/notify/subscriptions",
        json={
            "listVersion": list_version,
            "items": [{"eventType": f"order.alert.{ctx.next_seq()}", "channel": "in_app"}],
        },
    )


# ---------- Sales (12) ----------
def _prep_sales_exc_resolve(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_order_exception(session, order_id=ctx.sales_order_unwh_id, store_id=ctx.store_a_id)
        if mint
        else session.get(OrderException, ctx.sales_exception_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/sales/exceptions/{row.id}/resolve",
        json={"expectedVersion": int(row.version), "reason": "matrix exception resolved"},
    )


def _prep_sales_exc_tag(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_order_exception(session, order_id=ctx.sales_order_unwh_id, store_id=ctx.store_a_id)
        if mint
        else session.get(OrderException, ctx.sales_exception_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/sales/exceptions/{row.id}/tag",
        json={"expectedVersion": int(row.version), "tags": [f"tag-{ctx.next_seq()}"]},
    )


def _prep_sales_orders_batch_ship(
    session: Session, ctx: SeedContext, mint: bool
) -> PreparedRequest:
    order = (
        _mint_sales_order(
            session,
            ctx,
            store_id=ctx.store_a_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            qty=1,
        )
        if mint
        else session.get(SalesOrder, ctx.sales_order_ship_id)
    )
    assert order is not None
    return PreparedRequest(
        path="/api/v1/sales/orders/ship",
        json={
            "orders": [{"id": str(order.id), "expectedVersion": int(order.version)}],
            "occurredAt": "2026-11-28T06:00:00Z",
        },
    )


def _prep_sales_order_ship(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    order = (
        _mint_sales_order(
            session,
            ctx,
            store_id=ctx.store_a_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            qty=1,
        )
        if mint
        else session.get(SalesOrder, ctx.sales_order_ship_id)
    )
    assert order is not None
    return PreparedRequest(
        path=f"/api/v1/sales/orders/{order.id}/ship",
        json={"expectedVersion": int(order.version), "occurredAt": "2026-11-28T06:00:00Z"},
    )


def _prep_sales_order_return(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    order = (
        _mint_sales_order(
            session,
            ctx,
            store_id=ctx.store_a_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            status="shipped",
            qty=5,
        )
        if mint
        else session.get(SalesOrder, ctx.sales_order_shipped_id)
    )
    assert order is not None
    return PreparedRequest(
        path=f"/api/v1/sales/orders/{order.id}/returns",
        json={
            "expectedVersion": int(order.version),
            "lines": [{"internalSku": ctx.sku_a_code, "qty": 1}],
        },
    )


def _prep_sales_return_dispose(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    ret = (
        _mint_sales_return(
            session,
            order_id=ctx.sales_order_shipped_id,
            store_id=ctx.store_a_id,
            sku_code=ctx.sku_a_code,
        )
        if mint
        else session.get(SalesReturn, ctx.sales_return_id)
    )
    assert ret is not None
    return PreparedRequest(
        path=f"/api/v1/sales/returns/{ret.id}/dispose",
        json={
            "expectedVersion": int(ret.version),
            "disposition": "scrap",
            "occurredAt": "2026-11-28T06:00:00Z",
        },
    )


# ---------- Inventory (32) ----------
def _prep_inv_alert_ack(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_alert(session, ctx, warehouse_id=ctx.wh_1_id, sku_code=ctx.sku_a_code)
        if mint
        else session.get(InventoryAlert, ctx.alert_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/alerts/{row.id}/ack",
        json={"expectedVersion": int(row.version)},
    )


def _prep_inv_count_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(path="/api/v1/inventory/counts", json={"warehouseId": str(ctx.wh_1_id)})


def _prep_inv_count_lines(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_stock_count(
            session, ctx, warehouse_id=ctx.wh_1_id, sku_code=ctx.sku_a_code, status="draft"
        )
        if mint
        else session.get(StockCount, ctx.stock_count_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/counts/{row.id}/lines",
        json={
            "expectedVersion": int(row.version),
            "lines": [{"internalSku": ctx.sku_a_code, "countQty": 10}],
        },
    )


def _prep_inv_count_submit(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_stock_count(
            session,
            ctx,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            status="counting",
            count_qty=10,
        )
        if mint
        else session.get(StockCount, ctx.stock_count_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/counts/{row.id}/submit",
        json={"expectedVersion": int(row.version)},
    )


def _prep_inv_count_post(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_stock_count(
            session,
            ctx,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            status="approved",
            count_qty=10,
        )
        if mint
        else session.get(StockCount, ctx.stock_count_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/counts/{row.id}/post",
        json={"expectedVersion": int(row.version)},
    )


def _prep_inv_doc_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/inventory/docs",
        json={
            "kind": "in",
            "warehouseId": str(ctx.wh_1_id),
            "lines": [
                {
                    "internalSku": ctx.sku_a_code,
                    "qty": 1,
                    "amount": {"amountMinor": 10000, "currency": "CNY"},
                }
            ],
        },
    )


def _prep_inv_doc_post(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_inv_doc(
            session,
            ctx,
            kind="in",
            status="draft",
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
        )
        if mint
        else session.get(InventoryDoc, ctx.inv_doc_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/docs/{row.id}/post",
        json={"expectedVersion": int(row.version)},
    )


def _prep_inv_doc_reverse(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_inv_doc(
            session,
            ctx,
            kind="in",
            status="posted",
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
        )
        if mint
        else session.get(InventoryDoc, ctx.inv_doc_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/docs/{row.id}/reverse",
        json={"expectedVersion": int(row.version), "reason": "matrix doc reverse check"},
    )


def _prep_inv_transfer_post(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_inv_doc(
            session,
            ctx,
            kind="transfer",
            status="draft",
            source_warehouse_id=ctx.wh_1_id,
            destination_warehouse_id=ctx.wh_1b_id,
            sku_code=ctx.sku_a_code,
        )
        if mint
        else session.get(InventoryDoc, ctx.transfer_doc_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/transfers/{row.id}/post",
        json={"expectedVersion": int(row.version)},
    )


def _prep_demand_factor_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/inventory/replenishment/demand-factors",
        json={
            "scope": f"warehouse:{ctx.wh_1_id}",
            "multiplier": "1.1500",
            "validFrom": "2026-11-01",
            "validTo": "2026-12-31",
        },
    )


def _prep_demand_factor_approve(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_demand_factor(session, ctx, proposed_by=ctx.other_user_id)
        if mint
        else session.get(DemandFactor, ctx.demand_factor_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/replenishment/demand-factors/{row.id}/approve",
        json={"expectedVersion": int(row.version)},
    )


def _prep_plan_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/inventory/replenishment/plans",
        json={"horizonDays": 14, "warehouseIds": [str(ctx.wh_1_id)]},
    )


def _prep_plan_line_patch(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    if mint:
        plan, line = _mint_plan(session, ctx, warehouse_id=ctx.wh_1_id, sku_code=ctx.sku_a_code)
    else:
        plan = session.get(ReplenishmentPlan, ctx.plan_id)
        line = session.get(ReplenishmentPlanLine, ctx.plan_line_id)
    assert plan is not None and line is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/replenishment/plans/{plan.id}/lines/{line.id}",
        json={"expectedVersion": int(plan.version), "frozen": True},
    )


def _prep_plan_line_convert(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    if mint:
        plan, line = _mint_plan(session, ctx, warehouse_id=ctx.wh_1_id, sku_code=ctx.sku_a_code)
    else:
        plan = session.get(ReplenishmentPlan, ctx.plan_id)
        line = session.get(ReplenishmentPlanLine, ctx.plan_line_id)
    assert plan is not None and line is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/replenishment/plans/{plan.id}/lines/{line.id}/convert",
        json={"expectedVersion": int(plan.version), "supplierId": str(ctx.supplier_id)},
    )


def _prep_warehouse_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/inventory/warehouses",
        json={
            "name": f"MatrixWH-{ctx.next_seq()}",
            "kind": "domestic",
            "country": "CN",
            "owner": "matrix",
        },
    )


def _prep_warehouse_status(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = session.get(Warehouse, ctx.wh_1b_id)
    assert row is not None
    target_status = "inactive" if (mint and row.status == "active") else "active"
    return PreparedRequest(
        path="/api/v1/inventory/warehouses/status",
        json={
            "ids": [str(row.id)],
            "status": target_status,
            "versions": [{"id": str(row.id), "expectedVersion": int(row.version)}],
        },
    )


def _prep_warehouse_patch(session: Session, ctx: SeedContext, _mint: bool) -> PreparedRequest:
    row = session.get(Warehouse, ctx.wh_1b_id)
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/inventory/warehouses/{row.id}",
        json={"expectedVersion": int(row.version), "name": f"P2-WH-1B-{ctx.next_seq()}"},
    )


# ---------- Logistics (17) ----------
def _prep_carrier_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/logistics/carriers",
        json={"name": f"MatrixCarrier-{ctx.next_seq()}"},
    )


def _prep_carrier_status(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = _mint_carrier(session, ctx) if mint else session.get(Carrier, ctx.carrier_id)
    assert row is not None
    return PreparedRequest(
        path="/api/v1/logistics/carriers/status",
        json={
            "ids": [str(row.id)],
            "status": "inactive",
            "versions": [{"id": str(row.id), "expectedVersion": int(row.version)}],
        },
    )


def _prep_carrier_patch(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = _mint_carrier(session, ctx) if mint else session.get(Carrier, ctx.carrier_id)
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/logistics/carriers/{row.id}",
        json={"expectedVersion": int(row.version), "name": f"UpdatedCarrier-{ctx.next_seq()}"},
    )


def _prep_freight_check_submit(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    if mint:
        shipment = _mint_shipment(
            session,
            ctx,
            carrier_id=ctx.carrier_id,
            origin_warehouse_id=ctx.wh_1_id,
            destination_warehouse_id=ctx.wh_1b_id,
            sku_code=ctx.sku_a_code,
            status="planned",
        )
        row = _mint_freight_check(session, shipment.id)
    else:
        row = session.get(FreightCheck, ctx.freight_check_id)
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/logistics/fee-checks/{row.id}/submit",
        json={"expectedVersion": int(row.version), "result": "matched"},
    )


def _prep_rate_card_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/logistics/rate-cards",
        json={
            "carrierId": str(ctx.carrier_id),
            "chargeBasis": "chargeable_weight",
            "currency": "USD",
            "zone": f"EU-{ctx.next_seq()}",
            "bands": [{"minInclusive": 0, "maxExclusive": 500, "unitPrice": "8.5000"}],
        },
    )


def _prep_rate_card_patch(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_rate_card(session, ctx, ctx.carrier_id)
        if mint
        else session.get(RateCard, ctx.rate_card_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/logistics/rate-cards/{row.id}",
        json={"expectedVersion": int(row.version), "zone": f"UK-{ctx.next_seq()}"},
    )


def _prep_shipment_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/logistics/shipments",
        json={
            "carrierId": str(ctx.carrier_id),
            "originWarehouseId": str(ctx.wh_1_id),
            "destinationWarehouseId": str(ctx.wh_1b_id),
            "eta": "2026-12-20",
            "lines": [{"internalSku": ctx.sku_a_code, "qty": 1}],
        },
    )


def _prep_shipment_depart(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_shipment(
            session,
            ctx,
            carrier_id=ctx.carrier_id,
            origin_warehouse_id=ctx.wh_1_id,
            destination_warehouse_id=ctx.wh_1b_id,
            sku_code=ctx.sku_a_code,
            status="planned",
        )
        if mint
        else session.get(Shipment, ctx.shipment_planned_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/logistics/shipments/{row.id}/depart",
        json={"expectedVersion": int(row.version), "occurredAt": "2026-11-28T06:00:00Z"},
    )


def _prep_shipment_arrive(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_shipment(
            session,
            ctx,
            carrier_id=ctx.carrier_id,
            origin_warehouse_id=ctx.wh_1_id,
            destination_warehouse_id=ctx.wh_1b_id,
            sku_code=ctx.sku_a_code,
            status="in_transit",
        )
        if mint
        else session.get(Shipment, ctx.shipment_transit_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/logistics/shipments/{row.id}/arrive",
        json={"expectedVersion": int(row.version), "occurredAt": "2026-11-28T08:00:00Z"},
    )


def _prep_shipment_charges(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_shipment(
            session,
            ctx,
            carrier_id=ctx.carrier_id,
            origin_warehouse_id=ctx.wh_1_id,
            destination_warehouse_id=ctx.wh_1b_id,
            sku_code=ctx.sku_a_code,
            status="planned",
        )
        if mint
        else session.get(Shipment, ctx.shipment_planned_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/logistics/shipments/{row.id}/charges",
        json={
            "expectedVersion": int(row.version),
            "charges": [
                {"chargeType": "freight", "amount": {"amountMinor": 500000, "currency": "CNY"}}
            ],
        },
    )


def _prep_tracking_classify(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_tracking_event(session, ctx.shipment_planned_id)
        if mint
        else session.get(TrackingEvent, ctx.tracking_event_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/logistics/tracking/{row.id}/classify",
        json={
            "expectedVersion": int(row.version),
            "tags": ["customs_hold"],
            "reason": f"track-{ctx.next_seq()}",
        },
    )


# ---------- Procurement (32) ----------
def _prep_contract_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/procurement/contracts",
        json={
            "supplierId": str(ctx.supplier_id),
            "title": f"MatrixContract-{ctx.next_seq()}",
            "validFrom": "2026-01-01",
            "validTo": "2028-12-31",
        },
    )


def _prep_contract_submit(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_contract(session, ctx, ctx.supplier_id)
        if mint
        else session.get(PurchaseContract, ctx.contract_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/procurement/contracts/{row.id}/submit",
        json={"expectedVersion": int(row.version)},
    )


def _prep_po_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/procurement/orders",
        json={
            "supplierId": str(ctx.supplier_id),
            "currency": "CNY",
            "warehouseId": str(ctx.wh_1_id),
            "lines": [
                {
                    "internalSku": ctx.sku_a_code,
                    "qty": 5,
                    "unitPrice": "10.0000",
                    "expectedAt": "2026-12-31T00:00:00Z",
                }
            ],
        },
    )


def _prep_po_submit(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_po(
            session,
            ctx,
            supplier_id=ctx.supplier_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
        )
        if mint
        else session.get(PurchaseOrder, ctx.po_draft_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/procurement/orders/{row.id}/submit",
        json={"expectedVersion": int(row.version)},
    )


def _prep_po_cancel(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_po(
            session,
            ctx,
            supplier_id=ctx.supplier_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
        )
        if mint
        else session.get(PurchaseOrder, ctx.po_draft_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/procurement/orders/{row.id}/cancel",
        json={"expectedVersion": int(row.version), "reason": "matrix cancel"},
    )


def _prep_receipt_create(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    po = (
        _mint_po(
            session,
            ctx,
            supplier_id=ctx.supplier_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            status="approved",
            qty=10,
        )
        if mint
        else session.get(PurchaseOrder, ctx.po_approved_id)
    )
    assert po is not None
    return PreparedRequest(
        path="/api/v1/procurement/receipts",
        json={
            "poId": str(po.id),
            "warehouseId": str(ctx.wh_1_id),
            "purchaseOrderExpectedVersion": int(po.version),
            "occurredAt": "2026-11-28T06:00:00Z",
            "lines": [{"internalSku": ctx.sku_a_code, "qty": 2}],
        },
    )


def _prep_preturn_create(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    po = (
        _mint_received_po_with_receipt(
            session,
            ctx,
            supplier_id=ctx.supplier_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            qty=5,
        )
        if mint
        else session.get(PurchaseOrder, ctx.po_received_id)
    )
    assert po is not None
    return PreparedRequest(
        path="/api/v1/procurement/returns",
        json={
            "poId": str(po.id),
            "warehouseId": str(ctx.wh_1_id),
            "purchaseOrderExpectedVersion": int(po.version),
            "lines": [{"internalSku": ctx.sku_a_code, "qty": 1}],
        },
    )


def _prep_preturn_confirm(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    if mint:
        po = _mint_received_po_with_receipt(
            session,
            ctx,
            supplier_id=ctx.supplier_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            qty=5,
        )
        ret = _mint_purchase_return(session, ctx, po=po, sku_code=ctx.sku_a_code, status="draft")
    else:
        ret = _mint_purchase_return(
            session,
            ctx,
            po=session.get(PurchaseOrder, ctx.po_received_id),  # type: ignore[arg-type]
            sku_code=ctx.sku_a_code,
            status="draft",
        )
    return PreparedRequest(
        path=f"/api/v1/procurement/returns/{ret.id}/confirm",
        json={"expectedVersion": int(ret.version)},
    )


def _prep_rfq_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/procurement/rfqs",
        json={
            "supplierIds": [str(ctx.supplier_id)],
            "lines": [{"internalSku": ctx.sku_a_code, "qty": 5}],
            "dueAt": "2026-12-31",
        },
    )


def _prep_rfq_send(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_rfq(
            session, ctx, supplier_id=ctx.supplier_id, sku_code=ctx.sku_a_code, status="draft"
        )
        if mint
        else session.get(Rfq, ctx.rfq_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/procurement/rfqs/{row.id}/send",
        json={"expectedVersion": int(row.version)},
    )


def _prep_rfq_quotes(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_rfq(session, ctx, supplier_id=ctx.supplier_id, sku_code=ctx.sku_a_code, status="sent")
        if mint
        else session.get(Rfq, ctx.rfq_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/procurement/rfqs/{row.id}/quotes",
        json={
            "expectedVersion": int(row.version),
            "supplierId": str(ctx.supplier_id),
            "lines": [{"internalSku": ctx.sku_a_code, "unitPrice": "9.5000", "currency": "CNY"}],
        },
    )


def _prep_rfq_award(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_rfq(
            session, ctx, supplier_id=ctx.supplier_id, sku_code=ctx.sku_a_code, status="quoted"
        )
        if mint
        else session.get(Rfq, ctx.rfq_id)
    )
    assert row is not None
    if mint:
        from crosserp.db.schema import RfqQuote

        session.add(
            RfqQuote(
                id=uuid4(),
                rfq_id=row.id,
                supplier_id=ctx.supplier_id,
                currency="CNY",
                lines_json=[{"internalSku": ctx.sku_a_code, "unitPrice": "9.5000"}],
                updated_at=datetime.now(UTC),
            )
        )
        session.flush()
    return PreparedRequest(
        path=f"/api/v1/procurement/rfqs/{row.id}/award",
        json={"expectedVersion": int(row.version), "supplierId": str(ctx.supplier_id)},
    )


def _prep_statement_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/procurement/statements",
        json={"supplierId": str(ctx.supplier_id), "period": ctx.next_period()},
    )


def _prep_statement_submit(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_statement(session, ctx, supplier_id=ctx.supplier_id, status="draft")
        if mint
        else session.get(SupplierStatement, ctx.statement_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/procurement/statements/{row.id}/submit",
        json={"expectedVersion": int(row.version)},
    )


def _prep_statement_dispute(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = (
        _mint_statement(session, ctx, supplier_id=ctx.supplier_id, status="confirmed")
        if mint
        else session.get(SupplierStatement, ctx.statement_id)
    )
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/procurement/statements/{row.id}/dispute",
        json={"expectedVersion": int(row.version), "reason": "matrix dispute amount mismatch"},
    )


def _prep_scores_recalculate(_s: Session, _ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/procurement/supplier-scores/recalculate",
        json={"asOf": "2026-11-28T00:00:00Z"},
    )


def _prep_supplier_create(_s: Session, ctx: SeedContext, _m: bool) -> PreparedRequest:
    return PreparedRequest(
        path="/api/v1/procurement/suppliers",
        json={"name": f"MatrixSupplier-{ctx.next_seq()}", "currency": "CNY"},
    )


def _prep_supplier_status(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = _mint_supplier(session, ctx) if mint else session.get(Supplier, ctx.supplier_id)
    assert row is not None
    return PreparedRequest(
        path="/api/v1/procurement/suppliers/status",
        json={
            "ids": [str(row.id)],
            "status": "blocked",
            "versions": [{"id": str(row.id), "expectedVersion": int(row.version)}],
        },
    )


def _prep_supplier_patch(session: Session, ctx: SeedContext, mint: bool) -> PreparedRequest:
    row = _mint_supplier(session, ctx) if mint else session.get(Supplier, ctx.supplier_id)
    assert row is not None
    return PreparedRequest(
        path=f"/api/v1/procurement/suppliers/{row.id}",
        json={"expectedVersion": int(row.version), "name": f"UpdatedSup-{ctx.next_seq()}"},
    )


_DRIVER_DEFS: tuple[OperationDriver, ...] = (
    # Dashboard (5)
    OperationDriver(
        "GET",
        "/api/v1/dashboard/calendar",
        "report:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/dashboard/calendar"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/dashboard/home",
        "report:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/dashboard/home"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/dashboard/periods",
        "report:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/dashboard/periods"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/dashboard/summary",
        "report:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/dashboard/summary?period=2026-11"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/dashboard/todos",
        "report:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/dashboard/todos"),
    ),
    # Reports (5)
    OperationDriver(
        "GET",
        "/api/v1/reports",
        "report:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/reports"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/reports",
        "report:write",
        "medium",
        201,
        _prep_report_create,
        target_model=Report,
    ),
    OperationDriver(
        "GET",
        "/api/v1/reports/runs/{runId}/export",
        "report:export",
        "none",
        200,
        _prep_report_export,
    ),
    OperationDriver(
        "GET",
        "/api/v1/reports/{id}",
        "report:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/reports/{c.report_id}"),
    ),
    OperationDriver(
        "POST", "/api/v1/reports/{id}/run", "report:read", "low", 200, _prep_report_run
    ),
    # Notify (12)
    OperationDriver(
        "GET",
        "/api/v1/notify/channel-plugins",
        "notification:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/notify/channel-plugins"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/notify/channels",
        "notification:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/notify/channels"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/notify/channels",
        "notification:create",
        "critical",
        201,
        _prep_notify_channel_create,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/notify/channels/{id}",
        "notification:write",
        "critical",
        200,
        _prep_notify_channel_update,
    ),
    OperationDriver(
        "POST",
        "/api/v1/notify/channels/{id}/test",
        "notification:write",
        "low",
        200,
        _prep_notify_channel_test,
    ),
    OperationDriver(
        "GET",
        "/api/v1/notify/messages",
        "notification:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/notify/messages"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/notify/messages/read-all",
        "notification:read",
        "low",
        200,
        _prep_notify_read_all,
    ),
    OperationDriver(
        "POST",
        "/api/v1/notify/messages/{id}/read",
        "notification:read",
        "low",
        200,
        _prep_notify_read_one,
    ),
    OperationDriver(
        "GET",
        "/api/v1/notify/rules",
        "notification:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/notify/rules"),
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/notify/rules/{id}",
        "notification:write",
        "critical",
        200,
        _prep_notify_rule_update,
    ),
    OperationDriver(
        "GET",
        "/api/v1/notify/subscriptions",
        "notification:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/notify/subscriptions"),
    ),
    OperationDriver(
        "PUT",
        "/api/v1/notify/subscriptions",
        "notification:write",
        "critical",
        200,
        _prep_notify_subscriptions_update,
    ),
    # Sales (12)
    OperationDriver(
        "GET",
        "/api/v1/sales/channels",
        "sales_order:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/sales/channels"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/sales/exceptions",
        "sales_order:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/sales/exceptions"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/sales/exceptions/{id}/resolve",
        "sales_order:write",
        "medium",
        200,
        _prep_sales_exc_resolve,
    ),
    OperationDriver(
        "POST",
        "/api/v1/sales/exceptions/{id}/tag",
        "sales_order:write",
        "low",
        200,
        _prep_sales_exc_tag,
    ),
    OperationDriver(
        "GET",
        "/api/v1/sales/fulfillment",
        "sales_order:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/sales/fulfillment"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/sales/orders",
        "sales_order:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/sales/orders"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/sales/orders/ship",
        "delivery_note:submit",
        "high",
        200,
        _prep_sales_orders_batch_ship,
        scope_mode="sales_ship",
        target_model=SalesOrder,
    ),
    OperationDriver(
        "GET",
        "/api/v1/sales/orders/{id}",
        "sales_order:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/sales/orders/{c.sales_order_unwh_id}"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/sales/orders/{id}/returns",
        "sales_order:write",
        "medium",
        201,
        _prep_sales_order_return,
        target_model=SalesReturn,
    ),
    OperationDriver(
        "POST",
        "/api/v1/sales/orders/{id}/ship",
        "delivery_note:submit",
        "high",
        200,
        _prep_sales_order_ship,
        scope_mode="sales_ship",
        target_model=SalesOrder,
    ),
    OperationDriver(
        "GET",
        "/api/v1/sales/returns",
        "sales_order:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/sales/returns"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/sales/returns/{id}/dispose",
        "delivery_note:submit",
        "high",
        200,
        _prep_sales_return_dispose,
        scope_mode="sales_ship",
        target_model=SalesReturn,
    ),
    # Inventory (32)
    OperationDriver(
        "GET",
        "/api/v1/inventory/alerts",
        "stock_ledger:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/alerts"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/alerts/{id}/ack",
        "stock_ledger:read",
        "low",
        200,
        _prep_inv_alert_ack,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/balances",
        "stock_ledger:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/balances"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/batches",
        "batch:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/batches"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/counts",
        "stock_reconciliation:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/counts"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/counts",
        "stock_reconciliation:create",
        "medium",
        201,
        _prep_inv_count_create,
        scope_mode="warehouse_write",
        target_model=StockCount,
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/counts/{id}",
        "stock_reconciliation:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/inventory/counts/{c.stock_count_id}"),
        scope_mode="warehouse_detail",
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/inventory/counts/{id}/lines",
        "stock_reconciliation:create",
        "medium",
        200,
        _prep_inv_count_lines,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/counts/{id}/post",
        "stock_reconciliation:write",
        "critical",
        200,
        _prep_inv_count_post,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/counts/{id}/submit",
        "stock_reconciliation:submit",
        "high",
        200,
        _prep_inv_count_submit,
        scope_mode="warehouse_write",
        target_model=StockCount,
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/docs",
        "stock_entry:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/docs"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/docs",
        "stock_entry:create",
        "medium",
        201,
        _prep_inv_doc_create,
        scope_mode="warehouse_write",
        target_model=InventoryDoc,
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/docs/{id}",
        "stock_entry:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/inventory/docs/{c.inv_doc_id}"),
        scope_mode="warehouse_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/docs/{id}/post",
        "stock_entry:write",
        "high",
        200,
        _prep_inv_doc_post,
        scope_mode="warehouse_write",
        target_model=InventoryDoc,
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/docs/{id}/reverse",
        "stock_entry:cancel",
        "high",
        200,
        _prep_inv_doc_reverse,
        scope_mode="warehouse_write",
        target_model=InventoryDoc,
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/movements",
        "stock_ledger:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/movements"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/on-hand",
        "stock_ledger:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/on-hand"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/replenishment/demand-factors",
        "material_request:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/replenishment/demand-factors"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/replenishment/demand-factors",
        "material_request:write",
        "medium",
        201,
        _prep_demand_factor_create,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/replenishment/demand-factors/{id}/approve",
        "material_request:approve",
        "critical",
        200,
        _prep_demand_factor_approve,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/replenishment/plans",
        "material_request:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/replenishment/plans"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/replenishment/plans",
        "material_request:create",
        "low",
        202,
        _prep_plan_create,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/replenishment/plans/latest",
        "material_request:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/replenishment/plans/latest"),
        scope_mode="warehouse_detail",
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/replenishment/plans/{id}",
        "material_request:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/inventory/replenishment/plans/{c.plan_id}"),
        scope_mode="warehouse_detail",
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/inventory/replenishment/plans/{id}/lines/{lineId}",
        "material_request:write",
        "medium",
        200,
        _prep_plan_line_patch,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/replenishment/plans/{id}/lines/{lineId}/convert",
        "material_request:submit",
        "medium",
        200,
        _prep_plan_line_convert,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/stock-ledger",
        "stock_ledger:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/stock-ledger"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/transfers/{id}/post",
        "stock_entry:write",
        "high",
        200,
        _prep_inv_transfer_post,
        scope_mode="warehouse_write",
        target_model=InventoryDoc,
    ),
    OperationDriver(
        "GET",
        "/api/v1/inventory/warehouses",
        "warehouse:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/inventory/warehouses"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/warehouses",
        "warehouse:create",
        "medium",
        201,
        _prep_warehouse_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/inventory/warehouses/status",
        "warehouse:write",
        "medium",
        200,
        _prep_warehouse_status,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/inventory/warehouses/{id}",
        "warehouse:write",
        "medium",
        200,
        _prep_warehouse_patch,
        scope_mode="warehouse_write",
    ),
    # Logistics (17)
    OperationDriver(
        "GET",
        "/api/v1/logistics/carriers",
        "shipment:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/logistics/carriers"),
    ),
    OperationDriver(
        "POST", "/api/v1/logistics/carriers", "shipment:create", "medium", 201, _prep_carrier_create
    ),
    OperationDriver(
        "POST",
        "/api/v1/logistics/carriers/status",
        "shipment:write",
        "medium",
        200,
        _prep_carrier_status,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/logistics/carriers/{id}",
        "shipment:write",
        "medium",
        200,
        _prep_carrier_patch,
    ),
    OperationDriver(
        "GET",
        "/api/v1/logistics/fee-checks",
        "shipment:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/logistics/fee-checks"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/logistics/fee-checks/{id}/submit",
        "shipment:write",
        "high",
        200,
        _prep_freight_check_submit,
        scope_mode="warehouse_write",
        target_model=FreightCheck,
    ),
    OperationDriver(
        "GET",
        "/api/v1/logistics/rate-cards",
        "shipment:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/logistics/rate-cards"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/logistics/rate-cards",
        "shipment:create",
        "medium",
        201,
        _prep_rate_card_create,
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/logistics/rate-cards/{id}",
        "shipment:write",
        "medium",
        200,
        _prep_rate_card_patch,
    ),
    OperationDriver(
        "GET",
        "/api/v1/logistics/shipments",
        "shipment:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/logistics/shipments"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/logistics/shipments",
        "shipment:create",
        "medium",
        201,
        _prep_shipment_create,
        scope_mode="warehouse_write",
        target_model=Shipment,
    ),
    OperationDriver(
        "GET",
        "/api/v1/logistics/shipments/{id}",
        "shipment:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/logistics/shipments/{c.shipment_planned_id}"),
        scope_mode="warehouse_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/logistics/shipments/{id}/arrive",
        "shipment:write",
        "high",
        200,
        _prep_shipment_arrive,
        scope_mode="warehouse_write",
        target_model=Shipment,
    ),
    OperationDriver(
        "POST",
        "/api/v1/logistics/shipments/{id}/charges",
        "shipment:write",
        "high",
        200,
        _prep_shipment_charges,
        scope_mode="warehouse_write",
        target_model=Shipment,
    ),
    OperationDriver(
        "POST",
        "/api/v1/logistics/shipments/{id}/depart",
        "shipment:write",
        "high",
        200,
        _prep_shipment_depart,
        scope_mode="warehouse_write",
        target_model=Shipment,
    ),
    OperationDriver(
        "GET",
        "/api/v1/logistics/tracking",
        "shipment:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/logistics/tracking"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/logistics/tracking/{id}/classify",
        "shipment:write",
        "low",
        200,
        _prep_tracking_classify,
        scope_mode="warehouse_write",
    ),
    # Procurement (32)
    OperationDriver(
        "GET",
        "/api/v1/procurement/contracts",
        "contract:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/contracts"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/contracts",
        "contract:create",
        "medium",
        201,
        _prep_contract_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/contracts/{id}",
        "contract:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/procurement/contracts/{c.contract_id}"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/contracts/{id}/submit",
        "contract:submit",
        "high",
        200,
        _prep_contract_submit,
        target_model=PurchaseContract,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/lookups",
        "purchase_order:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/lookups"),
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/orders",
        "purchase_order:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/orders"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/orders",
        "purchase_order:create",
        "medium",
        201,
        _prep_po_create,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/orders/{id}",
        "purchase_order:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/procurement/orders/{c.po_draft_id}"),
        scope_mode="warehouse_detail",
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/orders/{id}/cancel",
        "purchase_order:write",
        "critical",
        200,
        _prep_po_cancel,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/orders/{id}/submit",
        "purchase_order:submit",
        "high",
        200,
        _prep_po_submit,
        scope_mode="warehouse_write",
        target_model=PurchaseOrder,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/receipts",
        "purchase_receipt:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/receipts"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/receipts",
        "purchase_receipt:submit",
        "high",
        200,
        _prep_receipt_create,
        scope_mode="warehouse_write",
        target_model=PurchaseReceipt,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/returns",
        "purchase_order:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/returns"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/returns",
        "purchase_order:create",
        "medium",
        201,
        _prep_preturn_create,
        scope_mode="warehouse_write",
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/returns/{id}/confirm",
        "purchase_order:write",
        "high",
        200,
        _prep_preturn_confirm,
        scope_mode="warehouse_write",
        target_model=PurchaseReturn,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/rfqs",
        "request_for_quotation:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/rfqs"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/rfqs",
        "request_for_quotation:create",
        "medium",
        201,
        _prep_rfq_create,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/rfqs/{id}",
        "request_for_quotation:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/procurement/rfqs/{c.rfq_id}"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/rfqs/{id}/award",
        "request_for_quotation:submit",
        "medium",
        200,
        _prep_rfq_award,
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/rfqs/{id}/quotes",
        "request_for_quotation:write",
        "medium",
        201,
        _prep_rfq_quotes,
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/rfqs/{id}/send",
        "request_for_quotation:submit",
        "high",
        200,
        _prep_rfq_send,
        target_model=Rfq,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/statements",
        "supplier:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/statements"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/statements",
        "supplier:create",
        "medium",
        201,
        _prep_statement_create,
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/statements/{id}/dispute",
        "supplier:write",
        "high",
        200,
        _prep_statement_dispute,
        target_model=SupplierStatement,
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/statements/{id}/submit",
        "supplier:write",
        "high",
        200,
        _prep_statement_submit,
        target_model=SupplierStatement,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/supplier-scores",
        "supplier_scorecard:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/supplier-scores"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/supplier-scores/recalculate",
        "supplier_scorecard:write",
        "low",
        200,
        _prep_scores_recalculate,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/suppliers",
        "supplier:read",
        "none",
        200,
        _static_get(lambda _c: "/api/v1/procurement/suppliers"),
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/suppliers",
        "supplier:create",
        "high",
        201,
        _prep_supplier_create,
        target_model=Supplier,
    ),
    OperationDriver(
        "POST",
        "/api/v1/procurement/suppliers/status",
        "supplier:write",
        "medium",
        200,
        _prep_supplier_status,
    ),
    OperationDriver(
        "GET",
        "/api/v1/procurement/suppliers/{id}",
        "supplier:read",
        "none",
        200,
        _static_get(lambda c: f"/api/v1/procurement/suppliers/{c.supplier_id}"),
    ),
    OperationDriver(
        "PATCH",
        "/api/v1/procurement/suppliers/{id}",
        "supplier:write",
        "high",
        200,
        _prep_supplier_patch,
        target_model=Supplier,
    ),
)

OPERATION_DRIVERS: dict[tuple[str, str], OperationDriver] = {
    (d.method, d.path): d for d in _DRIVER_DEFS
}


def _discover_openapi_v1_and_p2(
    api_database: str,
) -> tuple[int, dict[tuple[str, str], dict[str, Any]]]:
    app = create_app(api_database)
    spec = app.openapi()
    total_v1 = 0
    p2_routes: dict[tuple[str, str], dict[str, Any]] = {}
    for path, path_item in spec["paths"].items():
        if not path.startswith("/api/v1/"):
            continue
        for method in ("get", "post", "put", "patch", "delete"):
            if method not in path_item:
                continue
            total_v1 += 1
            if path.startswith(P2_PREFIXES):
                p2_routes[(method.upper(), path)] = path_item[method]["x-crosserp"]
    return total_v1, p2_routes


def _expected_outcome(
    driver: OperationDriver,
    role_slug: str,
    role_permissions: frozenset[str],
    *,
    is_agent: bool,
    ai_enabled: bool,
) -> tuple[int, str | None]:
    if driver.permission not in role_permissions:
        return 404, None
    if role_slug in _UNIMPLEMENTED_SCOPE_ROLES:
        return 403, "SCOPE_DIMENSION_UNIMPLEMENTED"
    if role_slug in _OWNED_STORE_ROLES:
        if driver.scope_mode == "warehouse_detail":
            return 404, None
        if driver.scope_mode == "warehouse_write":
            return 403, "DATA_SCOPE_DENIED"
    if role_slug in _WAREHOUSE_ONLY_ROLES and driver.scope_mode == "sales_ship":
        return 403, "DATA_SCOPE_DENIED"
    if is_agent and not ai_enabled and driver.risk_tier != "none":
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


def test_p2_operations_inventory_complete(api_database: str) -> None:
    """精确断言 /api/v1/ 共 410 个接口且 P2 全部 115 个接口都有驱动覆盖。"""
    total_v1, p2_routes = _discover_openapi_v1_and_p2(api_database)
    assert total_v1 == 410
    assert len(p2_routes) == 115
    assert len(_DRIVER_DEFS) == 115
    assert set(OPERATION_DRIVERS) == set(p2_routes)
    for key, meta in p2_routes.items():
        driver = OPERATION_DRIVERS[key]
        assert meta["entity"], key
        assert meta["action"], key
        assert meta["permission"] == driver.permission, key
        assert meta["riskTier"] == driver.risk_tier, key


def test_p2_21_roles_and_ai_http_matrix(
    json_client: TestClient, api_engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """P2 全 115 接口 × 21 角色 × Human / Agent(on) / Agent(off) 与委托权限收窄回归矩阵。"""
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

    with Session(api_engine) as session, session.begin():
        ctx = _seed_context(session, tmp_path / "matrix_files")
        seeded_users: dict[str, AppUser] = {}
        for slug in sorted(expected_roles):
            granted_stores = (ctx.store_a_id,) if slug in _OWNED_STORE_ROLES else ()
            granted_warehouses = (
                (ctx.wh_1_id, ctx.wh_1b_id) if slug in _WAREHOUSE_ONLY_ROLES else ()
            )
            user = _create_role_user(
                session,
                username=f"p2m-{slug}",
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

    # 1) 未登录全部 115 接口返回 401 AUTH_REQUIRED
    _set_principal(app, monkeypatch, None)
    fallback_reqs: dict[tuple[str, str], PreparedRequest] = {}
    with Session(api_engine) as session:
        for key, driver in OPERATION_DRIVERS.items():
            req = driver.prepare(session, ctx, False)
            fallback_reqs[key] = req
            resp = _send(json_client, driver.method, req)
            assert resp.status_code == 401, (driver.method, driver.path, resp.text)
            assert resp.json()["code"] == "AUTH_REQUIRED"

    # 2) 21 角色 × Human 与 Agent(ai_enabled=True) 遍历全 115 接口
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
                target_count_before: int | None = None
                if needs_fresh:
                    with Session(api_engine) as session, session.begin():
                        req = driver.prepare(session, ctx, True)
                        if is_agent and driver.risk_tier == "medium":
                            undo_before = int(
                                session.scalar(select(func.count()).select_from(AgentUndo)) or 0
                            )
                        if (
                            is_agent
                            and driver.risk_tier == "high"
                            and driver.target_model is not None
                        ):
                            target_count_before = int(
                                session.scalar(
                                    select(func.count()).select_from(driver.target_model)
                                )
                                or 0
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
                        if (
                            driver.target_model is not None
                            and target_count_before is not None
                            and driver.method == "POST"
                            and driver.target_model in {Supplier, PurchaseReceipt}
                        ):
                            with Session(api_engine) as check:
                                target_count_after = int(
                                    check.scalar(
                                        select(func.count()).select_from(driver.target_model)
                                    )
                                    or 0
                                )
                            assert target_count_after == target_count_before, (driver.path,)

    # 3) 高风险 Agent 写入不改变主实体状态专项校验（发货订单、采购单提交）
    admin_user, _ = role_users[Role.ADMIN.value]
    ctx.current_user_id = admin_user.id
    admin_agent = _make_principal(admin_user, Role.ADMIN.value, agent=True)
    admin_human = _make_principal(admin_user, Role.ADMIN.value, agent=False)
    _set_principal(app, monkeypatch, admin_agent)
    with Session(api_engine) as session, session.begin():
        ship_order = _mint_sales_order(
            session,
            ctx,
            store_id=ctx.store_a_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            qty=1,
        )
        ship_order_id = ship_order.id
        po_draft = _mint_po(
            session,
            ctx,
            supplier_id=ctx.supplier_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
        )
        po_draft_id = po_draft.id
    ship_resp = json_client.post(
        f"/api/v1/sales/orders/{ship_order_id}/ship",
        json={"expectedVersion": 1, "occurredAt": "2026-11-28T06:00:00Z"},
    )
    assert ship_resp.status_code == 200 and ship_resp.json()["applied"] is False
    po_resp = json_client.post(
        f"/api/v1/procurement/orders/{po_draft_id}/submit",
        json={"expectedVersion": 1},
    )
    assert po_resp.status_code == 200 and po_resp.json()["applied"] is False
    with Session(api_engine) as check:
        assert check.get(SalesOrder, ship_order_id).status == "pending"  # type: ignore[union-attr]
        assert check.get(PurchaseOrder, po_draft_id).status == "draft"  # type: ignore[union-attr]

    # 4) AI 关闭态（ai_enabled=False）：全部 62 个写动作返回 409 AI_MODE_OFF，
    #    53 个只读不被阻断，真人可写
    ai_state["enabled"] = False
    _set_principal(app, monkeypatch, admin_agent)
    for _key, driver in OPERATION_DRIVERS.items():
        if driver.risk_tier == "none":
            with Session(api_engine) as session, session.begin():
                req = driver.prepare(session, ctx, True)
            resp = _send(json_client, driver.method, req)
            assert resp.status_code == driver.success_status, (
                driver.method,
                driver.path,
                resp.text,
            )
        else:
            with Session(api_engine) as session, session.begin():
                req = driver.prepare(session, ctx, True)
            resp = _send(json_client, driver.method, req)
            assert resp.status_code == 409, (
                driver.method,
                driver.path,
                resp.status_code,
                resp.text,
            )
            assert resp.json()["code"] == "AI_MODE_OFF", resp.json()

    _set_principal(app, monkeypatch, admin_human)
    human_carrier = json_client.post(
        "/api/v1/logistics/carriers", json={"name": f"HumanCarrierOff-{ctx.next_seq()}"}
    )
    assert human_carrier.status_code == 201, human_carrier.text

    # 5) 委托权限收窄（represented_permissions）：仅放行显式委托集合
    ai_state["enabled"] = True
    narrowed_agent = _make_principal(
        admin_user,
        Role.ADMIN.value,
        agent=True,
        represented_permissions=frozenset({"sales_order:read", "warehouse:read"}),
    )
    _set_principal(app, monkeypatch, narrowed_agent)
    assert json_client.get("/api/v1/sales/orders").status_code == 200
    assert json_client.get("/api/v1/inventory/warehouses").status_code == 200
    assert json_client.get("/api/v1/procurement/orders").status_code == 404
    assert (
        json_client.post(
            "/api/v1/inventory/warehouses",
            json={"name": "NarrowBlockedWH", "kind": "domestic", "country": "CN"},
        ).status_code
        == 404
    )


def test_p2_dual_dimension_store_warehouse_isolation(
    json_client: TestClient, api_engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证店铺(store_a) × 仓库(wh_1) 双维隔离：越界店/越界仓读写被拒且列表与报表不泄露。"""
    app = json_client.app
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        ctx = _seed_context(session, tmp_path / "dual_scope_files")
        # 组合 store_operator + warehouse_logistics 以同时启用店铺与仓库两个真实维度
        dual_user = _create_role_user(
            session,
            username="p2-dual-op",
            role_slugs=("store_operator", "warehouse_logistics"),
            granted_stores=(ctx.store_a_id,),
            granted_warehouses=(ctx.wh_1_id,),
        )
        _allow_permissions(
            session,
            dual_user.id,
            "sales_order:read",
            "delivery_note:submit",
            "stock_entry:read",
            "stock_entry:create",
            "stock_reconciliation:read",
            "shipment:read",
            "shipment:create",
            "purchase_order:read",
            "purchase_order:create",
            "purchase_receipt:read",
            "report:read",
            "report:write",
            "report:export",
        )
        # 造出对比数据：A+wh_1、A+wh_2、B+wh_1、B+wh_2
        order_a_w1 = _mint_sales_order(
            session,
            ctx,
            store_id=ctx.store_a_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            qty=1,
        )
        order_a_w2 = _mint_sales_order(
            session,
            ctx,
            store_id=ctx.store_a_id,
            warehouse_id=ctx.wh_2_id,
            sku_code=ctx.sku_b_code,
            qty=1,
        )
        order_b_w1 = _mint_sales_order(
            session,
            ctx,
            store_id=ctx.store_b_id,
            warehouse_id=ctx.wh_1_id,
            sku_code=ctx.sku_a_code,
            qty=1,
        )
        doc_w2 = _mint_inv_doc(
            session,
            ctx,
            kind="in",
            status="draft",
            warehouse_id=ctx.wh_2_id,
            sku_code=ctx.sku_b_code,
        )
        count_w2 = _mint_stock_count(
            session, ctx, warehouse_id=ctx.wh_2_id, sku_code=ctx.sku_b_code, status="draft"
        )
        ship_w2 = _mint_shipment(
            session,
            ctx,
            carrier_id=ctx.carrier_id,
            origin_warehouse_id=ctx.wh_1_id,
            destination_warehouse_id=ctx.wh_2_id,
            sku_code=ctx.sku_a_code,
        )
        po_w2 = _mint_po(
            session,
            ctx,
            supplier_id=ctx.supplier_id,
            warehouse_id=ctx.wh_2_id,
            sku_code=ctx.sku_b_code,
        )
        sales_report = _mint_report(
            session,
            ctx,
            source_entity="SalesOrder",
            columns=[{"field": "orderNo", "aggregate": "none"}],
        )
        dual_id = dual_user.id

    _set_principal(
        app,
        monkeypatch,
        Principal(user_id=dual_id, roles=frozenset({"store_operator", "warehouse_logistics"})),
    )

    # 1) 销售订单双维隔离：A+wh_1 可读，A+wh_2 与 B+wh_1 均不可读(404)且不可发货(403)
    orders_resp = json_client.get("/api/v1/sales/orders")
    assert orders_resp.status_code == 200
    order_ids = {item["id"] for item in orders_resp.json()["items"]}
    assert str(order_a_w1.id) in order_ids
    assert str(order_a_w2.id) not in order_ids
    assert str(order_b_w1.id) not in order_ids

    assert json_client.get(f"/api/v1/sales/orders/{order_a_w1.id}").status_code == 200
    assert json_client.get(f"/api/v1/sales/orders/{order_a_w2.id}").status_code == 404
    assert json_client.get(f"/api/v1/sales/orders/{order_b_w1.id}").status_code == 404

    for denied_order in (order_a_w2.id, order_b_w1.id):
        resp = json_client.post(
            f"/api/v1/sales/orders/{denied_order}/ship",
            json={"expectedVersion": 1, "occurredAt": "2026-11-28T06:00:00Z"},
        )
        assert resp.status_code == 403 and resp.json()["code"] == "DATA_SCOPE_DENIED"

    # 2) 库存仓库隔离：列表仅含 wh_1，访问 wh_2 详情 404，写入 wh_2 403
    bal_resp = json_client.get("/api/v1/inventory/balances")
    assert bal_resp.status_code == 200
    assert {item["warehouseId"] for item in bal_resp.json()["items"]} == {str(ctx.wh_1_id)}
    assert json_client.get(f"/api/v1/inventory/docs/{doc_w2.id}").status_code == 404
    assert json_client.get(f"/api/v1/inventory/counts/{count_w2.id}").status_code == 404
    inv_write = json_client.post(
        "/api/v1/inventory/docs",
        json={
            "kind": "in",
            "warehouseId": str(ctx.wh_2_id),
            "lines": [
                {
                    "internalSku": ctx.sku_b_code,
                    "qty": 1,
                    "amount": {"amountMinor": 10000, "currency": "CNY"},
                }
            ],
        },
    )
    assert inv_write.status_code == 403 and inv_write.json()["code"] == "DATA_SCOPE_DENIED"

    # 3) 物流头程隔离：origin=wh_1, dest=wh_2 越界不可见(404)，新建含 wh_2 403
    ship_list = json_client.get("/api/v1/logistics/shipments")
    assert ship_list.status_code == 200
    assert str(ship_w2.id) not in {item["id"] for item in ship_list.json()["items"]}
    assert json_client.get(f"/api/v1/logistics/shipments/{ship_w2.id}").status_code == 404
    ship_create = json_client.post(
        "/api/v1/logistics/shipments",
        json={
            "carrierId": str(ctx.carrier_id),
            "originWarehouseId": str(ctx.wh_1_id),
            "destinationWarehouseId": str(ctx.wh_2_id),
            "lines": [{"internalSku": ctx.sku_a_code, "qty": 1}],
        },
    )
    assert ship_create.status_code == 403 and ship_create.json()["code"] == "DATA_SCOPE_DENIED"

    # 4) 采购单隔离：wh_2 采购单不可见(404)，新建 wh_2 采购单 403
    po_list = json_client.get("/api/v1/procurement/orders")
    assert po_list.status_code == 200
    assert str(po_w2.id) not in {item["id"] for item in po_list.json()["items"]}
    assert json_client.get(f"/api/v1/procurement/orders/{po_w2.id}").status_code == 404
    po_create = json_client.post(
        "/api/v1/procurement/orders",
        json={
            "supplierId": str(ctx.supplier_id),
            "currency": "CNY",
            "warehouseId": str(ctx.wh_2_id),
            "lines": [
                {
                    "internalSku": ctx.sku_b_code,
                    "qty": 1,
                    "unitPrice": "10.0000",
                    "expectedAt": "2026-12-31T00:00:00Z",
                }
            ],
        },
    )
    assert po_create.status_code == 403 and po_create.json()["code"] == "DATA_SCOPE_DENIED"

    # 5) 报表运行与导出严格按 store_a × wh_1 过滤，不泄露 store_b 或 wh_2 订单
    run_resp = json_client.post(f"/api/v1/reports/{sales_report.id}/run", json={})
    assert run_resp.status_code == 200, run_resp.text
    run_id = run_resp.json()["runId"]
    csv_resp = json_client.get(f"/api/v1/reports/runs/{run_id}/export")
    assert csv_resp.status_code == 200
    csv_text = csv_resp.text
    assert order_a_w1.order_no in csv_text
    assert order_a_w2.order_no not in csv_text
    assert order_b_w1.order_no not in csv_text


def test_p2_field_level_redaction(
    json_client: TestClient, api_engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 sku.cost:read 与 supplier:write（taxId/bankAccount）字段级脱敏策略。"""
    app = json_client.app
    with Session(api_engine, expire_on_commit=False) as session, session.begin():
        ctx = _seed_context(session, tmp_path / "redact_files")
        # 1) 无 sku.cost:read 且无 supplier:write 的全局读账号（finance + 补齐读权限）
        no_sensitive_user = _create_role_user(
            session, username="p2-no-sensitive", role_slugs=(Role.FINANCE.value,)
        )
        _allow_permissions(
            session,
            no_sensitive_user.id,
            "stock_ledger:read",
            "stock_entry:read",
            "report:read",
            "report:write",
            "report:export",
            "supplier:read",
        )
        # 2) 有 sku.cost:read 但无 supplier:write（accountant 默认有 sku.cost:read）
        cost_only_user = _create_role_user(
            session, username="p2-cost-only", role_slugs=("accountant",)
        )
        _allow_permissions(
            session,
            cost_only_user.id,
            "stock_entry:read",
            "report:write",
            "report:export",
            "supplier:read",
        )
        # 3) 同时具备 supplier:write 的角色（admin）
        full_user = session.get(AppUser, ctx.admin_user_id)
        assert full_user is not None

        # 创建一条含成本敏感列的报表定义（InventoryPosition.balanceValue）
        cost_report = _mint_report(
            session,
            ctx,
            source_entity="InventoryPosition",
            columns=[
                {"field": "internalSku", "aggregate": "none"},
                {"field": "balanceValue", "aggregate": "none"},
            ],
        )
        cost_run = _mint_report_run(
            session,
            ctx,
            report_id=cost_report.id,
            run_by=no_sensitive_user.id,
            contains_sensitive=True,
        )
        no_sens_id = no_sensitive_user.id
        cost_only_id = cost_only_user.id

    # A) 无 sku.cost:read + 无 supplier:write
    _set_principal(
        app, monkeypatch, Principal(user_id=no_sens_id, roles=frozenset({Role.FINANCE.value}))
    )
    bal_item = json_client.get("/api/v1/inventory/balances").json()["items"][0]
    assert bal_item.get("balanceValue") is None
    assert bal_item.get("movingAverageUnitCost") is None

    on_hand_item = json_client.get("/api/v1/inventory/on-hand").json()["items"][0]
    assert on_hand_item.get("balanceValue") is None
    assert on_hand_item.get("movingAverageUnitCost") is None

    ledger_item = json_client.get("/api/v1/inventory/stock-ledger").json()["items"][0]
    assert ledger_item.get("valueDelta") is None
    assert ledger_item.get("balanceValue") is None
    assert ledger_item.get("movingAverageUnitCost") is None

    doc_detail = json_client.get(f"/api/v1/inventory/docs/{ctx.inv_doc_id}").json()
    assert doc_detail["lines"][0].get("amount") is None

    summary = json_client.get("/api/v1/dashboard/summary?period=2026-11").json()
    assert summary.get("inventoryValue") is None

    # 含成本列报表创建/运行/导出均应返回 403 FIELD_FORBIDDEN
    rpt_create_denied = json_client.post(
        "/api/v1/reports",
        json={
            "name": "ForbiddenCostRpt",
            "sourceEntity": "InventoryPosition",
            "columns": [{"field": "balanceValue", "aggregate": "none"}],
        },
    )
    assert rpt_create_denied.status_code == 403
    assert rpt_create_denied.json()["code"] == "FIELD_FORBIDDEN"

    rpt_run_denied = json_client.post(f"/api/v1/reports/{cost_report.id}/run", json={})
    assert rpt_run_denied.status_code == 403
    assert rpt_run_denied.json()["code"] == "FIELD_FORBIDDEN"

    rpt_export_denied = json_client.get(f"/api/v1/reports/runs/{cost_run.id}/export")
    assert rpt_export_denied.status_code == 403
    assert rpt_export_denied.json()["code"] == "FIELD_FORBIDDEN"

    # 无 supplier:write 时 taxId / bankAccount 脱敏为掩码不回显明文
    sup_list_masked = json_client.get("/api/v1/procurement/suppliers").json()["items"][0]
    sup_detail_masked = json_client.get(f"/api/v1/procurement/suppliers/{ctx.supplier_id}").json()
    for sup_view in (sup_list_masked, sup_detail_masked):
        assert sup_view["taxId"].startswith("*") and "TAX9131" not in sup_view["taxId"]
        assert sup_view["bankAccount"].startswith("*") and "622202" not in sup_view["bankAccount"]

    # B) 有 sku.cost:read（accountant）：库存/工作台/成本报表放行，但供应商敏感字段仍脱敏
    _set_principal(
        app, monkeypatch, Principal(user_id=cost_only_id, roles=frozenset({"accountant"}))
    )
    bal_visible = json_client.get("/api/v1/inventory/balances").json()["items"][0]
    assert bal_visible["balanceValue"] is not None
    assert bal_visible["movingAverageUnitCost"] is not None

    ledger_visible = json_client.get("/api/v1/inventory/stock-ledger").json()["items"][0]
    assert ledger_visible["valueDelta"] is not None
    assert ledger_visible["balanceValue"] is not None

    doc_visible = json_client.get(f"/api/v1/inventory/docs/{ctx.inv_doc_id}").json()
    assert doc_visible["lines"][0]["amount"] is not None

    summary_visible = json_client.get("/api/v1/dashboard/summary?period=2026-11").json()
    assert summary_visible["inventoryValue"] is not None

    rpt_run_ok = json_client.post(f"/api/v1/reports/{cost_report.id}/run", json={})
    assert rpt_run_ok.status_code == 200
    cost_run_ok_id = rpt_run_ok.json()["runId"]
    assert json_client.get(f"/api/v1/reports/runs/{cost_run_ok_id}/export").status_code == 200

    sup_masked_acct = json_client.get(f"/api/v1/procurement/suppliers/{ctx.supplier_id}").json()
    assert sup_masked_acct["taxId"].startswith("*")
    assert sup_masked_acct["bankAccount"].startswith("*")

    # C) 具备 supplier:write（admin）：供应商 taxId / bankAccount 明文完整回显
    _set_principal(
        app, monkeypatch, Principal(user_id=ctx.admin_user_id, roles=frozenset({Role.ADMIN.value}))
    )
    sup_plain = json_client.get(f"/api/v1/procurement/suppliers/{ctx.supplier_id}").json()
    assert sup_plain["taxId"].startswith("TAX91310000")
    assert sup_plain["bankAccount"].startswith("6222021001122")
