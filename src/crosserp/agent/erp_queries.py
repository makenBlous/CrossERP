"""Agent 进程内全业务域确定性查询、血缘追溯、页面控制与全权限受控动作执行。"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.schemas import BrandCreateRequest
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.auth.roles import Role
from crosserp.catalog.brand import BrandService
from crosserp.catalog.category import CategoryCreatePayload, create_category
from crosserp.catalog.sku import create_sku, ensure_store_allowed, update_sku
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import parse_amount
from crosserp.db.schema import (
    AgentSuggestion,
    Approval,
    AuditLog,
    Brand,
    Category,
    ImportBatch,
    InventoryAlert,
    Issue,
    KbPage,
    KbQaPair,
    KbSpace,
    Listing,
    OrderException,
    OrderLine,
    ProfitSnapshot,
    PurchaseOrder,
    ReconRun,
    SalesOrder,
    SalesOrderLine,
    Settlement,
    SettlementLine,
    Sku,
    SkuCost,
    StockBalance,
    Store,
    Supplier,
    Voucher,
    VoucherLine,
    Warehouse,
)
from crosserp.iam.scope import AllStores, StoreScope, apply_store_scope
from crosserp.inv.warehouse import WarehouseCreateRequest, create_warehouse
from crosserp.ontology.catalog import OntologyCatalog
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import RiskTier
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.proc.orders import (
    PurchaseOrderCreateInput,
    PurchaseOrderLineInput,
    create_purchase_order,
)
from crosserp.proc.suppliers import SupplierCreateInput, create_supplier

_CRITICAL_ACTION_PREFIXES = (
    "Approval.",
    "AgentMode.",
    "ModelConfig.",
    "IamRole.",
    "User.",
    "Permission.",
)

QUERY_TARGET_PERMISSIONS: dict[str, str] = {
    "overview": "system:read",
    "stores": "system:read",
    "issues": "system:read",
    "recon": "system:read",
    "rules": "system:read",
    "profit": "sku.margin:read",
    "orders": "sales_order:read",
    "order_exceptions": "sales_order:read",
    "settlements": "payment_reconciliation:read",
    "vouchers": "journal_entry:read",
    "approvals": "approval:read",
    "catalog": "item:read",
    "inventory": "stock_ledger:read",
    "procurement": "purchase_order:read",
    "kb": "document:read",
}

_UUID_RE = re.compile(
    r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)


def arg_text(arguments: dict[str, Any], key: str) -> str | None:
    """提取非空文本参数；缺失或空白返回 None。"""
    cleaned = str(arguments[key]).strip() if key in arguments and arguments[key] is not None else ""
    return cleaned if cleaned else None


def arg_limit(arguments: dict[str, Any], default_value: int, max_value: int) -> int:
    """校验并返回分页条数上限。"""
    if "limit" not in arguments or arguments["limit"] is None:
        return default_value
    raw = arguments["limit"]
    if type(raw) is bool:
        raise ValueError("limit 不能为布尔值")
    parsed = int(raw)
    if parsed < 1 or parsed > max_value:
        raise ValueError(f"limit 必须在 1 到 {max_value} 之间")
    return parsed


def _uuid_or_none(raw: str) -> UUID | None:
    cleaned = raw.strip()
    return UUID(cleaned) if _UUID_RE.fullmatch(cleaned) is not None else None


def _pick_str(mapping: dict[Any, str], key: Any, fallback: str) -> str:
    val = mapping.get(key)
    return fallback if val is None else val


def _pick_seq(mapping: dict[Any, list[Any]], key: Any) -> list[Any]:
    val = mapping.get(key)
    return [] if val is None else val


def _money_str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _cite(
    table: str,
    row_id: str,
    field: str,
    value: object,
    *,
    entity_label: str = "",
    label: str = "",
    summary: str = "",
    href: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "table": table,
        "id": row_id,
        "field": field,
        "value": "" if value is None else str(value),
    }
    if entity_label:
        out["entityLabel"] = entity_label
    if label:
        out["label"] = label
    if summary:
        out["summary"] = summary
    if href:
        out["href"] = href
    return out


def _resolve_store_filter(session: Session, store_text: str, scope: StoreScope) -> Store | None:
    stmt = apply_store_scope(select(Store), Store.id, scope)
    uid = _uuid_or_none(store_text)
    stmt = stmt.where(Store.id == uid) if uid is not None else stmt.where(Store.name == store_text)
    return cast(Store | None, session.scalar(stmt))


def _scoped_store_ids(scope: StoreScope) -> frozenset[UUID] | None:
    return None if isinstance(scope, AllStores) else scope


def _match_sku_by_keyword(session: Session, scope: StoreScope, keyword: str) -> Sku | None:
    pat = f"%{keyword}%"
    stmt = apply_store_scope(select(Sku), Sku.store_id, scope).where(
        or_(
            Sku.internal_sku.ilike(pat),
            Sku.platform_sku.ilike(pat),
            Sku.title.ilike(pat),
            Sku.title_en.ilike(pat),
        )
    )
    rows = list(session.scalars(stmt.order_by(Sku.internal_sku.asc()).limit(limit=5)))
    matched = cast(Sku | None, None)
    if rows:
        lowered = keyword.casefold()
        matched = rows[0]
        for row in rows:
            if row.internal_sku.casefold() == lowered or row.platform_sku.casefold() == lowered:
                matched = row
                break
    return matched


def query_overview(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询跨模块经营、对账、库存预警与审批概览。"""
    scope = permission_service.store_scope(principal, "Store")
    stores = list(session.scalars(apply_store_scope(select(Store), Store.id, scope)))
    recon_rows = list(
        session.scalars(
            apply_store_scope(select(ReconRun), ReconRun.store_id, scope)
            .order_by(ReconRun.started_at.desc())
            .limit(10)
        )
    )
    open_issues_scalar = session.scalar(
        select(func.count()).select_from(Issue).where(Issue.status == "open")
    )
    open_issues_count = 0 if open_issues_scalar is None else int(open_issues_scalar)
    open_order_exc_scalar = session.scalar(
        select(func.count()).select_from(
            apply_store_scope(
                select(OrderException).where(OrderException.status == "open"),
                OrderException.store_id,
                scope,
            ).subquery()
        )
    )
    open_order_exc_count = 0 if open_order_exc_scalar is None else int(open_order_exc_scalar)
    profit_scalar = session.scalar(
        select(func.count()).select_from(
            apply_store_scope(select(ProfitSnapshot), ProfitSnapshot.store_id, scope).subquery()
        )
    )
    profit_count = 0 if profit_scalar is None else int(profit_scalar)
    pending_scalar = session.scalar(
        select(func.count()).select_from(Approval).where(Approval.state == "pending")
    )
    pending_approvals = 0 if pending_scalar is None else int(pending_scalar)
    import_scalar = session.scalar(select(func.count()).select_from(ImportBatch))
    import_count = 0 if import_scalar is None else int(import_scalar)

    store_name_by_id = {s.id: s.name for s in stores}
    latest_recons = [
        {
            "id": str(r.id),
            "store": (
                store_name_by_id[r.store_id] if r.store_id in store_name_by_id else str(r.store_id)
            ),
            "period": r.period,
            "status": r.status,
            "groupsTotal": r.groups_total,
            "groupsMatched": r.groups_matched,
            "nonOrderLines": r.non_order_lines,
        }
        for r in recon_rows
    ]
    cites = [
        _cite(
            "recon_run",
            str(r.id),
            "groups_matched",
            str(r.groups_matched),
            entity_label="对账运行",
            label=f"{_pick_str(store_name_by_id, r.store_id, str(r.store_id))} · {r.period}",
            summary=f"已匹配 {r.groups_matched}/{r.groups_total} 组",
            href=f"/finance/recon/{r.id}",
        )
        for r in recon_rows[:5]
    ]
    return {
        "stores": [
            {"id": str(s.id), "name": s.name, "platform": s.platform, "currency": s.currency}
            for s in stores
        ],
        "latestReconRuns": latest_recons,
        "openIssuesCount": open_issues_count,
        "openOrderExceptionsCount": open_order_exc_count,
        "profitSnapshotCount": profit_count,
        "pendingApprovalsCount": pending_approvals,
        "importBatchCount": import_count,
    }, cites


def query_stores(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询当前范围可见店铺。"""
    scope = permission_service.store_scope(principal, "Store")
    stores = list(
        session.scalars(
            apply_store_scope(select(Store), Store.id, scope).order_by(Store.name.asc())
        )
    )
    items = [
        {
            "id": str(s.id),
            "name": s.name,
            "platform": s.platform,
            "marketplace": s.marketplace,
            "currency": s.currency,
        }
        for s in stores
    ]
    cites = [
        _cite(
            "store",
            str(s.id),
            "name",
            s.name,
            entity_label="店铺渠道",
            label=s.name,
            summary=f"平台: {s.platform} / 币种: {s.currency}",
            href=f"/orders/channels?q={s.name}",
        )
        for s in stores
    ]
    return {"items": items}, cites


def query_recon_list(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    store_name: str | None,
    period: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """按可见范围列出对账运行记录。"""
    scope = permission_service.store_scope(principal, "ReconRun")
    stmt = apply_store_scope(select(ReconRun), ReconRun.store_id, scope)
    if store_name is not None:
        store_row = _resolve_store_filter(session, store_name, scope)
        if store_row is None:
            raise LookupError(f"未找到可见店铺: {store_name}")
        stmt = stmt.where(ReconRun.store_id == store_row.id)
    if period is not None:
        stmt = stmt.where(ReconRun.period == period)
    rows = list(session.scalars(stmt.order_by(ReconRun.started_at.desc()).limit(limit)))
    stores = {s.id: s.name for s in session.scalars(select(Store))}
    items = [
        {
            "id": str(r.id),
            "store": stores[r.store_id] if r.store_id in stores else str(r.store_id),
            "period": r.period,
            "status": r.status,
            "groupsTotal": r.groups_total,
            "groupsMatched": r.groups_matched,
            "nonOrderLines": r.non_order_lines,
        }
        for r in rows
    ]
    cites = [
        _cite(
            "recon_run",
            str(r.id),
            "groups_matched",
            str(r.groups_matched),
            entity_label="对账运行",
            label=f"{_pick_str(stores, r.store_id, str(r.store_id))} · {r.period}",
            summary=f"总组数 {r.groups_total}，已匹配 {r.groups_matched}",
            href=f"/finance/recon/{r.id}",
        )
        for r in rows
    ]
    return {"items": items}, cites


def query_profit_list(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    store_name: str | None,
    period: str | None,
    sku: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """按可见范围与可选筛选列出 SKU 利润快照。"""
    scope = permission_service.store_scope(principal, "ProfitSnapshot")
    stmt = apply_store_scope(select(ProfitSnapshot), ProfitSnapshot.store_id, scope)
    if store_name is not None:
        store_row = _resolve_store_filter(session, store_name, scope)
        if store_row is None:
            raise LookupError(f"未找到可见店铺: {store_name}")
        stmt = stmt.where(ProfitSnapshot.store_id == store_row.id)
    if period is not None:
        stmt = stmt.where(ProfitSnapshot.period == period)
    if sku is not None:
        matched_sku = _match_sku_by_keyword(session, scope, sku)
        needle = matched_sku.internal_sku if matched_sku is not None else sku
        stmt = stmt.where(ProfitSnapshot.internal_sku.ilike(f"%{needle}%"))
    rows = list(
        session.scalars(
            stmt.order_by(ProfitSnapshot.period.desc(), ProfitSnapshot.internal_sku.asc()).limit(
                limit
            )
        )
    )
    stores = {s.id: s.name for s in session.scalars(select(Store))}
    items = [
        {
            "id": str(r.id),
            "storeId": str(r.store_id),
            "store": stores[r.store_id] if r.store_id in stores else str(r.store_id),
            "period": r.period,
            "internalSku": r.internal_sku,
            "qtySold": r.qty_sold,
            "qtyRefunded": r.qty_refunded,
            "revenue": _money_str(r.revenue),
            "cogs": _money_str(r.cogs),
            "freight": _money_str(r.freight),
            "fees": _money_str(r.fees),
            "refunds": _money_str(r.refunds),
            "ads": _money_str(r.ads),
            "profit": _money_str(r.profit),
            "currency": r.currency,
            "status": r.status,
        }
        for r in rows
    ]
    cites = [
        _cite(
            "profit_snapshot",
            str(r.id),
            "profit",
            _money_str(r.profit),
            entity_label="SKU 利润快照",
            label=f"{r.internal_sku} ({r.period})",
            summary=(
                f"{_pick_str(stores, r.store_id, str(r.store_id))} · "
                f"收入 {r.revenue} / 利润 {r.profit} {r.currency}"
            ),
            href=f"/finance/profit/sku/{r.internal_sku}?storeId={r.store_id}",
        )
        for r in rows
    ]
    return {"items": items}, cites


def query_orders(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    order_no: str | None,
    sku: str | None,
    store_name: str | None,
    status: str | None,
    exceptions_only: bool,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询可见店铺的销售订单、明细行与异常订单记录。"""
    scope = permission_service.store_scope(principal, "SalesOrder")
    stores_map = {s.id: s.name for s in session.scalars(select(Store))}

    resolved_sku_code = cast(str | None, None)
    if sku is not None:
        matched_sku = _match_sku_by_keyword(session, scope, sku)
        resolved_sku_code = matched_sku.internal_sku if matched_sku is not None else sku

    so_stmt = apply_store_scope(select(SalesOrder), SalesOrder.store_id, scope)
    ol_stmt = apply_store_scope(select(OrderLine), OrderLine.store_id, scope)
    exc_stmt = apply_store_scope(select(OrderException), OrderException.store_id, scope)

    if store_name is not None:
        store_row = _resolve_store_filter(session, store_name, scope)
        if store_row is None:
            raise LookupError(f"未找到可见店铺: {store_name}")
        so_stmt = so_stmt.where(SalesOrder.store_id == store_row.id)
        ol_stmt = ol_stmt.where(OrderLine.store_id == store_row.id)
        exc_stmt = exc_stmt.where(OrderException.store_id == store_row.id)

    if order_no is not None:
        pat_no = f"%{order_no}%"
        so_stmt = so_stmt.where(SalesOrder.order_no.ilike(pat_no))
        ol_stmt = ol_stmt.where(OrderLine.platform_order_id.ilike(pat_no))
        matched_order_ids = list(
            session.scalars(select(SalesOrder.id).where(SalesOrder.order_no.ilike(pat_no)))
        )
        if matched_order_ids:
            exc_stmt = exc_stmt.where(OrderException.order_id.in_(matched_order_ids))
        else:
            exc_stmt = exc_stmt.where(OrderException.kind.ilike(pat_no))

    if status is not None:
        so_stmt = so_stmt.where(SalesOrder.status == status)
        exc_stmt = exc_stmt.where(OrderException.status == status)

    if resolved_sku_code is not None:
        sku_pat = f"%{resolved_sku_code}%"
        orig_pat = f"%{sku}%" if sku is not None else sku_pat
        ol_stmt = ol_stmt.where(
            or_(OrderLine.platform_sku.ilike(orig_pat), OrderLine.platform_sku.ilike(sku_pat))
        )
        so_line_order_ids = list(
            session.scalars(
                select(SalesOrderLine.order_id).where(
                    or_(
                        SalesOrderLine.internal_sku.ilike(sku_pat),
                        SalesOrderLine.title.ilike(orig_pat),
                    )
                )
            )
        )
        if so_line_order_ids:
            so_stmt = so_stmt.where(SalesOrder.id.in_(so_line_order_ids))
            exc_stmt = exc_stmt.where(OrderException.order_id.in_(so_line_order_ids))

    sales_orders = (
        []
        if exceptions_only
        else list(session.scalars(so_stmt.order_by(SalesOrder.ordered_at.desc()).limit(limit)))
    )
    order_lines = (
        []
        if exceptions_only
        else list(session.scalars(ol_stmt.order_by(OrderLine.order_date.desc()).limit(limit)))
    )
    exceptions = list(
        session.scalars(exc_stmt.order_by(OrderException.created_at.desc()).limit(limit))
    )

    order_id_set = {o.id for o in sales_orders} | {e.order_id for e in exceptions}
    orders_by_id: dict[UUID, SalesOrder] = {}
    if order_id_set:
        for ord_row in session.scalars(select(SalesOrder).where(SalesOrder.id.in_(order_id_set))):
            orders_by_id[ord_row.id] = ord_row

    lines_by_order: dict[UUID, list[SalesOrderLine]] = {}
    if order_id_set:
        for ln in session.scalars(
            select(SalesOrderLine).where(SalesOrderLine.order_id.in_(order_id_set))
        ):
            if ln.order_id not in lines_by_order:
                lines_by_order[ln.order_id] = []
            lines_by_order[ln.order_id].append(ln)

    so_items = [
        {
            "id": str(o.id),
            "orderNo": o.order_no,
            "store": stores_map[o.store_id] if o.store_id in stores_map else str(o.store_id),
            "status": o.status,
            "fulfillment": o.fulfillment,
            "orderedAt": o.ordered_at.isoformat(),
            "currency": o.currency,
            "refundAmount": _money_str(o.refund_amount_minor),
            "lines": [
                {
                    "internalSku": ln.internal_sku,
                    "title": ln.title,
                    "qty": ln.qty,
                    "unitPrice": _money_str(ln.unit_price_amount),
                }
                for ln in _pick_seq(lines_by_order, o.id)
            ],
        }
        for o in sales_orders
    ]
    ol_items = [
        {
            "id": str(line.id),
            "platformOrderId": line.platform_order_id,
            "platformSku": line.platform_sku,
            "qty": line.qty,
            "itemPrice": _money_str(line.item_price),
            "currency": line.currency,
            "orderDate": line.order_date.isoformat(),
        }
        for line in order_lines
    ]
    exc_items = [
        {
            "id": str(ex.id),
            "orderId": str(ex.order_id),
            "orderNo": (
                orders_by_id[ex.order_id].order_no
                if ex.order_id in orders_by_id
                else str(ex.order_id)
            ),
            "store": stores_map[ex.store_id] if ex.store_id in stores_map else str(ex.store_id),
            "kind": ex.kind,
            "status": ex.status,
            "tags": ex.tags_json,
            "resolutionNote": ex.resolution_note,
            "createdAt": ex.created_at.isoformat(),
        }
        for ex in exceptions
    ]

    cites: list[dict[str, Any]] = []
    for ex in exceptions[:10]:
        ord_no = (
            orders_by_id[ex.order_id].order_no if ex.order_id in orders_by_id else str(ex.order_id)
        )
        cites.append(
            _cite(
                "order_exception",
                str(ex.id),
                "kind",
                ex.kind,
                entity_label="异常订单",
                label=f"{ord_no} · {ex.kind}",
                summary=ex.resolution_note
                if ex.resolution_note is not None
                else f"状态: {ex.status}",
                href=f"/orders/exceptions?q={ord_no}",
            )
        )
    for o in sales_orders[:10]:
        cites.append(
            _cite(
                "sales_order",
                str(o.id),
                "order_no",
                o.order_no,
                entity_label="销售订单",
                label=o.order_no,
                summary=f"状态: {o.status} / 履约: {o.fulfillment} / 币种: {o.currency}",
                href=f"/orders/{o.id}",
            )
        )
    for line in order_lines[:10]:
        cites.append(
            _cite(
                "order_line",
                str(line.id),
                "item_price",
                _money_str(line.item_price),
                entity_label="平台订单行",
                label=f"{line.platform_order_id} · {line.platform_sku}",
                summary=f"数量 {line.qty}，单价 {line.item_price} {line.currency}",
                href=f"/orders?q={line.platform_order_id}",
            )
        )
    return {
        "salesOrders": so_items,
        "orderLines": ol_items,
        "orderExceptions": exc_items,
    }, cites


def query_settlements(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    settlement_ref: str | None,
    store_name: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询可见店铺的结算单与结算明细。"""
    scope = permission_service.store_scope(principal, "Settlement")
    stmt = apply_store_scope(select(Settlement), Settlement.store_id, scope)
    if store_name is not None:
        store_row = _resolve_store_filter(session, store_name, scope)
        if store_row is None:
            raise LookupError(f"未找到可见店铺: {store_name}")
        stmt = stmt.where(Settlement.store_id == store_row.id)
    if settlement_ref is not None:
        uid = _uuid_or_none(settlement_ref)
        if uid is not None:
            row = session.scalar(stmt.where(Settlement.id == uid))
        else:
            row = session.scalar(stmt.where(Settlement.external_id == settlement_ref))
        if row is None:
            raise LookupError(f"未找到可见结算单: {settlement_ref}")
        lines = list(
            session.scalars(
                select(SettlementLine).where(SettlementLine.settlement_id == row.id).limit(limit)
            )
        )
        data = {
            "id": str(row.id),
            "externalId": row.external_id,
            "platform": row.platform,
            "total": _money_str(row.total),
            "currency": row.currency,
            "status": row.status,
            "lines": [
                {
                    "id": str(ln.id),
                    "transactionType": ln.transaction_type,
                    "orderId": ln.order_id,
                    "sku": ln.sku,
                    "amount": _money_str(ln.amount),
                }
                for ln in lines
            ],
        }
        cites = [
            _cite(
                "settlement",
                str(row.id),
                "total",
                _money_str(row.total),
                entity_label="平台结算单",
                label=row.external_id,
                summary=f"净额: {row.total} {row.currency} / 状态: {row.status}",
                href=f"/finance/settlements/{row.id}",
            )
        ]
        cites.extend(
            _cite(
                "settlement_line",
                str(ln.id),
                "amount",
                _money_str(ln.amount),
                entity_label="结算明细行",
                label=(
                    f"{ln.order_id if ln.order_id else row.external_id} · {ln.transaction_type}"
                ),
                summary=f"金额: {ln.amount} {row.currency}",
                href=f"/finance/settlements/{row.id}",
            )
            for ln in lines[:10]
        )
        return data, cites

    rows = list(session.scalars(stmt.order_by(Settlement.period_end.desc()).limit(limit)))
    items = [
        {
            "id": str(r.id),
            "externalId": r.external_id,
            "platform": r.platform,
            "periodStart": r.period_start.isoformat(),
            "periodEnd": r.period_end.isoformat(),
            "total": _money_str(r.total),
            "currency": r.currency,
            "status": r.status,
        }
        for r in rows
    ]
    cites = [
        _cite(
            "settlement",
            str(r.id),
            "total",
            _money_str(r.total),
            entity_label="平台结算单",
            label=r.external_id,
            summary=f"总额: {r.total} {r.currency} ({r.period_start}~{r.period_end})",
            href=f"/finance/settlements/{r.id}",
        )
        for r in rows
    ]
    return {"items": items}, cites


def query_vouchers(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    voucher_ref: str | None,
    period: str | None,
    status: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询可见凭证头与分录行。"""
    scope = permission_service.store_scope(principal, "Voucher")
    scoped_ids = _scoped_store_ids(scope)
    stmt = select(Voucher)
    if scoped_ids is not None:
        stmt = apply_store_scope(stmt, Voucher.store_id, scope)
    if voucher_ref is not None:
        uid = _uuid_or_none(voucher_ref)
        if uid is not None:
            row = session.scalar(stmt.where(Voucher.id == uid))
        else:
            row = session.scalar(stmt.where(Voucher.voucher_no == voucher_ref))
        if row is None:
            raise LookupError(f"未找到可见凭证: {voucher_ref}")
        lines = list(
            session.scalars(
                select(VoucherLine)
                .where(VoucherLine.voucher_id == row.id)
                .order_by(VoucherLine.line_no.asc())
            )
        )
        v_label = row.voucher_no if row.voucher_no is not None else str(row.id)
        return {
            "id": str(row.id),
            "voucherNo": row.voucher_no,
            "period": row.period,
            "state": row.state,
            "currency": row.currency,
            "totalDebit": _money_str(row.total_debit),
            "totalCredit": _money_str(row.total_credit),
            "lines": [
                {
                    "lineNo": ln.line_no,
                    "accountCode": ln.account_code,
                    "accountName": ln.account_name,
                    "debit": _money_str(ln.debit),
                    "credit": _money_str(ln.credit),
                    "summary": ln.summary,
                }
                for ln in lines
            ],
        }, [
            _cite(
                "voucher",
                str(row.id),
                "total_debit",
                _money_str(row.total_debit),
                entity_label="会计凭证",
                label=v_label,
                summary=f"期间 {row.period} · 借贷合计 {row.total_debit} {row.currency}",
                href=f"/finance/vouchers/{row.id}",
            )
        ]

    if period is not None:
        stmt = stmt.where(Voucher.period == period)
    if status is not None:
        stmt = stmt.where(Voucher.state == status)
    rows = list(session.scalars(stmt.order_by(Voucher.created_at.desc()).limit(limit)))
    items = [
        {
            "id": str(v.id),
            "voucherNo": v.voucher_no,
            "period": v.period,
            "state": v.state,
            "sourceType": v.source_type,
            "currency": v.currency,
            "totalDebit": _money_str(v.total_debit),
            "totalCredit": _money_str(v.total_credit),
        }
        for v in rows
    ]
    cites = [
        _cite(
            "voucher",
            str(v.id),
            "total_debit",
            _money_str(v.total_debit),
            entity_label="会计凭证",
            label=v.voucher_no if v.voucher_no is not None else str(v.id),
            summary=f"期间 {v.period} · 金额 {v.total_debit} {v.currency} ({v.state})",
            href=f"/finance/vouchers/{v.id}",
        )
        for v in rows
    ]
    return {"items": items}, cites


def query_approvals(
    session: Session,
    *,
    principal: Principal,
    status: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询待审批单据与智能体建议列表。"""
    app_stmt = select(Approval).order_by(Approval.requested_at.desc()).limit(limit)
    if status is not None:
        app_stmt = app_stmt.where(Approval.state == status)
    approvals = list(session.scalars(app_stmt))
    sug_stmt = select(AgentSuggestion).order_by(AgentSuggestion.created_at.desc()).limit(limit)
    if Role.ADMIN.value not in principal.roles and principal.effective_user_id is not None:
        sug_stmt = sug_stmt.where(AgentSuggestion.on_behalf_of == principal.effective_user_id)
    suggestions = list(session.scalars(sug_stmt))
    cites = [
        _cite(
            "approval",
            str(a.id),
            "state",
            a.state,
            entity_label="审批单",
            label=f"{a.target_type} ({a.state})",
            summary=f"风险等级: {a.risk_tier} · 发起人: {a.requested_by}",
            href=f"/approvals/{a.id}",
        )
        for a in approvals[:10]
    ]
    return {
        "approvals": [
            {
                "id": str(a.id),
                "targetType": a.target_type,
                "targetId": a.target_id,
                "state": a.state,
                "approvalType": a.approval_type,
                "riskTier": a.risk_tier,
                "requestedAt": a.requested_at.isoformat(),
            }
            for a in approvals
        ],
        "suggestions": [
            {
                "id": str(s.id),
                "kind": s.kind,
                "module": s.module,
                "status": s.status,
                "approvalId": str(s.approval_id) if s.approval_id is not None else None,
                "payload": s.payload_json,
            }
            for s in suggestions
        ],
    }, cites


def query_catalog(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    q: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询商品 SKU、品牌、类目与在售 Listing。"""
    scope = permission_service.store_scope(principal, "Sku")
    sku_stmt = apply_store_scope(select(Sku), Sku.store_id, scope)
    listing_stmt = apply_store_scope(select(Listing), Listing.store_id, scope)
    brand_stmt = select(Brand)
    if q is not None:
        pat = f"%{q}%"
        sku_stmt = sku_stmt.where(
            or_(
                Sku.internal_sku.ilike(pat),
                Sku.platform_sku.ilike(pat),
                Sku.title.ilike(pat),
                Sku.title_en.ilike(pat),
            )
        )
        listing_stmt = listing_stmt.where(
            or_(Listing.platform_sku.ilike(pat), Listing.asin.ilike(pat))
        )
        brand_stmt = brand_stmt.where(Brand.name.ilike(pat))
    skus = list(session.scalars(sku_stmt.order_by(Sku.internal_sku.asc()).limit(limit)))
    brands = list(session.scalars(brand_stmt.order_by(Brand.name.asc()).limit(limit)))
    categories = list(session.scalars(select(Category).order_by(Category.name.asc()).limit(limit)))
    listings = list(session.scalars(listing_stmt.order_by(Listing.platform_sku.asc()).limit(limit)))
    cites = [
        _cite(
            "sku",
            str(s.id),
            "internal_sku",
            s.internal_sku,
            entity_label="商品 SKU",
            label=f"{s.internal_sku} · {s.title}",
            summary=f"平台编码: {s.platform_sku} · 状态: {'启用' if s.active else '停用'}",
            href=f"/catalog/skus/{s.id}",
        )
        for s in skus[:10]
    ]
    return {
        "skus": [
            {
                "id": str(s.id),
                "internalSku": s.internal_sku,
                "platformSku": s.platform_sku,
                "title": s.title,
                "titleEn": s.title_en,
                "active": s.active,
            }
            for s in skus
        ],
        "brands": [{"id": str(b.id), "name": b.name, "active": b.active} for b in brands],
        "categories": [{"id": str(c.id), "name": c.name, "active": c.active} for c in categories],
        "listings": [
            {
                "id": str(li.id),
                "platformSku": li.platform_sku,
                "asin": li.asin,
                "price": _money_str(li.price),
                "currency": li.currency,
                "status": li.status,
            }
            for li in listings
        ],
    }, cites


def query_inventory(
    session: Session,
    *,
    q: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询仓库、库存结存与库存预警。"""
    warehouses = list(
        session.scalars(select(Warehouse).order_by(Warehouse.name.asc()).limit(limit))
    )
    wh_names = {w.id: w.name for w in warehouses}
    bal_stmt = select(StockBalance)
    alert_stmt = select(InventoryAlert)
    if q is not None:
        pat = f"%{q}%"
        bal_stmt = bal_stmt.where(StockBalance.internal_sku.ilike(pat))
        alert_stmt = alert_stmt.where(InventoryAlert.internal_sku.ilike(pat))
    balances = list(
        session.scalars(bal_stmt.order_by(StockBalance.internal_sku.asc()).limit(limit))
    )
    alerts = list(
        session.scalars(alert_stmt.order_by(InventoryAlert.created_at.desc()).limit(limit))
    )
    cites = [
        _cite(
            "stock_balance",
            str(b.id),
            "on_hand",
            str(b.on_hand),
            entity_label="库存结存",
            label=(
                f"{b.internal_sku} @ {_pick_str(wh_names, b.warehouse_id, str(b.warehouse_id))}"
            ),
            summary=(
                f"可用 {b.on_hand} 件 / 预占 {b.reserved} 件 / "
                f"货值 {b.balance_amount_minor} {b.currency}"
            ),
            href=f"/inventory/on-hand?q={b.internal_sku}",
        )
        for b in balances[:10]
    ]
    for al in alerts[:5]:
        cites.append(
            _cite(
                "inventory_alert",
                str(al.id),
                "kind",
                al.kind,
                entity_label="库存预警",
                label=f"{al.internal_sku} · {al.kind}",
                summary=f"当前 {al.current_qty} / 阈值 {al.threshold_qty}",
                href=f"/inventory/alerts?q={al.internal_sku}",
            )
        )
    return {
        "warehouses": [
            {
                "id": str(w.id),
                "name": w.name,
                "kind": w.kind,
                "country": w.country,
                "status": w.status,
            }
            for w in warehouses
        ],
        "balances": [
            {
                "id": str(b.id),
                "warehouse": (
                    wh_names[b.warehouse_id] if b.warehouse_id in wh_names else str(b.warehouse_id)
                ),
                "internalSku": b.internal_sku,
                "onHand": b.on_hand,
                "reserved": b.reserved,
                "balanceAmount": _money_str(b.balance_amount_minor),
                "currency": b.currency,
            }
            for b in balances
        ],
        "alerts": [
            {
                "id": str(al.id),
                "warehouse": (
                    wh_names[al.warehouse_id]
                    if al.warehouse_id in wh_names
                    else str(al.warehouse_id)
                ),
                "internalSku": al.internal_sku,
                "kind": al.kind,
                "status": al.status,
                "currentQty": al.current_qty,
                "thresholdQty": al.threshold_qty,
            }
            for al in alerts
        ],
    }, cites


def query_procurement(
    session: Session,
    *,
    status: str | None,
    q: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询供应商与采购订单。"""
    sup_stmt = select(Supplier)
    if q is not None:
        sup_stmt = sup_stmt.where(Supplier.name.ilike(f"%{q}%"))
    suppliers = list(session.scalars(sup_stmt.order_by(Supplier.name.asc()).limit(limit)))
    sup_names = {s.id: s.name for s in suppliers}
    po_stmt = select(PurchaseOrder)
    if status is not None:
        po_stmt = po_stmt.where(PurchaseOrder.status == status)
    orders = list(session.scalars(po_stmt.order_by(PurchaseOrder.created_at.desc()).limit(limit)))
    cites = [
        _cite(
            "purchase_order",
            str(po.id),
            "total_amount",
            _money_str(po.total_amount),
            entity_label="采购订单",
            label=(f"{_pick_str(sup_names, po.supplier_id, str(po.supplier_id))} ({po.status})"),
            summary=f"总额: {po.total_amount} {po.currency}",
            href=f"/procurement/orders/{po.id}",
        )
        for po in orders[:10]
    ]
    return {
        "suppliers": [
            {"id": str(s.id), "name": s.name, "currency": s.currency, "status": s.status}
            for s in suppliers
        ],
        "purchaseOrders": [
            {
                "id": str(po.id),
                "supplier": (
                    sup_names[po.supplier_id]
                    if po.supplier_id in sup_names
                    else str(po.supplier_id)
                ),
                "status": po.status,
                "currency": po.currency,
                "totalAmount": _money_str(po.total_amount),
                "createdAt": po.created_at.isoformat(),
            }
            for po in orders
        ],
    }, cites


def query_kb(
    session: Session,
    *,
    principal: Principal,
    q: str | None,
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """按可见空间检索知识库文档与问答对。"""
    spaces = list(session.scalars(select(KbSpace)))
    uid_str = str(principal.effective_user_id) if principal.effective_user_id is not None else ""
    visible_space_ids = [
        sp.id
        for sp in spaces
        if sp.visibility == "public"
        or Role.ADMIN.value in principal.roles
        or str(sp.created_by) == uid_str
        or uid_str in [str(m) for m in sp.members_json]
    ]
    if not visible_space_ids:
        return {"pages": [], "qaPairs": []}, []

    page_stmt = select(KbPage).where(
        KbPage.space_id.in_(visible_space_ids), KbPage.status != "archived"
    )
    qa_stmt = select(KbQaPair).where(
        KbQaPair.space_id.in_(visible_space_ids), KbQaPair.status != "archived"
    )
    if q is not None:
        pat = f"%{q}%"
        page_stmt = page_stmt.where(or_(KbPage.title.ilike(pat), KbPage.content_md.ilike(pat)))
        qa_stmt = qa_stmt.where(or_(KbQaPair.question.ilike(pat), KbQaPair.answer_md.ilike(pat)))
    pages = list(session.scalars(page_stmt.order_by(KbPage.updated_at.desc()).limit(limit)))
    qa_pairs = list(session.scalars(qa_stmt.order_by(KbQaPair.updated_at.desc()).limit(limit)))
    cites = [
        _cite(
            "kb_page",
            str(p.id),
            "title",
            p.title,
            entity_label="知识库文档",
            label=p.title,
            summary=p.content_md[:120],
            href="/kb",
        )
        for p in pages[:5]
    ]
    return {
        "pages": [
            {
                "id": str(p.id),
                "title": p.title,
                "status": p.status,
                "excerpt": p.content_md[:300],
            }
            for p in pages
        ],
        "qaPairs": [
            {"id": str(qa.id), "question": qa.question, "answer": qa.answer_md[:300]}
            for qa in qa_pairs
        ],
    }, cites


def describe_catalog(
    catalog: OntologyCatalog, entity_key: str | None, q: str | None
) -> dict[str, Any]:
    """查询单个实体详情或按关键词浏览实体目录。"""
    if entity_key is not None and entity_key in catalog.entity_by_id:
        ent = catalog.entity_by_id[entity_key]
        return {
            "entity": ent.id,
            "nameZh": ent.name_zh,
            "module": ent.module,
            "actions": [
                {
                    "id": a.id,
                    "name": a.summary,
                    "permission": a.permission,
                    "riskTier": a.risk_tier,
                }
                for a in ent.actions
            ],
        }
    matched: list[dict[str, str]] = []
    needle = q.casefold() if q is not None else ""
    for eid in sorted(catalog.entity_by_id):
        ent = catalog.entity_by_id[eid]
        if (
            needle
            and needle not in eid.casefold()
            and needle not in ent.name_zh.casefold()
            and needle not in ent.module.casefold()
        ):
            continue
        matched.append({"id": ent.id, "nameZh": ent.name_zh, "module": ent.module})
        if len(matched) >= 30:
            break
    return {"entities": matched, "totalEntities": len(catalog.entity_by_id)}


def dry_run_action(
    catalog: OntologyCatalog,
    permission_service: PermissionService,
    principal: Principal,
    action_id: str,
) -> dict[str, Any]:
    """预演动作权限校验、风险等级与 AI 执行策略。"""
    action_def = catalog.action_by_id.get(action_id)
    if action_def is None:
        return {
            "action": action_id,
            "allowed": False,
            "riskTier": "unknown",
            "policy": "unknown_action",
        }
    perm_val = str(
        action_def.permission[0]
        if isinstance(action_def.permission, Sequence) and type(action_def.permission) is not str
        else action_def.permission
    )
    perms = permission_service.current_permissions(principal)
    has_perm = perm_val in perms or perm_val == "authenticated"
    tier = action_def.risk_tier
    if "极高" in tier or "critical" in tier.casefold():
        policy = "forbidden_critical"
        would_approve = True
    elif "高" in tier or "high" in tier.casefold():
        policy = "draft_suggestion_with_approval"
        would_approve = True
    elif "中" in tier or "medium" in tier.casefold():
        policy = "direct_with_24h_undo"
        would_approve = False
    else:
        policy = "direct"
        would_approve = False
    return {
        "action": action_id,
        "name": action_def.summary,
        "permissionRequired": perm_val,
        "hasPermission": has_perm,
        "allowed": has_perm and policy != "forbidden_critical",
        "riskTier": tier,
        "policy": policy,
        "wouldRequireApproval": would_approve,
    }


def query_lineage(session: Session, ref_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询导入批次、单据源头与不可篡改审计日志真实血缘。"""
    parsed = _uuid_or_none(ref_id)
    provenance: dict[str, Any] = {"source": "deterministic_lineage", "id": ref_id}
    cites: list[dict[str, Any]] = []

    if parsed is not None:
        batch = session.get(ImportBatch, parsed)
        if batch is not None:
            provenance["importBatch"] = {
                "id": str(batch.id),
                "connectorId": batch.connector_id,
                "connectorVersion": batch.connector_version,
                "fileName": batch.file_name,
                "fileSha256": batch.file_sha256,
                "rowCount": batch.row_count,
                "status": batch.status,
                "importedAt": batch.imported_at.isoformat(),
            }
            sha_short = batch.file_sha256[:12] if batch.file_sha256 is not None else "-"
            cites.append(
                _cite(
                    "import_batch",
                    str(batch.id),
                    "file_name",
                    batch.file_name,
                    entity_label="导入批次",
                    label=batch.file_name,
                    summary=(
                        f"连接器 {batch.connector_id} · {batch.row_count} 行 · SHA256 {sha_short}"
                    ),
                    href=f"/finance/imports/{batch.id}",
                )
            )

        issue = session.get(Issue, parsed)
        if issue is not None:
            provenance["issue"] = {
                "id": str(issue.id),
                "kind": issue.kind,
                "status": issue.status,
                "detail": issue.detail_json,
            }
            cites.append(
                _cite(
                    "issue",
                    str(issue.id),
                    "kind",
                    issue.kind,
                    entity_label="对账异常",
                    label=issue.kind,
                    summary=f"严重度 {issue.severity} / 状态 {issue.status}",
                    href=f"/finance/issues/{issue.id}",
                )
            )

        settlement = session.get(Settlement, parsed)
        if settlement is not None:
            batch_row = session.get(ImportBatch, settlement.source_batch_id)
            provenance["settlement"] = {
                "id": str(settlement.id),
                "externalId": settlement.external_id,
                "sourceBatchId": str(settlement.source_batch_id),
                "fileName": batch_row.file_name if batch_row is not None else None,
            }
            cites.append(
                _cite(
                    "settlement",
                    str(settlement.id),
                    "external_id",
                    settlement.external_id,
                    entity_label="平台结算单",
                    label=settlement.external_id,
                    summary=f"来源文件: {batch_row.file_name if batch_row is not None else '-'}",
                    href=f"/finance/settlements/{settlement.id}",
                )
            )

        recon = session.get(ReconRun, parsed)
        if recon is not None:
            provenance["reconRun"] = {
                "id": str(recon.id),
                "period": recon.period,
                "ruleSetVersion": recon.rule_set_version,
                "groupsTotal": recon.groups_total,
                "groupsMatched": recon.groups_matched,
            }
            cites.append(
                _cite(
                    "recon_run",
                    str(recon.id),
                    "rule_set_version",
                    recon.rule_set_version,
                    entity_label="对账运行",
                    label=f"对账运行 · {recon.period}",
                    summary=(
                        f"规则版本 {recon.rule_set_version}"
                        f" · 匹配 {recon.groups_matched}/{recon.groups_total}"
                    ),
                    href=f"/finance/recon/{recon.id}",
                )
            )

    audit_rows = list(
        session.scalars(
            select(AuditLog)
            .where(AuditLog.target_id == ref_id)
            .order_by(AuditLog.seq.desc())
            .limit(10)
        )
    )
    provenance["auditTrail"] = [
        {
            "seq": a.seq,
            "ts": a.ts.isoformat(),
            "action": a.action,
            "actorType": a.actor_type,
            "targetType": a.target_type,
            "hash": a.hash[:16],
        }
        for a in audit_rows
    ]
    return provenance, cites


_ROUTE_TARGET_META: dict[str, tuple[str, str, str]] = {
    "dashboard": ("/", "system:read", "经营总览"),
    "sku_list": ("/catalog/skus", "item:read", "商品 SKU 列表"),
    "brands": ("/catalog/brands", "brand:read", "品牌管理"),
    "categories": ("/catalog/categories", "item_group:read", "商品类目"),
    "profit": ("/finance/profit", "sku.margin:read", "SKU 利润分析"),
    "orders": ("/orders", "sales_order:read", "销售订单列表"),
    "order_exceptions": ("/orders/exceptions", "sales_order:read", "异常订单处理"),
    "finance_issues": ("/finance/issues", "system:read", "对账与财务异常"),
    "recon": ("/finance/recon", "system:read", "对账运行总览"),
    "settlements": ("/finance/settlements", "payment_reconciliation:read", "平台结算单"),
    "vouchers": ("/finance/vouchers", "journal_entry:read", "财务凭证"),
    "inventory": ("/inventory/on-hand", "stock_ledger:read", "库存结存"),
    "inventory_alerts": ("/inventory/alerts", "stock_ledger:read", "库存预警"),
    "warehouses": ("/inventory/warehouses", "warehouse:read", "仓库管理"),
    "purchase_orders": ("/procurement/orders", "purchase_order:read", "采购订单"),
    "suppliers": ("/procurement/suppliers", "supplier:read", "供应商管理"),
    "approvals": ("/approvals", "approval:read", "审批中心"),
    "suggestions": ("/approvals/agent-suggestions", "approval:read", "智能体建议"),
    "ads": ("/ads/campaigns", "system:read", "广告活动"),
    "crm": ("/crm/customers", "system:read", "CRM 客户"),
    "kb": ("/kb", "document:read", "企业知识库"),
}


def execute_ui_command(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """页面助理前端控制工具：解析业务语义并输出可执行的页面跳转或表单预填指令。"""
    command_raw = arg_text(arguments, "command")
    command = "navigate" if command_raw is None else command_raw

    if command == "open_form":
        form_target_raw = arg_text(arguments, "formTarget")
        form_target = "sku" if form_target_raw is None else form_target_raw
        raw_fields = (
            arguments["fields"]
            if "fields" in arguments and type(arguments["fields"]) is dict
            else {}
        )
        enriched_fields: dict[str, Any] = dict(raw_fields)

        if form_target == "sku":
            permission_service.require(principal, "item:create")
            if "brandName" in raw_fields and raw_fields["brandName"] is not None:
                b_name = str(raw_fields["brandName"]).strip()
                brand_row = session.scalar(
                    select(Brand).where(Brand.name.ilike(f"%{b_name}%")).limit(1)
                )
                if brand_row is not None:
                    enriched_fields["brandId"] = str(brand_row.id)
            if "categoryName" in raw_fields and raw_fields["categoryName"] is not None:
                c_name = str(raw_fields["categoryName"]).strip()
                cat_row = session.scalar(
                    select(Category).where(Category.name.ilike(f"%{c_name}%")).limit(1)
                )
                if cat_row is not None:
                    enriched_fields["categoryId"] = str(cat_row.id)
            ui_action: dict[str, Any] = {
                "type": "open_form",
                "href": "/catalog/skus",
                "formTarget": "sku",
                "title": "商品管理 · 已打开新建商品表单并预填信息",
                "fields": enriched_fields,
            }
            return {"ok": True, "uiAction": ui_action}, []

        if form_target == "brand":
            permission_service.require(principal, "brand:create")
            ui_action = {
                "type": "open_form",
                "href": "/catalog/brands",
                "formTarget": "brand",
                "title": "品牌管理 · 已打开新建品牌表单并预填信息",
                "fields": enriched_fields,
            }
            return {"ok": True, "uiAction": ui_action}, []

        if form_target == "supplier":
            permission_service.require(principal, "supplier:create")
            ui_action = {
                "type": "open_form",
                "href": "/procurement/suppliers",
                "formTarget": "supplier",
                "title": "供应商管理 · 已打开新建供应商表单并预填信息",
                "fields": enriched_fields,
            }
            return {"ok": True, "uiAction": ui_action}, []

        if form_target == "warehouse":
            permission_service.require(principal, "warehouse:create")
            ui_action = {
                "type": "open_form",
                "href": "/inventory/warehouses",
                "formTarget": "warehouse",
                "title": "仓库管理 · 已打开新建仓库表单并预填信息",
                "fields": enriched_fields,
            }
            return {"ok": True, "uiAction": ui_action}, []

        raise ValueError(f"不支持的表单协同目标 formTarget: {form_target}")

    if command != "navigate":
        raise ValueError(f"不支持的页面控制指令 command: {command}")

    target_raw = arg_text(arguments, "target")
    if target_raw is None:
        raise ValueError("crosserp_ui navigate 缺少必填参数 target")
    keyword = arg_text(arguments, "keyword")
    record_id = arg_text(arguments, "recordId")
    scope = permission_service.store_scope(principal, "SalesOrder")

    if target_raw.startswith("/") and ".." not in target_raw and "//" not in target_raw:
        permission_service.require(principal, "system:read")
        ui_action = {
            "type": "navigate",
            "href": target_raw,
            "title": "站内页面跳转",
            "keyword": keyword,
            "selectedId": record_id,
        }
        return {"ok": True, "uiAction": ui_action}, []

    if target_raw == "sku_detail":
        permission_service.require(principal, "item:read")
        sku_scope = permission_service.store_scope(principal, "Sku")
        matched_sku = cast(Sku | None, None)
        if record_id is not None and _uuid_or_none(record_id) is not None:
            matched_sku = session.scalar(
                apply_store_scope(select(Sku), Sku.store_id, sku_scope).where(
                    Sku.id == _uuid_or_none(record_id)
                )
            )
        elif keyword is not None:
            matched_sku = _match_sku_by_keyword(session, sku_scope, keyword)
        if matched_sku is not None:
            ui_action = {
                "type": "navigate",
                "href": f"/catalog/skus/{matched_sku.id}",
                "title": f"商品详情 · {matched_sku.internal_sku} {matched_sku.title}",
                "keyword": matched_sku.internal_sku,
                "selectedId": str(matched_sku.id),
            }
            return {"ok": True, "uiAction": ui_action}, [
                _cite(
                    "sku",
                    str(matched_sku.id),
                    "internal_sku",
                    matched_sku.internal_sku,
                    entity_label="商品 SKU",
                    label=f"{matched_sku.internal_sku} · {matched_sku.title}",
                    href=f"/catalog/skus/{matched_sku.id}",
                )
            ]
        fallback_href = f"/catalog/skus?q={keyword}" if keyword is not None else "/catalog/skus"
        return {
            "ok": True,
            "uiAction": {
                "type": "navigate",
                "href": fallback_href,
                "title": "商品 SKU 列表",
                "keyword": keyword,
                "selectedId": None,
            },
        }, []

    if target_raw == "sku_profit":
        permission_service.require(principal, "sku.margin:read")
        sku_scope = permission_service.store_scope(principal, "Sku")
        matched_sku = (
            _match_sku_by_keyword(session, sku_scope, keyword) if keyword is not None else None
        )
        if matched_sku is not None:
            store_q = f"?storeId={matched_sku.store_id}" if matched_sku.store_id is not None else ""
            href = f"/finance/profit/sku/{matched_sku.internal_sku}{store_q}"
            return {
                "ok": True,
                "uiAction": {
                    "type": "navigate",
                    "href": href,
                    "title": f"单品利润与销售来源 · {matched_sku.internal_sku} {matched_sku.title}",
                    "keyword": matched_sku.internal_sku,
                    "selectedId": str(matched_sku.id),
                },
            }, [
                _cite(
                    "sku",
                    str(matched_sku.id),
                    "internal_sku",
                    matched_sku.internal_sku,
                    entity_label="SKU 利润详情",
                    label=f"{matched_sku.internal_sku} · {matched_sku.title}",
                    href=href,
                )
            ]
        href = f"/finance/profit?q={keyword}" if keyword is not None else "/finance/profit"
        return {
            "ok": True,
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": "SKU 利润分析",
                "keyword": keyword,
                "selectedId": None,
            },
        }, []

    if target_raw == "order_detail":
        permission_service.require(principal, "sales_order:read")
        ord_row = cast(SalesOrder | None, None)
        if record_id is not None and _uuid_or_none(record_id) is not None:
            ord_row = session.scalar(
                apply_store_scope(select(SalesOrder), SalesOrder.store_id, scope).where(
                    SalesOrder.id == _uuid_or_none(record_id)
                )
            )
        elif keyword is not None:
            ord_row = session.scalar(
                apply_store_scope(select(SalesOrder), SalesOrder.store_id, scope).where(
                    SalesOrder.order_no.ilike(f"%{keyword}%")
                )
            )
        if ord_row is not None:
            href = f"/orders/{ord_row.id}"
            return {
                "ok": True,
                "uiAction": {
                    "type": "navigate",
                    "href": href,
                    "title": f"销售订单详情 · {ord_row.order_no}",
                    "keyword": ord_row.order_no,
                    "selectedId": str(ord_row.id),
                },
            }, [
                _cite(
                    "sales_order",
                    str(ord_row.id),
                    "order_no",
                    ord_row.order_no,
                    entity_label="销售订单",
                    label=ord_row.order_no,
                    href=href,
                )
            ]
        href = f"/orders?q={keyword}" if keyword is not None else "/orders"
        return {
            "ok": True,
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": "销售订单列表",
                "keyword": keyword,
                "selectedId": None,
            },
        }, []

    if target_raw not in _ROUTE_TARGET_META:
        raise ValueError(f"不支持的页面跳转目标 target: {target_raw}")

    base_path, req_perm, page_title = _ROUTE_TARGET_META[target_raw]
    permission_service.require(principal, req_perm)
    resolved_kw = keyword
    if resolved_kw is not None and target_raw in {
        "orders",
        "inventory",
        "inventory_alerts",
        "profit",
    }:
        matched_sku = _match_sku_by_keyword(session, scope, resolved_kw)
        if matched_sku is not None and matched_sku.internal_sku not in resolved_kw:
            resolved_kw = matched_sku.internal_sku

    if record_id is not None and target_raw in {
        "orders",
        "finance_issues",
        "recon",
        "settlements",
        "vouchers",
        "purchase_orders",
        "suppliers",
        "approvals",
    }:
        href = f"{base_path}/{record_id}"
    elif resolved_kw is not None:
        href = f"{base_path}?q={resolved_kw}"
    else:
        href = base_path

    return {
        "ok": True,
        "uiAction": {
            "type": "navigate",
            "href": href,
            "title": f"{page_title}{f' · 筛选 {resolved_kw}' if resolved_kw is not None else ''}",
            "keyword": resolved_kw,
            "selectedId": record_id,
        },
    }, []


def _resolve_or_create_brand_id(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    brand_id_raw: str | None,
    brand_name_raw: str | None,
) -> UUID | None:
    resolved_id = cast(UUID | None, None)
    if brand_id_raw is not None:
        uid = _uuid_or_none(brand_id_raw)
        if uid is not None and session.get(Brand, uid) is not None:
            resolved_id = uid
    elif brand_name_raw is not None:
        existing = session.scalar(
            select(Brand).where(Brand.name.ilike(f"%{brand_name_raw}%")).limit(1)
        )
        if existing is not None:
            resolved_id = existing.id
        elif "brand:create" in permission_service.current_permissions(principal):
            created = BrandService(session, permission_service).create(
                principal=principal,
                payload=BrandCreateRequest(name=brand_name_raw),
                idempotency_key=None,
                request_id=None,
                tool_call_id=None,
            )
            resolved_id = UUID(str(created["id"]))
    return resolved_id


def _resolve_or_create_category_id(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    cat_id_raw: str | None,
    cat_name_raw: str | None,
) -> UUID | None:
    resolved_id = cast(UUID | None, None)
    if cat_id_raw is not None:
        uid = _uuid_or_none(cat_id_raw)
        if uid is not None and session.get(Category, uid) is not None:
            resolved_id = uid
    elif cat_name_raw is not None:
        existing = session.scalar(
            select(Category).where(Category.name.ilike(f"%{cat_name_raw}%")).limit(1)
        )
        if existing is not None:
            resolved_id = existing.id
        elif "item_group:create" in permission_service.current_permissions(principal):
            created = create_category(
                session,
                principal=principal,
                permission_service=permission_service,
                payload=CategoryCreatePayload(name=cat_name_raw, parent_id=None),
                idempotency_key=None,
                request_id=None,
            )
            resolved_id = UUID(str(created["id"]))
    return resolved_id


def execute_controlled_action(
    session: Session,
    *,
    catalog: OntologyCatalog,
    principal: Principal,
    permission_service: PermissionService,
    run_id: UUID,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """全权限受控动作执行: Critical禁用, 中风险支持24h撤销直达并跳转, 高风险/写账进审批."""
    action_id = arg_text(arguments, "action")
    if action_id is None:
        raise ValueError("crosserp_execute 缺少必填参数 action")

    action_def = catalog.action_by_id.get(action_id)
    is_critical = any(action_id.startswith(prefix) for prefix in _CRITICAL_ACTION_PREFIXES) or (
        action_def is not None
        and ("极高" in action_def.risk_tier or "critical" in action_def.risk_tier.casefold())
    )
    if is_critical:
        return {
            "ok": False,
            "blocked": True,
            "action": action_id,
            "riskTier": "critical",
            "error": "极高风险或审批/权限/模型配置类动作严禁 AI 执行，请由具备权限的真人账号操作",
        }, []

    if action_id == "Brand.create":
        permission_service.require(principal, "brand:create")
        brand_name_raw = arg_text(arguments, "name")
        brand_name = brand_name_raw if brand_name_raw is not None else arg_text(arguments, "title")
        if brand_name is None:
            raise ValueError("执行 Brand.create 必须提供品牌名称 name")
        created = BrandService(session, permission_service).create(
            principal=principal,
            payload=BrandCreateRequest(name=brand_name),
            idempotency_key=None,
            request_id=None,
            tool_call_id=None,
        )
        brand_id = str(created["id"])
        undo_id = (
            str(created["undoId"])
            if "undoId" in created and created["undoId"] is not None
            else None
        )
        href = f"/catalog/brands?q={brand_name}"
        return {
            "ok": True,
            "mode": "executed_with_24h_undo",
            "action": action_id,
            "brandId": brand_id,
            "name": brand_name,
            "undoId": undo_id,
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": f"品牌管理 · 已创建品牌 {brand_name}",
                "keyword": brand_name,
                "selectedId": brand_id,
            },
            "message": f"已创建品牌「{brand_name}」（中风险动作已登记 24 小时一键撤销记录）",
        }, [
            _cite(
                "brand",
                brand_id,
                "name",
                brand_name,
                entity_label="品牌",
                label=brand_name,
                summary="状态: 启用",
                href=href,
            )
        ]

    if action_id == "Category.create":
        permission_service.require(principal, "item_group:create")
        cat_name_raw = arg_text(arguments, "name")
        cat_name = cat_name_raw if cat_name_raw is not None else arg_text(arguments, "title")
        if cat_name is None:
            raise ValueError("执行 Category.create 必须提供类目名称 name")
        created = create_category(
            session,
            principal=principal,
            permission_service=permission_service,
            payload=CategoryCreatePayload(name=cat_name, parent_id=None),
            idempotency_key=None,
            request_id=None,
        )
        cat_id = str(created["id"])
        undo_id = (
            str(created["undoId"])
            if "undoId" in created and created["undoId"] is not None
            else None
        )
        href = f"/catalog/categories?q={cat_name}"
        return {
            "ok": True,
            "mode": "executed_with_24h_undo",
            "action": action_id,
            "categoryId": cat_id,
            "name": cat_name,
            "undoId": undo_id,
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": f"商品类目 · 已创建 {cat_name}",
                "keyword": cat_name,
                "selectedId": cat_id,
            },
            "message": f"已创建类目「{cat_name}」",
        }, [
            _cite(
                "category",
                cat_id,
                "name",
                cat_name,
                entity_label="商品类目",
                label=cat_name,
                href=href,
            )
        ]

    if action_id == "Sku.create":
        permission_service.require(principal, "item:create")
        internal_sku = arg_text(arguments, "internalSku")
        if internal_sku is None:
            internal_sku = arg_text(arguments, "sku")
        title_raw = arg_text(arguments, "title")
        title = title_raw if title_raw is not None else arg_text(arguments, "name")
        if internal_sku is None or title is None:
            raise ValueError("执行 Sku.create 必须提供 internalSku 和 title")
        platform_sku_raw = arg_text(arguments, "platformSku")
        platform_sku = platform_sku_raw if platform_sku_raw is not None else internal_sku
        title_en = arg_text(arguments, "titleEn")

        store_id = cast(UUID | None, None)
        store_text = arg_text(arguments, "store")
        if store_text is None:
            store_text = arg_text(arguments, "storeId")
        if store_text is not None:
            st_row = _resolve_store_filter(
                session, store_text, permission_service.store_scope(principal, "Sku")
            )
            if st_row is None:
                raise LookupError(f"未找到可见店铺: {store_text}")
            store_id = st_row.id

        resolved_brand_id = _resolve_or_create_brand_id(
            session,
            principal=principal,
            permission_service=permission_service,
            brand_id_raw=arg_text(arguments, "brandId"),
            brand_name_raw=arg_text(arguments, "brandName"),
        )
        resolved_category_id = _resolve_or_create_category_id(
            session,
            principal=principal,
            permission_service=permission_service,
            cat_id_raw=arg_text(arguments, "categoryId"),
            cat_name_raw=arg_text(arguments, "categoryName"),
        )
        active_val = (
            bool(arguments["active"])
            if "active" in arguments and arguments["active"] is not None
            else True
        )
        unit_cost_text = arg_text(arguments, "unitCost")
        if unit_cost_text is not None:
            permission_service.require(principal, "item:write")
            parsed_cost = parse_amount(unit_cost_text, "us")
        else:
            parsed_cost = None

        sku_uuid = uuid4()
        payload_data: dict[str, Any] = {
            "internalSku": internal_sku,
            "platformSku": platform_sku,
            "title": title,
            "aliases": [platform_sku, internal_sku],
            "active": active_val,
        }
        if title_en is not None:
            payload_data["titleEn"] = title_en
        if store_id is not None:
            payload_data["storeId"] = str(store_id)
        if resolved_brand_id is not None:
            payload_data["brandId"] = str(resolved_brand_id)
        if resolved_category_id is not None:
            payload_data["categoryId"] = str(resolved_category_id)
        uom_text = arg_text(arguments, "uom")
        if uom_text is not None:
            payload_data["uom"] = uom_text
        hs_text = arg_text(arguments, "hsCode")
        if hs_text is not None:
            payload_data["hsCode"] = hs_text

        def create_sku_work() -> dict[str, Any]:
            ensure_store_allowed(principal, store_id, permission_service)
            out_dict = create_sku(session, payload_data, sku_id=sku_uuid)[1]
            if parsed_cost is not None:
                now_utc = datetime.now(UTC)
                session.add(
                    SkuCost(
                        id=uuid4(),
                        internal_sku=internal_sku,
                        valid_from=now_utc,
                        valid_to=None,
                        unit_cost=parsed_cost,
                        currency=arg_text(arguments, "currency")
                        if arg_text(arguments, "currency") is not None
                        else "USD",
                        freight_per_unit=Decimal("0.0000"),
                        source_batch_id=None,
                        period=now_utc.strftime("%Y-%m"),
                        source="manual",
                        status="effective",
                        version=1,
                        created_at=now_utc,
                        updated_at=now_utc,
                        provenance_json={"actorType": "agent"},
                    )
                )
            return out_dict

        created = make_action_dispatcher(
            session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
        ).dispatch(
            principal=principal,
            permission="item:create",
            risk_tier=RiskTier.MEDIUM,
            action="Sku.create",
            entity="Sku",
            entity_id=sku_uuid,
            payload=payload_data,
            idempotency_key=None,
            request_id=None,
            business_action=create_sku_work,
        )
        undo_id = (
            str(created["undoId"])
            if "undoId" in created and created["undoId"] is not None
            else None
        )
        href = f"/catalog/skus/{sku_uuid}"
        return {
            "ok": True,
            "mode": "executed_with_24h_undo",
            "action": action_id,
            "skuId": str(sku_uuid),
            "internalSku": internal_sku,
            "title": title,
            "undoId": undo_id,
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": f"商品详情 · {internal_sku} {title}",
                "keyword": internal_sku,
                "selectedId": str(sku_uuid),
            },
            "message": f"已创建商品「{internal_sku} · {title}」（已登记 24 小时一键撤销记录）",
        }, [
            _cite(
                "sku",
                str(sku_uuid),
                "internal_sku",
                internal_sku,
                entity_label="商品 SKU",
                label=f"{internal_sku} · {title}",
                summary=f"平台编码 {platform_sku} · 已立即建档生效",
                href=href,
            )
        ]

    if action_id == "Sku.update":
        permission_service.require(principal, "item:write")
        sku_scope = permission_service.store_scope(principal, "Sku")
        target_sku = cast(Sku | None, None)
        target_id_text = arg_text(arguments, "targetId")
        if target_id_text is None:
            target_id_text = arg_text(arguments, "id")
        if target_id_text is not None and _uuid_or_none(target_id_text) is not None:
            target_sku = session.scalar(
                apply_store_scope(select(Sku), Sku.store_id, sku_scope).where(
                    Sku.id == _uuid_or_none(target_id_text)
                )
            )
        else:
            sku_key = arg_text(arguments, "internalSku")
            if sku_key is None:
                sku_key = arg_text(arguments, "sku")
            if sku_key is not None:
                target_sku = _match_sku_by_keyword(session, sku_scope, sku_key)
        if target_sku is None:
            raise LookupError("未找到待更新的商品 SKU")

        patch_payload: dict[str, Any] = {}
        for key in ("title", "titleEn", "platformSku", "uom", "hsCode"):
            val = arg_text(arguments, key)
            if val is not None:
                patch_payload[key] = val
        if "active" in arguments and arguments["active"] is not None:
            patch_payload["active"] = bool(arguments["active"])
        patch_brand_id = _resolve_or_create_brand_id(
            session,
            principal=principal,
            permission_service=permission_service,
            brand_id_raw=arg_text(arguments, "brandId"),
            brand_name_raw=arg_text(arguments, "brandName"),
        )
        if patch_brand_id is not None:
            patch_payload["brandId"] = str(patch_brand_id)
        patch_category_id = _resolve_or_create_category_id(
            session,
            principal=principal,
            permission_service=permission_service,
            cat_id_raw=arg_text(arguments, "categoryId"),
            cat_name_raw=arg_text(arguments, "categoryName"),
        )
        if patch_category_id is not None:
            patch_payload["categoryId"] = str(patch_category_id)
        if not patch_payload:
            raise ValueError("执行 Sku.update 至少需要提供一个可修改字段")

        target_uuid = target_sku.id

        def update_sku_work() -> dict[str, Any]:
            return update_sku(
                session,
                target_uuid,
                patch_payload,
                principal=principal,
                permission_service=permission_service,
            )

        updated = make_action_dispatcher(
            session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
        ).dispatch(
            principal=principal,
            permission="item:write",
            risk_tier=RiskTier.MEDIUM,
            action="Sku.update",
            entity="Sku",
            entity_id=target_uuid,
            payload=patch_payload,
            idempotency_key=None,
            request_id=None,
            business_action=update_sku_work,
        )
        href = f"/catalog/skus/{target_uuid}"
        return {
            "ok": True,
            "mode": "executed_with_24h_undo",
            "action": action_id,
            "skuId": str(target_uuid),
            "internalSku": target_sku.internal_sku,
            "undoId": (
                str(updated["undoId"])
                if "undoId" in updated and updated["undoId"] is not None
                else None
            ),
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": f"商品详情 · {target_sku.internal_sku}",
                "keyword": target_sku.internal_sku,
                "selectedId": str(target_uuid),
            },
            "message": f"已更新商品「{target_sku.internal_sku}」",
        }, [
            _cite(
                "sku",
                str(target_uuid),
                "internal_sku",
                target_sku.internal_sku,
                entity_label="商品 SKU",
                label=f"{target_sku.internal_sku} · {target_sku.title}",
                href=href,
            )
        ]

    if action_id == "Warehouse.create":
        permission_service.require(principal, "warehouse:create")
        wh_name_raw = arg_text(arguments, "name")
        wh_name = wh_name_raw if wh_name_raw is not None else arg_text(arguments, "title")
        kind_raw = arg_text(arguments, "kind")
        country_raw = arg_text(arguments, "country")
        if wh_name is None:
            raise ValueError("执行 Warehouse.create 必须提供仓库名称 name")
        created = create_warehouse(
            session,
            principal,
            WarehouseCreateRequest(
                name=wh_name,
                kind="domestic" if kind_raw is None else kind_raw,
                country="CN" if country_raw is None else country_raw,
                owner=arg_text(arguments, "owner"),
            ),
            permission_service=permission_service,
            idempotency_key=None,
            request_id=None,
            tool_call_id=None,
        )
        wh_id = str(created["id"])
        href = f"/inventory/warehouses?q={wh_name}"
        return {
            "ok": True,
            "mode": "executed_with_24h_undo",
            "action": action_id,
            "warehouseId": wh_id,
            "name": wh_name,
            "undoId": (
                str(created["undoId"])
                if "undoId" in created and created["undoId"] is not None
                else None
            ),
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": f"仓库管理 · 已创建 {wh_name}",
                "keyword": wh_name,
                "selectedId": wh_id,
            },
            "message": f"已创建仓库「{wh_name}」",
        }, [
            _cite(
                "warehouse",
                wh_id,
                "name",
                wh_name,
                entity_label="仓库",
                label=wh_name,
                href=href,
            )
        ]

    if action_id == "Supplier.create":
        permission_service.require(principal, "supplier:create")
        sup_name_raw = arg_text(arguments, "name")
        sup_name = sup_name_raw if sup_name_raw is not None else arg_text(arguments, "title")
        if sup_name is None:
            raise ValueError("执行 Supplier.create 必须提供供应商名称 name")
        curr_raw = arg_text(arguments, "currency")
        created = create_supplier(
            session,
            principal,
            SupplierCreateInput(
                name=sup_name,
                currency="CNY" if curr_raw is None else curr_raw.upper(),
            ),
            permission_service=permission_service,
            idempotency_key=None,
            request_id=None,
            tool_call_id=None,
        )
        app_id = (
            str(created["approvalId"])
            if "approvalId" in created and created["approvalId"] is not None
            else None
        )
        href = f"/approvals/{app_id}" if app_id is not None else "/procurement/suppliers"
        return {
            "ok": True,
            "mode": "submitted_for_approval",
            "action": action_id,
            "name": sup_name,
            "approvalId": app_id,
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": f"新建供应商待审批 · {sup_name}",
                "keyword": sup_name,
                "selectedId": app_id,
            },
            "message": f"供应商「{sup_name}」属于高风险主数据，已提交审批单并等待确认生效。",
        }, []

    if action_id == "PurchaseOrder.create":
        permission_service.require(principal, "purchase_order:create")
        sup_name = arg_text(arguments, "supplierName")
        sup_id_arg = arg_text(arguments, "supplierId")
        sup_row = cast(Supplier | None, None)
        if sup_id_arg is not None and _uuid_or_none(sup_id_arg) is not None:
            sup_row = session.get(Supplier, _uuid_or_none(sup_id_arg))
        elif sup_name is not None:
            sup_row = session.scalar(
                select(Supplier).where(Supplier.name.ilike(f"%{sup_name}%")).limit(1)
            )
        if sup_row is None:
            raise ValueError(
                "执行 PurchaseOrder.create 未找到匹配供应商，请指定 supplierName 或 supplierId"
            )

        wh_id_arg = arg_text(arguments, "warehouseId")
        wh_name = arg_text(arguments, "warehouseName")
        wh_id_val = cast(str | None, None)
        if wh_id_arg is not None and _uuid_or_none(wh_id_arg) is not None:
            wh_id_val = wh_id_arg
        elif wh_name is not None:
            wh_row = session.scalar(
                select(Warehouse)
                .where(Warehouse.kind != "transit", Warehouse.name.ilike(f"%{wh_name}%"))
                .limit(1)
            )
            if wh_row is not None:
                wh_id_val = str(wh_row.id)
        if wh_id_val is None:
            default_wh = session.scalar(
                select(Warehouse).where(Warehouse.kind != "transit").limit(1)
            )
            if default_wh is not None:
                wh_id_val = str(default_wh.id)

        sku_code = arg_text(arguments, "internalSku")
        if sku_code is None:
            sku_code = arg_text(arguments, "sku")
        qty_raw = arguments["qty"] if "qty" in arguments and arguments["qty"] is not None else 10
        unit_price_raw = arg_text(arguments, "unitPrice")
        unit_price_str = "50.00" if unit_price_raw is None else unit_price_raw
        if sku_code is None:
            raise ValueError("执行 PurchaseOrder.create 必须提供 internalSku、qty 与 unitPrice")

        curr_raw = arg_text(arguments, "currency")
        po_currency = sup_row.currency if curr_raw is None else curr_raw.upper()
        po_curr_lit = cast(Literal["CNY", "USD", "EUR", "GBP", "JPY"], po_currency)
        expected_at = datetime.now(UTC) + timedelta(days=7)
        created = create_purchase_order(
            session,
            principal,
            PurchaseOrderCreateInput(
                supplierId=str(sup_row.id),
                warehouseId=wh_id_val,
                currency=po_curr_lit,
                rate=None if po_currency == "CNY" else "7.18",
                lines=[
                    PurchaseOrderLineInput(
                        internalSku=sku_code,
                        qty=int(qty_raw),
                        unitPrice=unit_price_str,
                        expectedAt=expected_at,
                    )
                ],
            ),
            permission_service=permission_service,
            idempotency_key=None,
            request_id=None,
            tool_call_id=None,
        )
        po_id = str(created["id"])
        href = f"/procurement/orders/{po_id}"
        return {
            "ok": True,
            "mode": "executed_with_24h_undo",
            "action": action_id,
            "purchaseOrderId": po_id,
            "undoId": (
                str(created["undoId"])
                if "undoId" in created and created["undoId"] is not None
                else None
            ),
            "uiAction": {
                "type": "navigate",
                "href": href,
                "title": f"采购单详情 · {sku_code} × {qty_raw}",
                "keyword": sku_code,
                "selectedId": po_id,
            },
            "message": f"已为供应商「{sup_row.name}」创建采购单草稿（{sku_code} × {qty_raw}）。",
        }, [
            _cite(
                "purchase_order",
                po_id,
                "total_amount",
                str(created["totalAmount"]) if "totalAmount" in created else unit_price_str,
                entity_label="采购订单",
                label=f"{sup_row.name} · {sku_code}",
                href=href,
            )
        ]

    permission_service.require(principal, "agent_suggestion:create")
    effective_uid = principal.effective_user_id
    if effective_uid is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要有效登录主体", status_code=401)

    title_raw = arg_text(arguments, "title")
    title = title_raw if title_raw is not None else f"AI 提案：{action_id}"
    summary_raw = arg_text(arguments, "summary")
    summary = "" if summary_raw is None else summary_raw
    module_raw = arg_text(arguments, "module")
    module = (
        module_raw
        if module_raw is not None
        else (action_id.split(".")[0].casefold() if "." in action_id else "agent")
    )
    target_type_raw = arg_text(arguments, "targetType")
    target_type = target_type_raw if target_type_raw is not None else action_id
    target_id_raw = arg_text(arguments, "targetId")
    target_id = "" if target_id_raw is None else target_id_raw
    amount_text = arg_text(arguments, "amount")
    currency = arg_text(arguments, "currency")

    sug_id = uuid4()
    now = datetime.now(UTC)
    payload_json: dict[str, Any] = {
        "origin": "agent",
        "action": action_id,
        "title": title,
        "summary": summary,
        "targetType": target_type,
        "targetId": target_id,
    }
    if amount_text is not None:
        payload_json["amount"] = amount_text
    if currency is not None:
        payload_json["currency"] = currency

    evidence_json: list[dict[str, Any]] = (
        [{"targetType": target_type, "targetId": target_id, "origin": "agent"}] if target_id else []
    )
    sug = AgentSuggestion(
        id=sug_id,
        agent_run_id=run_id,
        kind=action_id[:64],
        module=module[:32],
        autonomy_level="L2",
        confidence="medium",
        status="submitted",
        payload_json=payload_json,
        evidence_json=evidence_json,
        on_behalf_of=effective_uid,
        approval_id=None,
        undo_id=None,
        undo_deadline=now + timedelta(hours=24),
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(sug)
    session.flush()

    approval = ApprovalGatewayImpl(session).submit(
        principal=principal,
        entity="AgentSuggestion",
        action=action_id,
        payload=payload_json,
        risk_tier="high",
        approval_type="agent_suggestion",
        target_id=str(sug_id),
        effect={
            "action": "AgentSuggestion.execute",
            "suggestionId": str(sug_id),
            "origin": "agent",
            "executed": False,
        },
        request_id=None,
    )
    sug.approval_id = approval.approval_id
    session.flush()

    DefaultAuditRecorder(session).record(
        principal=principal,
        entity="AgentSuggestion",
        action="AgentSuggestion.create",
        diff={
            "before": None,
            "after": {
                "id": str(sug_id),
                "action": action_id,
                "approvalId": str(approval.approval_id),
                "status": "submitted",
            },
        },
        request_id=None,
        tool_call_id=None,
    )
    return {
        "ok": True,
        "mode": "suggestion_submitted_for_approval",
        "action": action_id,
        "suggestionId": str(sug_id),
        "approvalId": str(approval.approval_id),
        "approvalState": approval.state,
        "title": title,
        "uiAction": {
            "type": "navigate",
            "href": "/approvals/agent-suggestions",
            "title": f"智能体建议 · {title}",
            "keyword": title,
            "selectedId": str(sug_id),
        },
        "message": (
            "已提交为智能体待审批建议并关联审批单，"
            "未直接修改正式账务或业务主表，请在审批中心确认后生效。"
        ),
    }, [
        _cite(
            "agent_suggestion",
            str(sug_id),
            "status",
            "submitted",
            entity_label="智能体建议",
            label=title,
            summary=f"状态: {approval.state}",
            href="/approvals/agent-suggestions",
        )
    ]


def read_uploaded_thread_file(
    uploads_dir: Path,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """受控分页读取当前会话上传目录中的文本或自动转换后 Markdown 文档（防路径穿越）。"""
    raw_name = arg_text(arguments, "filename")
    if raw_name is None:
        raise ValueError("crosserp_upload_read 缺少必填参数 filename")
    if ".." in raw_name or "\x00" in raw_name:
        raise ValueError(f"非法附件文件名: {raw_name}")
    normalized = raw_name.strip().replace("\\", "/")
    for prefix in ("/mnt/user-data/uploads/", "/mnt/user-data/", "uploads/"):
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix) :]
            break
    cleaned_name = Path(normalized).name
    if cleaned_name != normalized or not cleaned_name or "/" in normalized:
        raise ValueError(f"非法附件文件名: {raw_name}")

    start_raw = (
        arguments["startLine"]
        if "startLine" in arguments and arguments["startLine"] is not None
        else 1
    )
    end_raw = (
        arguments["endLine"] if "endLine" in arguments and arguments["endLine"] is not None else 120
    )
    if type(start_raw) is bool or type(end_raw) is bool:
        raise ValueError("startLine/endLine 不能为布尔值")
    start_line = max(int(start_raw), 1)
    end_line = max(int(end_raw), start_line)
    if end_line - start_line + 1 > 200:
        end_line = start_line + 199

    resolved_root = uploads_dir.resolve()
    candidate = (resolved_root / cleaned_name).resolve()
    if resolved_root not in candidate.parents or not candidate.is_file():
        avail = (
            sorted(p.name for p in resolved_root.iterdir() if p.is_file())[:10]
            if resolved_root.is_dir()
            else []
        )
        avail_hint = f"（可用文件: {', '.join(avail)}）" if avail else ""
        raise ValueError(f"当前会话未找到上传文件: {cleaned_name}{avail_hint}")

    target_path = candidate
    source_used = cleaned_name
    if candidate.suffix.lower() in {".xlsx", ".xls", ".pdf", ".docx", ".doc", ".pptx", ".ppt"}:
        md_companion = (resolved_root / candidate.with_suffix(".md").name).resolve()
        if resolved_root in md_companion.parents and md_companion.is_file():
            target_path = md_companion
            source_used = md_companion.name

    raw_text = target_path.read_text(encoding="utf-8", errors="replace")
    all_lines = raw_text.splitlines()
    total_lines = len(all_lines)
    slice_lines = all_lines[start_line - 1 : end_line]
    numbered = [
        f"L{idx}: {line_text}" for idx, line_text in enumerate(slice_lines, start=start_line)
    ]
    has_more = end_line < total_lines
    return {
        "ok": True,
        "filename": cleaned_name,
        "readSource": source_used,
        "totalLines": total_lines,
        "startLine": start_line,
        "endLine": min(end_line, total_lines),
        "hasMore": has_more,
        "nextStartLine": end_line + 1 if has_more else None,
        "content": "\n".join(numbered),
    }, [
        _cite(
            "uploaded_file",
            cleaned_name,
            "lines",
            f"{start_line}-{min(end_line, total_lines)}/{total_lines}",
            entity_label="会话附件",
            label=cleaned_name,
            summary=f"已读取第 {start_line}-{min(end_line, total_lines)} 行（共 {total_lines} 行）",
        )
    ]
