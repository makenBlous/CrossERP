"""P2-02-dash 工作台 5 个只读接口契约、未实现维度拦截、范围先滤后计与字段脱敏测试."""

from __future__ import annotations

import calendar
from datetime import UTC, date, datetime, timedelta
from datetime import timezone as fixed_timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from crosserp.api.metadata import ENDPOINT_METADATA
from crosserp.api.routers.dash_views import (
    get_dashboard_calendar,
    get_dashboard_home,
    get_dashboard_periods,
    get_dashboard_summary,
    get_dashboard_todos,
)
from crosserp.db.repo.users import create_user
from crosserp.db.schema import (
    Approval,
    Carrier,
    IamDataScopeRule,
    IamPermissionOverride,
    IamRole,
    InventoryAlert,
    OrderException,
    PurchaseContract,
    PurchaseOrder,
    PurchaseOrderLine,
    SalesOrder,
    SalesOrderLine,
    Shipment,
    StockBalance,
    Store,
    Supplier,
    UserRole,
    UserStoreGrant,
    UserWarehouseGrant,
    Warehouse,
)
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.principal import ActorType, Principal, get_principal
from crosserp.web.app import create_app

_BEIJING_TZ = fixed_timezone(timedelta(hours=8), "Asia/Shanghai")


def _make_user(
    engine: Any,
    username: str,
    *,
    roles: tuple[str, ...] = (),
    permissions: tuple[str, ...] = (),
    store_ids: list[UUID] | None = None,
    warehouse_ids: list[UUID] | None = None,
) -> Principal:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        user = create_user(session, username=username, password="Dash-test-password-123")
        for role in roles:
            session.add(UserRole(user_id=user.id, role=role, granted_at=now))
        for permission in permissions:
            session.add(
                IamPermissionOverride(
                    user_id=user.id,
                    permission=permission,
                    effect="allow",
                    reason="dash api test",
                    data_scopes=[],
                    created_at=now,
                )
            )
        if store_ids is not None:
            for store_id in store_ids:
                session.add(
                    UserStoreGrant(
                        user_id=user.id,
                        store_id=store_id,
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        if warehouse_ids is not None:
            for wh_id in warehouse_ids:
                session.add(
                    UserWarehouseGrant(
                        user_id=user.id,
                        warehouse_id=wh_id,
                        granted_by=user.id,
                        granted_at=now,
                    )
                )
        return Principal(user_id=user.id, roles=frozenset(roles))


def _create_scoped_report_role(
    engine: Any,
    *,
    slug: str,
    with_cost_read: bool,
) -> None:
    now = datetime.now(UTC)
    perms: dict[str, str] = {"report:read": "allow"}
    if with_cost_read:
        perms["sku.cost:read"] = "allow"
    with Session(engine) as session, session.begin():
        role = IamRole(
            slug=slug,
            name=slug,
            parent_ids=[],
            permissions=perms,
            data_scopes=["ownedStores", "warehouse"],
            is_active=True,
            is_template=False,
            created_at=now,
            updated_at=now,
        )
        session.add(role)
        session.flush()
        session.add_all(
            [
                IamDataScopeRule(
                    name=f"{slug}-stores",
                    entity="*",
                    scope_type="ownedStores",
                    values=[],
                    role_id=role.id,
                    updated_at=now,
                ),
                IamDataScopeRule(
                    name=f"{slug}-warehouses",
                    entity="*",
                    scope_type="warehouse",
                    values=[],
                    role_id=role.id,
                    updated_at=now,
                ),
            ]
        )


def _assert_matches_schema(payload: dict[str, Any], schema_name: str, spec: dict[str, Any]) -> None:
    schema = spec["components"]["schemas"][schema_name]
    assert schema["additionalProperties"] is False
    allowed_keys = set(schema["properties"].keys())
    required_keys = set(schema["required"])
    assert required_keys <= set(payload.keys())
    assert set(payload.keys()) <= allowed_keys

    if "items" in payload and schema["properties"]["items"]["type"] == "array":
        item_schema = schema["properties"]["items"]["items"]
        assert item_schema["additionalProperties"] is False
        item_allowed = set(item_schema["properties"].keys())
        item_required = set(item_schema["required"])
        for item in payload["items"]:
            assert item_required <= set(item.keys())
            assert set(item.keys()) <= item_allowed

    if "inventoryValue" in payload:
        money_schema = spec["components"]["schemas"]["Money"]
        assert set(payload["inventoryValue"].keys()) == set(money_schema["properties"].keys())
        assert isinstance(payload["inventoryValue"]["amountMinor"], int)
        assert not isinstance(payload["inventoryValue"]["amountMinor"], bool)
        assert isinstance(payload["inventoryValue"]["currency"], str)


def _seed_dashboard_dataset(engine: Any, *, user_a_id: UUID, user_b_id: UUID) -> dict[str, Any]:
    now = datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as session, session.begin():
        store_a = Store(
            id=uuid4(), platform="amazon", marketplace="US", name="DashStoreA", currency="USD"
        )
        store_b = Store(
            id=uuid4(), platform="shopify", marketplace="UK", name="DashStoreB", currency="GBP"
        )
        session.add_all([store_a, store_b])

        wh1 = Warehouse(
            id=uuid4(),
            name="深圳一号仓",
            kind="domestic",
            country="CN",
            owner=None,
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        wh2 = Warehouse(
            id=uuid4(),
            name="美西二号仓",
            kind="overseas",
            country="US",
            owner=None,
            status="active",
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([wh1, wh2])
        session.flush()

        # 结存: wh1 可售 10 件 100.0000 元; wh1 不可售 5 件 50.0000 元(排除);
        # wh2 可售 20 件 200.0000 元; transit 仓可售 30 件 300.0000 元(排除)
        session.add_all(
            [
                StockBalance(
                    id=uuid4(),
                    warehouse_id=wh1.id,
                    internal_sku="SKU-WH1-OK",
                    batch_id=None,
                    batch_key="",
                    on_hand=10,
                    reserved=2,
                    balance_amount_minor=Decimal("100.0000"),
                    currency="CNY",
                    moving_avg_unit_cost="10.0000",
                    is_sellable=True,
                    version=1,
                    updated_at=now,
                ),
                StockBalance(
                    id=uuid4(),
                    warehouse_id=wh1.id,
                    internal_sku="SKU-WH1-DMG",
                    batch_id=None,
                    batch_key="dmg",
                    on_hand=5,
                    reserved=0,
                    balance_amount_minor=Decimal("50.0000"),
                    currency="CNY",
                    moving_avg_unit_cost="10.0000",
                    is_sellable=False,
                    version=1,
                    updated_at=now,
                ),
                StockBalance(
                    id=uuid4(),
                    warehouse_id=wh2.id,
                    internal_sku="SKU-WH2-OK",
                    batch_id=None,
                    batch_key="",
                    on_hand=20,
                    reserved=0,
                    balance_amount_minor=Decimal("200.0000"),
                    currency="CNY",
                    moving_avg_unit_cost="10.0000",
                    is_sellable=True,
                    version=1,
                    updated_at=now,
                ),
                StockBalance(
                    id=uuid4(),
                    warehouse_id=TRANSIT_WAREHOUSE_ID,
                    internal_sku="SKU-TRANSIT",
                    batch_id=None,
                    batch_key="",
                    on_hand=30,
                    reserved=0,
                    balance_amount_minor=Decimal("300.0000"),
                    currency="CNY",
                    moving_avg_unit_cost="10.0000",
                    is_sellable=True,
                    version=1,
                    updated_at=now,
                ),
            ]
        )

        # 供应商 + 采购合同 (仅 active 进日历)
        supplier = Supplier(
            id=uuid4(),
            name="Dash供应商",
            currency="CNY",
            status="active",
            aliases_json=[],
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(supplier)
        session.flush()

        contract_active = PurchaseContract(
            id=uuid4(),
            supplier_id=supplier.id,
            title="2026年度框架合同",
            status="active",
            valid_from=date(2026, 1, 1),
            valid_to=date(2026, 12, 31),
            file_id=None,
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        contract_draft = PurchaseContract(
            id=uuid4(),
            supplier_id=supplier.id,
            title="草稿合同",
            status="draft",
            valid_from=date(2026, 1, 1),
            valid_to=date(2026, 11, 30),
            file_id=None,
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        contract_expired = PurchaseContract(
            id=uuid4(),
            supplier_id=supplier.id,
            title="过期合同",
            status="expired",
            valid_from=date(2025, 1, 1),
            valid_to=date(2025, 12, 31),
            file_id=None,
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([contract_active, contract_draft, contract_expired])

        # 采购单: wh1 approved (qty=12, received=4 => 8);
        # wh1 partially_received (qty=5, received=6 => max(0)=0);
        # wh1 draft (排除); wh2 approved (qty=15, received=0 => 15)
        po_wh1_app = PurchaseOrder(
            id=uuid4(),
            supplier_id=supplier.id,
            warehouse_id=wh1.id,
            currency="CNY",
            fx_rate=None,
            status="approved",
            total_amount=Decimal("120.0000"),
            base_total_amount=Decimal("120.0000"),
            origin="human",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        po_wh1_part = PurchaseOrder(
            id=uuid4(),
            supplier_id=supplier.id,
            warehouse_id=wh1.id,
            currency="CNY",
            fx_rate=None,
            status="partially_received",
            total_amount=Decimal("50.0000"),
            base_total_amount=Decimal("50.0000"),
            origin="human",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        po_wh1_draft = PurchaseOrder(
            id=uuid4(),
            supplier_id=supplier.id,
            warehouse_id=wh1.id,
            currency="CNY",
            fx_rate=None,
            status="draft",
            total_amount=Decimal("99.0000"),
            base_total_amount=Decimal("99.0000"),
            origin="human",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        po_wh2_app = PurchaseOrder(
            id=uuid4(),
            supplier_id=supplier.id,
            warehouse_id=wh2.id,
            currency="CNY",
            fx_rate=None,
            status="approved",
            total_amount=Decimal("150.0000"),
            base_total_amount=Decimal("150.0000"),
            origin="human",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([po_wh1_app, po_wh1_part, po_wh1_draft, po_wh2_app])
        session.flush()
        session.add_all(
            [
                PurchaseOrderLine(
                    id=uuid4(),
                    po_id=po_wh1_app.id,
                    line_no=1,
                    internal_sku="SKU-WH1-OK",
                    qty=12,
                    received_qty=4,
                    returned_qty=0,
                    unit_price="10.0000",
                    expected_at=now + timedelta(days=5),
                    line_amount=Decimal("120.0000"),
                    base_line_amount=Decimal("120.0000"),
                ),
                PurchaseOrderLine(
                    id=uuid4(),
                    po_id=po_wh1_part.id,
                    line_no=1,
                    internal_sku="SKU-WH1-OK",
                    qty=5,
                    received_qty=6,
                    returned_qty=0,
                    unit_price="10.0000",
                    expected_at=now + timedelta(days=5),
                    line_amount=Decimal("50.0000"),
                    base_line_amount=Decimal("50.0000"),
                ),
                PurchaseOrderLine(
                    id=uuid4(),
                    po_id=po_wh1_draft.id,
                    line_no=1,
                    internal_sku="SKU-WH1-OK",
                    qty=9,
                    received_qty=0,
                    returned_qty=0,
                    unit_price="11.0000",
                    expected_at=now + timedelta(days=5),
                    line_amount=Decimal("99.0000"),
                    base_line_amount=Decimal("99.0000"),
                ),
                PurchaseOrderLine(
                    id=uuid4(),
                    po_id=po_wh2_app.id,
                    line_no=1,
                    internal_sku="SKU-WH2-OK",
                    qty=15,
                    received_qty=0,
                    returned_qty=0,
                    unit_price="10.0000",
                    expected_at=now + timedelta(days=5),
                    line_amount=Decimal("150.0000"),
                    base_line_amount=Decimal("150.0000"),
                ),
            ]
        )

        # 销售订单: 精准检验北京自然月 2026-04 跨 UTC 边界
        # 2026-03-31 15:59:59Z => 北京 2026-03-31 23:59:59 (归入 2026-03)
        so_mar = SalesOrder(
            id=uuid4(),
            store_id=store_a.id,
            order_no="ORD-MAR",
            ordered_at=datetime(2026, 3, 31, 15, 59, 59, tzinfo=UTC),
            status="shipped",
            fulfillment="Merchant",
            warehouse_id=wh1.id,
            shipped_at=datetime(2026, 3, 31, 15, 59, 59, tzinfo=UTC),
            currency="USD",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        # 2026-03-31 16:30:00Z => 北京 2026-04-01 00:30:00 (归入 2026-04, shipped qty=7)
        so_apr_ship = SalesOrder(
            id=uuid4(),
            store_id=store_a.id,
            order_no="ORD-APR-SHIP",
            ordered_at=datetime(2026, 3, 31, 16, 30, 0, tzinfo=UTC),
            status="shipped",
            fulfillment="Merchant",
            warehouse_id=wh1.id,
            shipped_at=datetime(2026, 3, 31, 16, 30, 0, tzinfo=UTC),
            currency="USD",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        # 北京 2026-04-30 23:30:00 => pending (计入 2026-04 orderCount, 不计 shippedQty)
        so_apr_pend = SalesOrder(
            id=uuid4(),
            store_id=store_a.id,
            order_no="ORD-APR-PEND",
            ordered_at=datetime(2026, 4, 30, 15, 30, 0, tzinfo=UTC),
            status="pending",
            fulfillment="Merchant",
            warehouse_id=wh2.id,
            shipped_at=None,
            currency="USD",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        # 2026-04-30 16:00:00Z => 北京 2026-05-01 00:00:00 (归入 2026-05)
        so_may = SalesOrder(
            id=uuid4(),
            store_id=store_a.id,
            order_no="ORD-MAY",
            ordered_at=datetime(2026, 4, 30, 16, 0, 0, tzinfo=UTC),
            status="partially_refunded",
            fulfillment="Merchant",
            warehouse_id=None,
            shipped_at=datetime(2026, 4, 30, 16, 0, 0, tzinfo=UTC),
            currency="USD",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        # store_b 在 2026-04 内 closed (qty=11)
        so_b_apr = SalesOrder(
            id=uuid4(),
            store_id=store_b.id,
            order_no="ORD-B-APR",
            ordered_at=datetime(2026, 4, 10, 10, 0, 0, tzinfo=UTC),
            status="closed",
            fulfillment="Merchant",
            warehouse_id=wh1.id,
            shipped_at=datetime(2026, 4, 10, 12, 0, 0, tzinfo=UTC),
            currency="GBP",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([so_mar, so_apr_ship, so_apr_pend, so_may, so_b_apr])
        session.flush()
        session.add_all(
            [
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so_mar.id,
                    line_no=1,
                    internal_sku="SKU-WH1-OK",
                    title="Mar",
                    qty=3,
                    unit_price_amount=Decimal("10.0000"),
                    currency="USD",
                ),
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so_apr_ship.id,
                    line_no=1,
                    internal_sku="SKU-WH1-OK",
                    title="AprShip",
                    qty=7,
                    unit_price_amount=Decimal("10.0000"),
                    currency="USD",
                ),
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so_apr_pend.id,
                    line_no=1,
                    internal_sku="SKU-WH2-OK",
                    title="AprPend",
                    qty=9,
                    unit_price_amount=Decimal("10.0000"),
                    currency="USD",
                ),
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so_may.id,
                    line_no=1,
                    internal_sku="SKU-WH1-OK",
                    title="May",
                    qty=4,
                    unit_price_amount=Decimal("10.0000"),
                    currency="USD",
                ),
                SalesOrderLine(
                    id=uuid4(),
                    order_id=so_b_apr.id,
                    line_no=1,
                    internal_sku="SKU-WH1-OK",
                    title="StoreB",
                    qty=11,
                    unit_price_amount=Decimal("10.0000"),
                    currency="GBP",
                ),
            ]
        )

        # 订单异常: open + store_a + wh1(进); open + store_a + wh2(wh1用户不进);
        # open + store_a + None(进); resolved(排除); open + store_b + wh1(store_a用户不进)
        exc_a_wh1 = OrderException(
            id=uuid4(),
            order_id=so_apr_ship.id,
            store_id=store_a.id,
            warehouse_id=wh1.id,
            kind="delay",
            status="open",
            tags_json=[],
            version=1,
            created_at=datetime(2026, 4, 2, 1, 0, tzinfo=UTC),
            updated_at=now,
        )
        exc_a_wh2 = OrderException(
            id=uuid4(),
            order_id=so_apr_pend.id,
            store_id=store_a.id,
            warehouse_id=wh2.id,
            kind="lost",
            status="open",
            tags_json=[],
            version=1,
            created_at=datetime(2026, 4, 3, 1, 0, tzinfo=UTC),
            updated_at=now,
        )
        exc_a_none = OrderException(
            id=uuid4(),
            order_id=so_may.id,
            store_id=store_a.id,
            warehouse_id=None,
            kind="address",
            status="open",
            tags_json=[],
            version=1,
            created_at=datetime(2026, 4, 4, 1, 0, tzinfo=UTC),
            updated_at=now,
        )
        exc_a_resolved = OrderException(
            id=uuid4(),
            order_id=so_apr_ship.id,
            store_id=store_a.id,
            warehouse_id=wh1.id,
            kind="delay",
            status="resolved",
            tags_json=[],
            version=1,
            created_at=datetime(2026, 4, 5, 1, 0, tzinfo=UTC),
            updated_at=now,
        )
        exc_b_wh1 = OrderException(
            id=uuid4(),
            order_id=so_b_apr.id,
            store_id=store_b.id,
            warehouse_id=wh1.id,
            kind="delay",
            status="open",
            tags_json=[],
            version=1,
            created_at=datetime(2026, 4, 6, 1, 0, tzinfo=UTC),
            updated_at=now,
        )
        session.add_all([exc_a_wh1, exc_a_wh2, exc_a_none, exc_a_resolved, exc_b_wh1])

        # 库存预警
        alert_wh1_open = InventoryAlert(
            id=uuid4(),
            warehouse_id=wh1.id,
            internal_sku="SKU-WH1-OK",
            batch_id=None,
            batch_key="",
            kind="below_safety",
            status="open",
            current_qty=10,
            threshold_qty=20,
            expires_at=None,
            version=1,
            created_at=datetime(2026, 4, 7, 1, 0, tzinfo=UTC),
            updated_at=now,
        )
        alert_wh1_acked = InventoryAlert(
            id=uuid4(),
            warehouse_id=wh1.id,
            internal_sku="SKU-WH1-OK",
            batch_id=None,
            batch_key="",
            kind="overstock",
            status="acked",
            current_qty=100,
            threshold_qty=30,
            expires_at=None,
            version=1,
            created_at=datetime(2026, 4, 8, 1, 0, tzinfo=UTC),
            updated_at=now,
        )
        alert_wh2_open = InventoryAlert(
            id=uuid4(),
            warehouse_id=wh2.id,
            internal_sku="SKU-WH2-OK",
            batch_id=None,
            batch_key="",
            kind="below_safety",
            status="open",
            current_qty=20,
            threshold_qty=50,
            expires_at=None,
            version=1,
            created_at=datetime(2026, 4, 9, 1, 0, tzinfo=UTC),
            updated_at=now,
        )
        session.add_all([alert_wh1_open, alert_wh1_acked, alert_wh2_open])

        # 物流运单
        carrier = Carrier(
            id=uuid4(),
            name="DashCarrier",
            status="active",
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(carrier)
        session.flush()

        ship_wh1_transit = Shipment(
            id=uuid4(),
            carrier_id=carrier.id,
            origin_warehouse_id=wh1.id,
            destination_warehouse_id=wh1.id,
            status="in_transit",
            eta=date(2026, 12, 5),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        ship_cross_transit = Shipment(
            id=uuid4(),
            carrier_id=carrier.id,
            origin_warehouse_id=wh1.id,
            destination_warehouse_id=wh2.id,
            status="in_transit",
            eta=date(2026, 12, 6),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        ship_wh1_planned = Shipment(
            id=uuid4(),
            carrier_id=carrier.id,
            origin_warehouse_id=wh1.id,
            destination_warehouse_id=wh1.id,
            status="planned",
            eta=date(2026, 12, 7),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        ship_wh1_arrived = Shipment(
            id=uuid4(),
            carrier_id=carrier.id,
            origin_warehouse_id=wh1.id,
            destination_warehouse_id=wh1.id,
            status="arrived",
            eta=date(2026, 12, 8),
            provenance_json={},
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add_all([ship_wh1_transit, ship_cross_transit, ship_wh1_planned, ship_wh1_arrived])

        # 审批单: user_a 待审; user_a awaiting_initiator(on_behalf_of=user_a);
        # user_b 待审; user_b awaiting_initiator; user_a 已批准
        appr_a_pending = Approval(
            id=uuid4(),
            target_type="PurchaseOrder",
            target_id=str(po_wh1_app.id),
            state="pending",
            requested_by=str(user_b_id),
            requested_at=datetime(2026, 4, 1, 1, 0, tzinfo=UTC),
            actor_type="human",
            approver_ids=[str(user_a_id)],
            current_step=0,
        )
        appr_a_init = Approval(
            id=uuid4(),
            target_type="PurchaseOrder",
            target_id=str(po_wh1_part.id),
            state="awaiting_initiator",
            requested_by=str(user_a_id),
            requested_at=datetime(2026, 4, 10, 1, 0, tzinfo=UTC),
            actor_type="agent",
            on_behalf_of=user_a_id,
            approver_ids=[],
            current_step=0,
        )
        appr_b_pending = Approval(
            id=uuid4(),
            target_type="PurchaseOrder",
            target_id=str(po_wh2_app.id),
            state="pending",
            requested_by=str(user_a_id),
            requested_at=datetime(2026, 4, 11, 1, 0, tzinfo=UTC),
            actor_type="human",
            approver_ids=[str(user_b_id)],
            current_step=0,
        )
        appr_b_init = Approval(
            id=uuid4(),
            target_type="PurchaseOrder",
            target_id=str(po_wh2_app.id),
            state="awaiting_initiator",
            requested_by=str(user_b_id),
            requested_at=datetime(2026, 4, 12, 1, 0, tzinfo=UTC),
            actor_type="agent",
            on_behalf_of=user_b_id,
            approver_ids=[],
            current_step=0,
        )
        appr_a_done = Approval(
            id=uuid4(),
            target_type="PurchaseOrder",
            target_id=str(po_wh1_app.id),
            state="approved",
            requested_by=str(user_b_id),
            requested_at=datetime(2026, 4, 13, 1, 0, tzinfo=UTC),
            actor_type="human",
            approver_ids=[str(user_a_id)],
            current_step=0,
        )
        session.add_all([appr_a_pending, appr_a_init, appr_b_pending, appr_b_init, appr_a_done])

    return {
        "store_a": store_a.id,
        "store_b": store_b.id,
        "wh1": wh1.id,
        "wh2": wh2.id,
        "contract_active": contract_active.id,
        "contract_draft": contract_draft.id,
        "contract_expired": contract_expired.id,
        "exc_a_wh1": exc_a_wh1.id,
        "exc_a_wh2": exc_a_wh2.id,
        "exc_a_none": exc_a_none.id,
        "exc_b_wh1": exc_b_wh1.id,
        "alert_wh1_open": alert_wh1_open.id,
        "alert_wh2_open": alert_wh2_open.id,
        "ship_wh1_transit": ship_wh1_transit.id,
        "ship_cross_transit": ship_cross_transit.id,
        "ship_wh1_planned": ship_wh1_planned.id,
        "ship_wh1_arrived": ship_wh1_arrived.id,
        "appr_a_pending": appr_a_pending.id,
        "appr_a_init": appr_a_init.id,
        "appr_b_pending": appr_b_pending.id,
        "appr_b_init": appr_b_init.id,
    }


def test_dashboard_openapi_contract_auth_and_validation(api_database: str) -> None:
    app = create_app(api_database)
    try:
        spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
        draft_paths = spec["paths"]
        generated = app.openapi()["paths"]

        expected = [
            ("/api/v1/dashboard/home", get_dashboard_home, "DashboardView.read_home"),
            ("/api/v1/dashboard/summary", get_dashboard_summary, "DashboardView.read_summary"),
            ("/api/v1/dashboard/periods", get_dashboard_periods, "DashboardView.read_periods"),
            ("/api/v1/dashboard/todos", get_dashboard_todos, "DashboardView.read_todos"),
            ("/api/v1/dashboard/calendar", get_dashboard_calendar, "DashboardView.read_calendar"),
        ]
        for path, endpoint, action in expected:
            meta = ENDPOINT_METADATA[endpoint]
            assert (
                meta.entity,
                meta.action,
                meta.permission,
                meta.risk_tier,
                meta.idempotency,
            ) == (
                "DashboardView",
                action,
                "report:read",
                "none",
                "none",
            )
            actual_x = generated[path]["get"]["x-crosserp"]
            draft_x = draft_paths[path]["get"]["x-crosserp"]
            for key in ("permission", "riskTier", "entity", "action"):
                assert actual_x[key] == draft_x[key]

        client = TestClient(app)
        # 401 未登录
        for url in (
            "/api/v1/dashboard/home",
            "/api/v1/dashboard/summary?period=2026-04",
            "/api/v1/dashboard/summary",
            "/api/v1/dashboard/periods",
            "/api/v1/dashboard/todos",
            "/api/v1/dashboard/calendar",
        ):
            assert client.get(url).status_code == 401

        # 无 report:read 权限 -> 404
        no_perm = _make_user(
            app.state.database_engine,
            "dash-no-report",
            roles=("warehouse_logistics",),
        )
        app.dependency_overrides[get_principal] = lambda: no_perm
        for url in (
            "/api/v1/dashboard/home",
            "/api/v1/dashboard/summary?period=2026-04",
            "/api/v1/dashboard/periods",
            "/api/v1/dashboard/todos",
            "/api/v1/dashboard/calendar",
        ):
            assert client.get(url).status_code == 404

        # summary 缺 period 或格式错误 -> 422
        accountant = _make_user(
            app.state.database_engine,
            "dash-accountant-val",
            roles=("accountant",),
        )
        app.dependency_overrides[get_principal] = lambda: accountant
        for bad_url in (
            "/api/v1/dashboard/summary",
            "/api/v1/dashboard/summary?period=",
            "/api/v1/dashboard/summary?period=2026-00",
            "/api/v1/dashboard/summary?period=2026-13",
            "/api/v1/dashboard/summary?period=202604",
            "/api/v1/dashboard/summary?period=invalid",
        ):
            assert client.get(bad_url).status_code == 422
    finally:
        app.dependency_overrides.clear()
        app.state.database_engine.dispose()


def test_dashboard_unimplemented_scope_dimension_403(api_database: str) -> None:
    app = create_app(api_database)
    try:
        client = TestClient(app)
        purchaser = _make_user(
            app.state.database_engine,
            "dash-purchaser",
            roles=("purchaser",),
        )
        ops_mgr = _make_user(
            app.state.database_engine,
            "dash-ops-mgr",
            roles=("operations_manager",),
        )
        for user in (purchaser, ops_mgr):
            app.dependency_overrides[get_principal] = lambda u=user: u
            for url in (
                "/api/v1/dashboard/home",
                "/api/v1/dashboard/summary?period=2026-04",
                "/api/v1/dashboard/periods",
                "/api/v1/dashboard/todos",
                "/api/v1/dashboard/calendar",
            ):
                resp = client.get(url)
                assert resp.status_code == 403, (url, resp.text)
                assert resp.json()["details"]["rule"] == "SCOPE_DIMENSION_UNIMPLEMENTED"
    finally:
        app.dependency_overrides.clear()
        app.state.database_engine.dispose()


def test_dashboard_scope_filtering_beijing_month_cost_and_todos_calendar(api_database: str) -> None:
    app = create_app(api_database)
    try:
        engine = app.state.database_engine
        spec = yaml.safe_load(Path("docs/design/08/openapi-draft.yaml").read_text(encoding="utf-8"))
        _create_scoped_report_role(engine, slug="dash_scoped_with_cost", with_cost_read=True)
        _create_scoped_report_role(engine, slug="dash_scoped_no_cost", with_cost_read=False)

        accountant = _make_user(engine, "dash-acc", roles=("accountant",))
        other_user = _make_user(engine, "dash-other", roles=("accountant",))
        seeded = _seed_dashboard_dataset(
            engine,
            user_a_id=accountant.user_id,  # type: ignore[arg-type]
            user_b_id=other_user.user_id,  # type: ignore[arg-type]
        )

        # 限定 store_a + wh1 用户 (有/无 sku.cost:read)
        scoped_cost_user = _make_user(
            engine,
            "dash-scoped-cost",
            roles=("dash_scoped_with_cost",),
            store_ids=[seeded["store_a"]],
            warehouse_ids=[seeded["wh1"]],
        )
        scoped_nocost_user = _make_user(
            engine,
            "dash-scoped-nocost",
            roles=("dash_scoped_no_cost",),
            store_ids=[seeded["store_a"]],
            warehouse_ids=[seeded["wh1"]],
        )
        empty_scope_user = _make_user(
            engine,
            "dash-empty-scope",
            roles=("dash_scoped_with_cost",),
            store_ids=[],
            warehouse_ids=[],
        )

        # 把审批也分给 scoped_cost_user 一条便于验证范围内的审批归属
        assert scoped_cost_user.user_id is not None
        assert scoped_nocost_user.user_id is not None
        with Session(engine) as session, session.begin():
            appr_sc_pending = Approval(
                id=uuid4(),
                target_type="PurchaseOrder",
                target_id=str(uuid4()),
                state="pending",
                requested_by=str(other_user.user_id),
                requested_at=datetime(2026, 4, 15, 1, 0, tzinfo=UTC),
                actor_type="human",
                approver_ids=[str(scoped_cost_user.user_id)],
                current_step=0,
            )
            appr_sc_init = Approval(
                id=uuid4(),
                target_type="PurchaseOrder",
                target_id=str(uuid4()),
                state="awaiting_initiator",
                requested_by=str(scoped_cost_user.user_id),
                requested_at=datetime(2026, 4, 16, 1, 0, tzinfo=UTC),
                actor_type="agent",
                on_behalf_of=scoped_cost_user.user_id,
                approver_ids=[],
                current_step=0,
            )
            session.add_all([appr_sc_pending, appr_sc_init])
            appr_sc_pending_id = appr_sc_pending.id
            appr_sc_init_id = appr_sc_init.id

        client = TestClient(app)

        # 1. scoped_cost_user (store_a + wh1, 有 sku.cost:read)
        app.dependency_overrides[get_principal] = lambda: scoped_cost_user
        home_sc = client.get("/api/v1/dashboard/home")
        assert home_sc.status_code == 200
        home_sc_body = home_sc.json()
        _assert_matches_schema(home_sc_body, "DashboardHome", spec)
        # 待办: 2 approvals + 2 order_exception (wh1 + None) + 1 alert (wh1 open) = 5
        assert home_sc_body == {
            "todoCount": 5,
            "alertCount": 1,
            "shipmentInTransitCount": 1,  # 仅 ship_wh1_transit; ship_cross_transit 含 wh2 被排除
            "inventoryValue": {
                "amountMinor": 1000000,
                "currency": "CNY",
            },  # 仅 wh1 is_sellable=True
        }

        summary_sc = client.get("/api/v1/dashboard/summary?period=2026-04")
        assert summary_sc.status_code == 200
        summary_sc_body = summary_sc.json()
        _assert_matches_schema(summary_sc_body, "DashboardSummary", spec)
        # 2026-04 北京月: store_a 下单 2 笔, 已发 7 件; wh1 PO open=8; wh1 可售 10
        assert summary_sc_body == {
            "period": "2026-04",
            "orderCount": 2,
            "shippedQty": 7,
            "purchaseOpenQty": 8,
            "onHandQty": 10,
            "inventoryValue": {"amountMinor": 1000000, "currency": "CNY"},
        }

        # todos 与 home.todoCount 一致, 审批严格归属
        todos_sc = client.get("/api/v1/dashboard/todos?page=1&pageSize=20")
        assert todos_sc.status_code == 200
        todos_sc_body = todos_sc.json()
        _assert_matches_schema(todos_sc_body, "DashboardTodoPage", spec)
        assert todos_sc_body["total"] == 5
        returned_todo_ids = {item["id"] for item in todos_sc_body["items"]}
        assert returned_todo_ids == {
            str(appr_sc_pending_id),
            str(appr_sc_init_id),
            str(seeded["exc_a_wh1"]),
            str(seeded["exc_a_none"]),
            str(seeded["alert_wh1_open"]),
        }
        assert str(seeded["appr_b_pending"]) not in returned_todo_ids
        assert str(seeded["appr_b_init"]) not in returned_todo_ids
        assert str(seeded["exc_a_wh2"]) not in returned_todo_ids
        assert str(seeded["exc_b_wh1"]) not in returned_todo_ids
        assert str(seeded["alert_wh2_open"]) not in returned_todo_ids

        # 2. scoped_nocost_user (无 sku.cost:read): 严禁包含 inventoryValue 键
        app.dependency_overrides[get_principal] = lambda: scoped_nocost_user
        home_nc = client.get("/api/v1/dashboard/home")
        assert home_nc.status_code == 200
        home_nc_body = home_nc.json()
        _assert_matches_schema(home_nc_body, "DashboardHome", spec)
        assert "inventoryValue" not in home_nc_body
        assert home_nc_body["alertCount"] == 1
        assert home_nc_body["shipmentInTransitCount"] == 1

        summary_nc = client.get("/api/v1/dashboard/summary?period=2026-04")
        assert summary_nc.status_code == 200
        summary_nc_body = summary_nc.json()
        _assert_matches_schema(summary_nc_body, "DashboardSummary", spec)
        assert "inventoryValue" not in summary_nc_body
        assert summary_nc_body["orderCount"] == 2
        assert summary_nc_body["shippedQty"] == 7

        # 3. AI 委托收窄掉 sku.cost:read 时也不返回 inventoryValue
        narrowed_agent = Principal(
            user_id=accountant.user_id,
            roles=frozenset({"accountant"}),
            actor_type=ActorType.AGENT,
            agent_id="dash-agent",
            on_behalf_of=accountant.user_id,
            channel="mcp",
            represented_permissions=frozenset({"report:read"}),
        )
        app.dependency_overrides[get_principal] = lambda: narrowed_agent
        agent_home = client.get("/api/v1/dashboard/home").json()
        agent_summary = client.get("/api/v1/dashboard/summary?period=2026-04").json()
        assert "inventoryValue" not in agent_home
        assert "inventoryValue" not in agent_summary

        # 4. 全范围 accountant: 含 store_a + store_b 与 wh1 + wh2 (仍排除 transit 与不可售)
        app.dependency_overrides[get_principal] = lambda: accountant
        home_all = client.get("/api/v1/dashboard/home").json()
        _assert_matches_schema(home_all, "DashboardHome", spec)
        assert home_all["alertCount"] == 2
        assert home_all["shipmentInTransitCount"] == 2
        assert home_all["inventoryValue"] == {"amountMinor": 3000000, "currency": "CNY"}

        summary_all = client.get("/api/v1/dashboard/summary?period=2026-04").json()
        _assert_matches_schema(summary_all, "DashboardSummary", spec)
        assert summary_all["orderCount"] == 3
        assert summary_all["shippedQty"] == 18  # 7 + 11
        assert summary_all["purchaseOpenQty"] == 23  # 8 + 15
        assert summary_all["onHandQty"] == 30  # 10 + 20
        assert summary_all["inventoryValue"] == {"amountMinor": 3000000, "currency": "CNY"}

        # 跨边界 2026-03 与 2026-05
        summary_mar = client.get("/api/v1/dashboard/summary?period=2026-03").json()
        assert summary_mar["orderCount"] == 1
        assert summary_mar["shippedQty"] == 3
        summary_may = client.get("/api/v1/dashboard/summary?period=2026-05").json()
        assert summary_may["orderCount"] == 1
        assert summary_may["shippedQty"] == 4

        # 5. periods 只含当前北京自然月 open
        periods_resp = client.get("/api/v1/dashboard/periods")
        assert periods_resp.status_code == 200
        periods_body = periods_resp.json()
        _assert_matches_schema(periods_body, "DashboardPeriods", spec)
        bj_now = datetime.now(UTC).astimezone(_BEIJING_TZ)
        expected_period = f"{bj_now.year:04d}-{bj_now.month:02d}"
        assert periods_body == {"items": [{"period": expected_period, "status": "open"}]}

        # 6. calendar 含 period_close + active contract_end + scoped shipment_eta, 支持 q/sort/分页
        cal_all = client.get("/api/v1/dashboard/calendar?page=1&pageSize=20&sort=at")
        assert cal_all.status_code == 200
        cal_body = cal_all.json()
        _assert_matches_schema(cal_body, "DashboardCalendarPage", spec)
        last_day = calendar.monthrange(bj_now.year, bj_now.month)[1]
        expected_close = date(bj_now.year, bj_now.month, last_day).isoformat()
        cal_refs = {(item["kind"], item["refId"]) for item in cal_body["items"]}
        assert ("period_close", expected_period) in cal_refs
        assert ("contract_end", str(seeded["contract_active"])) in cal_refs
        assert ("contract_end", str(seeded["contract_draft"])) not in cal_refs
        assert ("contract_end", str(seeded["contract_expired"])) not in cal_refs
        assert ("shipment_eta", str(seeded["ship_wh1_transit"])) in cal_refs
        assert ("shipment_eta", str(seeded["ship_cross_transit"])) in cal_refs
        assert ("shipment_eta", str(seeded["ship_wh1_planned"])) in cal_refs
        assert ("shipment_eta", str(seeded["ship_wh1_arrived"])) not in cal_refs
        period_close_item = next(
            item for item in cal_body["items"] if item["kind"] == "period_close"
        )
        assert period_close_item["at"] == expected_close

        # calendar q/sort/分页与非法 sort 422
        cal_q = client.get("/api/v1/dashboard/calendar?q=contract_end")
        assert cal_q.status_code == 200
        assert all(item["kind"] == "contract_end" for item in cal_q.json()["items"])
        cal_page = client.get("/api/v1/dashboard/calendar?page=2&pageSize=2&sort=-at")
        assert cal_page.status_code == 200
        assert cal_page.json()["page"] == 2
        assert cal_page.json()["pageSize"] == 2
        assert len(cal_page.json()["items"]) <= 2
        assert client.get("/api/v1/dashboard/calendar?sort=badField").status_code == 422

        # todos q/sort/分页与非法 sort 422
        todos_q = client.get("/api/v1/dashboard/todos?q=inventory_alert&sort=kind")
        assert todos_q.status_code == 200
        assert todos_q.json()["total"] == 2
        assert all(item["kind"] == "inventory_alert" for item in todos_q.json()["items"])
        todos_page = client.get("/api/v1/dashboard/todos?page=1&pageSize=2&sort=-dueAt")
        assert todos_page.status_code == 200
        assert len(todos_page.json()["items"]) == 2
        due_list = [item["dueAt"] for item in todos_page.json()["items"]]
        assert due_list == sorted(due_list, reverse=True)
        assert client.get("/api/v1/dashboard/todos?sort=-unknown").status_code == 422

        # 7. 空范围用户: 计数全 0 / todos 空列表 / calendar 无运单
        app.dependency_overrides[get_principal] = lambda: empty_scope_user
        home_empty = client.get("/api/v1/dashboard/home").json()
        assert home_empty == {
            "todoCount": 0,
            "alertCount": 0,
            "shipmentInTransitCount": 0,
            "inventoryValue": {"amountMinor": 0, "currency": "CNY"},
        }
        summary_empty = client.get("/api/v1/dashboard/summary?period=2026-04").json()
        assert summary_empty == {
            "period": "2026-04",
            "orderCount": 0,
            "shippedQty": 0,
            "purchaseOpenQty": 0,
            "onHandQty": 0,
            "inventoryValue": {"amountMinor": 0, "currency": "CNY"},
        }
        todos_empty = client.get("/api/v1/dashboard/todos").json()
        assert todos_empty == {"items": [], "page": 1, "pageSize": 20, "total": 0}
        cal_empty = client.get("/api/v1/dashboard/calendar").json()
        assert not any(item["kind"] == "shipment_eta" for item in cal_empty["items"])
    finally:
        app.dependency_overrides.clear()
        app.state.database_engine.dispose()
