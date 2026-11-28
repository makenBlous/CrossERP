"""工作台首页汇总、期间指标、待办与经营日历只读聚合服务."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from datetime import timezone as fixed_timezone
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    Approval,
    InventoryAlert,
    OrderException,
    PurchaseContract,
    PurchaseOrder,
    PurchaseOrderLine,
    SalesOrder,
    SalesOrderLine,
    Shipment,
    StockBalance,
    Warehouse,
)
from crosserp.iam.scope import (
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_store_scope,
    apply_warehouse_scope,
)
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_SHIPPED_ORDER_STATUSES = ("shipped", "partially_refunded", "closed")
_OPEN_PO_STATUSES = ("approved", "partially_received")
_ACTIVE_SHIPMENT_STATUSES = ("planned", "in_transit")
_COST_FIELD_PERMISSIONS: dict[str, str] = {"inventoryValue": "sku.cost:read"}
_TODO_SORT_FIELDS = frozenset({"kind", "id", "dueAt"})
_CALENDAR_SORT_FIELDS = frozenset({"kind", "at", "refId"})


def _beijing_timezone() -> tzinfo:
    """返回北京时间(Asia/Shanghai); 无 IANA tzdata 时回退固定 UTC+8."""
    try:
        return ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return fixed_timezone(timedelta(hours=8), "Asia/Shanghai")


_BEIJING_TZ = _beijing_timezone()


@dataclass(frozen=True, slots=True)
class _TodoEntry:
    kind: str
    id: str
    due_at: datetime
    search_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "id": self.id,
            "dueAt": self.due_at.astimezone(UTC).isoformat(),
        }


@dataclass(frozen=True, slots=True)
class _CalendarEntry:
    kind: str
    at: date
    ref_id: str
    search_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "at": self.at.isoformat(),
            "refId": self.ref_id,
        }


def _require_effective_user_id(principal: Principal) -> UUID:
    user_id = principal.effective_user_id
    if user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    return user_id


def _check_dashboard_scopes(
    principal: Principal,
    permission_service: PermissionService,
) -> tuple[StoreScope, WarehouseScope]:
    """执行 report:read 鉴权并解析店铺+仓库双维范围, 拦截未实现维度为 403."""
    permission_service.require(principal, "report:read")
    s_scope = permission_service.store_scope(principal, "DashboardView")
    w_scope = permission_service.warehouse_scope(principal, "DashboardView")
    return s_scope, w_scope


def _current_beijing_month_info(now_utc: datetime) -> tuple[str, date]:
    bj_now = now_utc.astimezone(_BEIJING_TZ)
    period_str = f"{bj_now.year:04d}-{bj_now.month:02d}"
    last_day = calendar.monthrange(bj_now.year, bj_now.month)[1]
    return period_str, date(bj_now.year, bj_now.month, last_day)


def _beijing_month_utc_bounds(period: str | None) -> tuple[datetime, datetime]:
    """校验 YYYY-MM 并返回北京时间自然月对应的 UTC 左闭右开区间 [start_utc, end_utc)."""
    if period is None or _PERIOD_RE.fullmatch(period) is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "period 必须是合法的北京时间自然月 YYYY-MM",
            details={"field": "period"},
            status_code=422,
        )
    year_str, month_str = period.split("-", 1)
    year = int(year_str)
    month = int(month_str)
    start_bj = datetime(year, month, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    if month == 12:
        end_bj = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    else:
        end_bj = datetime(year, month + 1, 1, 0, 0, 0, tzinfo=_BEIJING_TZ)
    return start_bj.astimezone(UTC), end_bj.astimezone(UTC)


def _has_sku_cost_read(principal: Principal, permission_service: PermissionService) -> bool:
    return "sku.cost:read" in permission_service.current_permissions(principal)


def _apply_order_warehouse_scope(statement: Any, column: Any, w_scope: WarehouseScope) -> Any:
    if isinstance(w_scope, AllWarehouses):
        return statement
    if not w_scope:
        return statement.where(column.is_(None))
    return statement.where(or_(column.is_(None), column.in_(w_scope)))


def _query_sellable_inventory_value_minor(session: Session, w_scope: WarehouseScope) -> int:
    stmt = (
        select(StockBalance.balance_amount_minor)
        .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
        .where(Warehouse.kind != "transit", StockBalance.is_sellable.is_(True))
    )
    stmt = apply_warehouse_scope(stmt, Warehouse.id, w_scope)
    return sum((to_amount_minor(amount) for amount in session.scalars(stmt)), 0)


def _query_sellable_on_hand_qty(session: Session, w_scope: WarehouseScope) -> int:
    stmt = (
        select(func.coalesce(func.sum(StockBalance.on_hand), 0))
        .join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
        .where(Warehouse.kind != "transit", StockBalance.is_sellable.is_(True))
    )
    stmt = apply_warehouse_scope(stmt, Warehouse.id, w_scope)
    value = session.scalar(stmt)
    return 0 if value is None else int(value)


def _query_scoped_approvals(session: Session, effective_user_id: UUID) -> list[Approval]:
    effective_id_str = str(effective_user_id)
    rows = session.scalars(
        select(Approval).where(Approval.state.in_(("pending", "awaiting_initiator")))
    )
    matched: list[Approval] = []
    for row in rows:
        if row.state == "pending":
            if row.approver_ids is not None and effective_id_str in {
                str(item) for item in row.approver_ids
            }:
                matched.append(row)
        elif row.state == "awaiting_initiator" and row.on_behalf_of == effective_user_id:
            matched.append(row)
    return matched


def _query_scoped_open_order_exceptions(
    session: Session,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> list[OrderException]:
    stmt = (
        select(OrderException)
        .join(SalesOrder, SalesOrder.id == OrderException.order_id)
        .where(OrderException.status == "open")
    )
    stmt = apply_store_scope(stmt, SalesOrder.store_id, s_scope)
    stmt = _apply_order_warehouse_scope(stmt, SalesOrder.warehouse_id, w_scope)
    return list(session.scalars(stmt))


def _query_scoped_open_alerts(session: Session, w_scope: WarehouseScope) -> list[InventoryAlert]:
    stmt = select(InventoryAlert).where(InventoryAlert.status == "open")
    stmt = apply_warehouse_scope(stmt, InventoryAlert.warehouse_id, w_scope)
    return list(session.scalars(stmt))


def _collect_scoped_todos(
    session: Session,
    effective_user_id: UUID,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> list[_TodoEntry]:
    entries: list[_TodoEntry] = []

    for approval in _query_scoped_approvals(session, effective_user_id):
        due_iso = approval.requested_at.astimezone(UTC).isoformat()
        approval_id = str(approval.id)
        entries.append(
            _TodoEntry(
                kind="approval",
                id=approval_id,
                due_at=approval.requested_at,
                search_text=" ".join(
                    (
                        "approval",
                        approval_id,
                        due_iso,
                        approval.target_type,
                        approval.target_id,
                    )
                ).casefold(),
            )
        )

    for exc in _query_scoped_open_order_exceptions(session, s_scope, w_scope):
        due_iso = exc.created_at.astimezone(UTC).isoformat()
        exc_id = str(exc.id)
        entries.append(
            _TodoEntry(
                kind="order_exception",
                id=exc_id,
                due_at=exc.created_at,
                search_text=" ".join(
                    ("order_exception", exc_id, due_iso, exc.kind, str(exc.order_id))
                ).casefold(),
            )
        )

    for alert in _query_scoped_open_alerts(session, w_scope):
        due_iso = alert.created_at.astimezone(UTC).isoformat()
        alert_id = str(alert.id)
        entries.append(
            _TodoEntry(
                kind="inventory_alert",
                id=alert_id,
                due_at=alert.created_at,
                search_text=" ".join(
                    ("inventory_alert", alert_id, due_iso, alert.kind, alert.internal_sku)
                ).casefold(),
            )
        )

    return entries


def _parse_sort(sort: str | None, allowed_fields: frozenset[str]) -> tuple[str | None, bool]:
    if sort is None or sort == "":
        return None, False
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in allowed_fields:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    return key, descending


def read_dashboard_home(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """读取工作台首页聚合指标 (DashboardHome, 先过滤后计数)."""
    s_scope, w_scope = _check_dashboard_scopes(principal, permission_service)
    effective_user_id = _require_effective_user_id(principal)

    approvals_count = len(_query_scoped_approvals(session, effective_user_id))

    exc_stmt = (
        select(func.count(OrderException.id))
        .join(SalesOrder, SalesOrder.id == OrderException.order_id)
        .where(OrderException.status == "open")
    )
    exc_stmt = apply_store_scope(exc_stmt, SalesOrder.store_id, s_scope)
    exc_stmt = _apply_order_warehouse_scope(exc_stmt, SalesOrder.warehouse_id, w_scope)
    exc_count_scalar = session.scalar(exc_stmt)
    exc_count = 0 if exc_count_scalar is None else int(exc_count_scalar)

    alert_stmt = select(func.count(InventoryAlert.id)).where(InventoryAlert.status == "open")
    alert_stmt = apply_warehouse_scope(alert_stmt, InventoryAlert.warehouse_id, w_scope)
    alert_count_scalar = session.scalar(alert_stmt)
    alert_count = 0 if alert_count_scalar is None else int(alert_count_scalar)

    shipment_stmt = select(func.count(Shipment.id)).where(Shipment.status == "in_transit")
    shipment_stmt = apply_warehouse_scope(shipment_stmt, Shipment.origin_warehouse_id, w_scope)
    shipment_stmt = apply_warehouse_scope(shipment_stmt, Shipment.destination_warehouse_id, w_scope)
    shipment_scalar = session.scalar(shipment_stmt)
    shipment_in_transit_count = 0 if shipment_scalar is None else int(shipment_scalar)

    record: dict[str, Any] = {
        "todoCount": approvals_count + exc_count + alert_count,
        "alertCount": alert_count,
        "shipmentInTransitCount": shipment_in_transit_count,
    }
    if _has_sku_cost_read(principal, permission_service):
        record["inventoryValue"] = {
            "amountMinor": _query_sellable_inventory_value_minor(session, w_scope),
            "currency": "CNY",
        }
    return permission_service.serialize(principal, record, _COST_FIELD_PERMISSIONS)


def read_dashboard_summary(
    session: Session,
    principal: Principal,
    *,
    period: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """读取指定北京自然月的经营指标汇总 (DashboardSummary, 先过滤后计数)."""
    s_scope, w_scope = _check_dashboard_scopes(principal, permission_service)
    start_utc, end_utc = _beijing_month_utc_bounds(period)
    assert period is not None

    order_stmt = select(func.count(SalesOrder.id)).where(
        SalesOrder.ordered_at >= start_utc,
        SalesOrder.ordered_at < end_utc,
    )
    order_stmt = apply_store_scope(order_stmt, SalesOrder.store_id, s_scope)
    order_scalar = session.scalar(order_stmt)
    order_count = 0 if order_scalar is None else int(order_scalar)

    shipped_stmt = (
        select(func.coalesce(func.sum(SalesOrderLine.qty), 0))
        .join(SalesOrder, SalesOrder.id == SalesOrderLine.order_id)
        .where(
            SalesOrder.shipped_at.is_not(None),
            SalesOrder.shipped_at >= start_utc,
            SalesOrder.shipped_at < end_utc,
            SalesOrder.status.in_(_SHIPPED_ORDER_STATUSES),
        )
    )
    shipped_stmt = apply_store_scope(shipped_stmt, SalesOrder.store_id, s_scope)
    shipped_scalar = session.scalar(shipped_stmt)
    shipped_qty = 0 if shipped_scalar is None else int(shipped_scalar)

    open_qty_expr = case(
        (
            PurchaseOrderLine.qty > PurchaseOrderLine.received_qty,
            PurchaseOrderLine.qty - PurchaseOrderLine.received_qty,
        ),
        else_=0,
    )
    po_stmt = (
        select(func.coalesce(func.sum(open_qty_expr), 0))
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderLine.po_id)
        .where(PurchaseOrder.status.in_(_OPEN_PO_STATUSES))
    )
    po_stmt = apply_warehouse_scope(po_stmt, PurchaseOrder.warehouse_id, w_scope)
    po_scalar = session.scalar(po_stmt)
    purchase_open_qty = 0 if po_scalar is None else int(po_scalar)

    on_hand_qty = _query_sellable_on_hand_qty(session, w_scope)

    record: dict[str, Any] = {
        "period": period,
        "orderCount": order_count,
        "shippedQty": shipped_qty,
        "purchaseOpenQty": purchase_open_qty,
        "onHandQty": on_hand_qty,
    }
    if _has_sku_cost_read(principal, permission_service):
        record["inventoryValue"] = {
            "amountMinor": _query_sellable_inventory_value_minor(session, w_scope),
            "currency": "CNY",
        }
    return permission_service.serialize(principal, record, _COST_FIELD_PERMISSIONS)


def list_dashboard_periods(
    principal: Principal,
    *,
    now_utc: datetime,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """返回工作台可选会计期间 (无独立会计期间表时只返回当前北京月 status='open')."""
    _check_dashboard_scopes(principal, permission_service)
    current_month, _ = _current_beijing_month_info(now_utc)
    return {"items": [{"period": current_month, "status": "open"}]}


def list_dashboard_todos(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前调用人范围内的待办汇总 (审批、订单异常、库存预警)."""
    s_scope, w_scope = _check_dashboard_scopes(principal, permission_service)
    effective_user_id = _require_effective_user_id(principal)
    sort_key, descending = _parse_sort(sort, _TODO_SORT_FIELDS)

    entries = _collect_scoped_todos(session, effective_user_id, s_scope, w_scope)
    if q is not None:
        needle = q.strip().casefold()
        if needle:
            entries = [entry for entry in entries if needle in entry.search_text]

    if sort_key is None:
        entries.sort(key=lambda item: (item.due_at, item.kind, item.id), reverse=True)
    elif sort_key == "kind":
        entries.sort(key=lambda item: (item.kind, item.due_at, item.id), reverse=descending)
    elif sort_key == "id":
        entries.sort(key=lambda item: (item.id, item.kind, item.due_at), reverse=descending)
    else:
        entries.sort(key=lambda item: (item.due_at, item.kind, item.id), reverse=descending)

    total = len(entries)
    paged = entries[(page - 1) * page_size : page * page_size]
    return {
        "items": [entry.to_dict() for entry in paged],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def list_dashboard_calendar(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    now_utc: datetime,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询经营日历 (结账日、有效采购合同到期、在途/计划运单预计到港)."""
    _s_scope, w_scope = _check_dashboard_scopes(principal, permission_service)
    sort_key, descending = _parse_sort(sort, _CALENDAR_SORT_FIELDS)

    current_month, close_date = _current_beijing_month_info(now_utc)
    entries: list[_CalendarEntry] = [
        _CalendarEntry(
            kind="period_close",
            at=close_date,
            ref_id=current_month,
            search_text=f"period_close {close_date.isoformat()} {current_month}".casefold(),
        )
    ]

    contracts = session.scalars(select(PurchaseContract).where(PurchaseContract.status == "active"))
    for contract in contracts:
        contract_id = str(contract.id)
        entries.append(
            _CalendarEntry(
                kind="contract_end",
                at=contract.valid_to,
                ref_id=contract_id,
                search_text=" ".join(
                    ("contract_end", contract.valid_to.isoformat(), contract_id, contract.title)
                ).casefold(),
            )
        )

    shipment_stmt = select(Shipment).where(
        Shipment.status.in_(_ACTIVE_SHIPMENT_STATUSES),
        Shipment.eta.is_not(None),
    )
    shipment_stmt = apply_warehouse_scope(shipment_stmt, Shipment.origin_warehouse_id, w_scope)
    shipment_stmt = apply_warehouse_scope(shipment_stmt, Shipment.destination_warehouse_id, w_scope)
    for shipment in session.scalars(shipment_stmt):
        if shipment.eta is not None:
            shipment_id = str(shipment.id)
            entries.append(
                _CalendarEntry(
                    kind="shipment_eta",
                    at=shipment.eta,
                    ref_id=shipment_id,
                    search_text=f"shipment_eta {shipment.eta.isoformat()} {shipment_id}".casefold(),
                )
            )

    if q is not None:
        needle = q.strip().casefold()
        if needle:
            entries = [entry for entry in entries if needle in entry.search_text]

    if sort_key is None or sort_key == "at":
        entries.sort(key=lambda item: (item.at, item.kind, item.ref_id), reverse=descending)
    elif sort_key == "kind":
        entries.sort(key=lambda item: (item.kind, item.at, item.ref_id), reverse=descending)
    else:
        entries.sort(key=lambda item: (item.ref_id, item.at, item.kind), reverse=descending)

    total = len(entries)
    paged = entries[(page - 1) * page_size : page * page_size]
    return {
        "items": [entry.to_dict() for entry in paged],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


__all__ = [
    "list_dashboard_calendar",
    "list_dashboard_periods",
    "list_dashboard_todos",
    "read_dashboard_home",
    "read_dashboard_summary",
]
