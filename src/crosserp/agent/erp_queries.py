"""Agent 进程内全业务域确定性查询、血缘追溯与受控动作执行辅助。"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode
from crosserp.api.schemas import BrandCreateRequest
from crosserp.approval.gateway import ApprovalGatewayImpl
from crosserp.auth.roles import Role
from crosserp.catalog.brand import BrandService
from crosserp.db.schema import (
    AgentSuggestion,
    Approval,
    AuditLog,
    Brand,
    ImportBatch,
    Issue,
    KbPage,
    KbQaPair,
    KbSpace,
    Listing,
    OrderLine,
    ProfitSnapshot,
    PurchaseOrder,
    ReconRun,
    SalesOrder,
    Settlement,
    SettlementLine,
    Sku,
    StockBalance,
    Store,
    Supplier,
    Voucher,
    VoucherLine,
    Warehouse,
)
from crosserp.iam.scope import AllStores, StoreScope, apply_store_scope
from crosserp.ontology.catalog import OntologyCatalog
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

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
    if isinstance(raw, bool):
        raise ValueError("limit 不能为布尔值")
    parsed = int(raw)
    if parsed < 1 or parsed > max_value:
        raise ValueError(f"limit 必须在 1 到 {max_value} 之间")
    return parsed


def _uuid_or_none(raw: str) -> UUID | None:
    cleaned = raw.strip()
    return UUID(cleaned) if _UUID_RE.fullmatch(cleaned) is not None else None


def _money_str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _cite(table: str, row_id: str, field: str, value: object) -> dict[str, Any]:
    return {
        "table": table,
        "id": row_id,
        "field": field,
        "value": "" if value is None else str(value),
    }


def _resolve_store_filter(
    session: Session, store_text: str, scope: StoreScope
) -> Store | None:
    stmt = apply_store_scope(select(Store), Store.id, scope)
    uid = _uuid_or_none(store_text)
    stmt = stmt.where(Store.id == uid) if uid is not None else stmt.where(Store.name == store_text)
    return cast(Store | None, session.scalar(stmt))


def _scoped_store_ids(scope: StoreScope) -> frozenset[UUID] | None:
    return None if isinstance(scope, AllStores) else scope


def query_overview(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询跨模块经营、对账与审批概览。"""
    scope = permission_service.store_scope(principal, "Store")
    stores = list(session.scalars(apply_store_scope(select(Store), Store.id, scope)))
    recon_rows = list(
        session.scalars(
            apply_store_scope(select(ReconRun), ReconRun.store_id, scope)
            .order_by(ReconRun.started_at.desc())
            .limit(10)
        )
    )
    open_issues_count = int(
        session.scalar(
            select(func.count()).select_from(Issue).where(Issue.status == "open")
        )
        or 0
    )
    profit_count = int(
        session.scalar(
            select(func.count()).select_from(
                apply_store_scope(select(ProfitSnapshot), ProfitSnapshot.store_id, scope).subquery()
            )
        )
        or 0
    )
    pending_approvals = int(
        session.scalar(
            select(func.count()).select_from(Approval).where(Approval.state == "pending")
        )
        or 0
    )
    import_count = int(session.scalar(select(func.count()).select_from(ImportBatch)) or 0)
    store_name_by_id = {s.id: s.name for s in stores}
    latest_recons = [
        {
            "id": str(r.id),
            "store": (
                store_name_by_id[r.store_id]
                if r.store_id in store_name_by_id
                else str(r.store_id)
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
        _cite("recon_run", str(r.id), "groups_matched", str(r.groups_matched))
        for r in recon_rows[:5]
    ]
    return {
        "stores": [
            {"id": str(s.id), "name": s.name, "platform": s.platform, "currency": s.currency}
            for s in stores
        ],
        "latestReconRuns": latest_recons,
        "openIssuesCount": open_issues_count,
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
    cites = [_cite("store", str(s.id), "name", s.name) for s in stores]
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
    cites = [_cite("recon_run", str(r.id), "groups_matched", str(r.groups_matched)) for r in rows]
    return {"items": items}, cites


def query_profit_list(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    store_name: str | None,
    period: str | None,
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
            "store": stores[r.store_id] if r.store_id in stores else str(r.store_id),
            "period": r.period,
            "internalSku": r.internal_sku,
            "revenue": _money_str(r.revenue),
            "fees": _money_str(r.fees),
            "refunds": _money_str(r.refunds),
            "profit": _money_str(r.profit),
            "currency": r.currency,
            "status": r.status,
        }
        for r in rows
    ]
    cites = [_cite("profit_snapshot", str(r.id), "profit", _money_str(r.profit)) for r in rows]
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
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """查询可见店铺的销售订单与平台订单行。"""
    scope = permission_service.store_scope(principal, "SalesOrder")
    so_stmt = apply_store_scope(select(SalesOrder), SalesOrder.store_id, scope)
    ol_stmt = apply_store_scope(select(OrderLine), OrderLine.store_id, scope)
    if store_name is not None:
        store_row = _resolve_store_filter(session, store_name, scope)
        if store_row is None:
            raise LookupError(f"未找到可见店铺: {store_name}")
        so_stmt = so_stmt.where(SalesOrder.store_id == store_row.id)
        ol_stmt = ol_stmt.where(OrderLine.store_id == store_row.id)
    if order_no is not None:
        so_stmt = so_stmt.where(SalesOrder.order_no.ilike(f"%{order_no}%"))
        ol_stmt = ol_stmt.where(OrderLine.platform_order_id.ilike(f"%{order_no}%"))
    if status is not None:
        so_stmt = so_stmt.where(SalesOrder.status == status)
    if sku is not None:
        ol_stmt = ol_stmt.where(OrderLine.platform_sku.ilike(f"%{sku}%"))

    sales_orders = list(
        session.scalars(so_stmt.order_by(SalesOrder.ordered_at.desc()).limit(limit))
    )
    order_lines = list(
        session.scalars(ol_stmt.order_by(OrderLine.order_date.desc()).limit(limit))
    )
    so_items = [
        {
            "id": str(o.id),
            "orderNo": o.order_no,
            "status": o.status,
            "fulfillment": o.fulfillment,
            "orderedAt": o.ordered_at.isoformat(),
            "currency": o.currency,
            "refundAmount": _money_str(o.refund_amount_minor),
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
    cites = [
        _cite("order_line", str(line.id), "item_price", _money_str(line.item_price))
        for line in order_lines[:10]
    ]
    cites.extend(_cite("sales_order", str(o.id), "order_no", o.order_no) for o in sales_orders[:10])
    return {"salesOrders": so_items, "orderLines": ol_items}, cites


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
        cites = [_cite("settlement", str(row.id), "total", _money_str(row.total))]
        cites.extend(
            _cite("settlement_line", str(ln.id), "amount", _money_str(ln.amount))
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
    cites = [_cite("settlement", str(r.id), "total", _money_str(r.total)) for r in rows]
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
            _cite("voucher", str(row.id), "total_debit", _money_str(row.total_debit)),
            _cite("voucher", str(row.id), "total_credit", _money_str(row.total_credit)),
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
    cites = [_cite("voucher", str(v.id), "total_debit", _money_str(v.total_debit)) for v in rows]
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
    cites = [_cite("approval", str(a.id), "state", a.state) for a in approvals[:10]]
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
    """查询商品 SKU、品牌与在售 Listing。"""
    scope = permission_service.store_scope(principal, "Sku")
    sku_stmt = apply_store_scope(select(Sku), Sku.store_id, scope)
    listing_stmt = apply_store_scope(select(Listing), Listing.store_id, scope)
    brand_stmt = select(Brand)
    if q is not None:
        pat = f"%{q}%"
        sku_stmt = sku_stmt.where(
            or_(Sku.internal_sku.ilike(pat), Sku.platform_sku.ilike(pat), Sku.title.ilike(pat))
        )
        listing_stmt = listing_stmt.where(
            or_(Listing.platform_sku.ilike(pat), Listing.asin.ilike(pat))
        )
        brand_stmt = brand_stmt.where(Brand.name.ilike(pat))
    skus = list(session.scalars(sku_stmt.order_by(Sku.internal_sku.asc()).limit(limit)))
    brands = list(session.scalars(brand_stmt.order_by(Brand.name.asc()).limit(limit)))
    listings = list(session.scalars(listing_stmt.order_by(Listing.platform_sku.asc()).limit(limit)))
    cites = [_cite("sku", str(s.id), "internal_sku", s.internal_sku) for s in skus[:10]]
    return {
        "skus": [
            {
                "id": str(s.id),
                "internalSku": s.internal_sku,
                "platformSku": s.platform_sku,
                "title": s.title,
                "active": s.active,
            }
            for s in skus
        ],
        "brands": [{"id": str(b.id), "name": b.name, "active": b.active} for b in brands],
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
    """查询仓库与当前 SKU 库存结存。"""
    warehouses = list(
        session.scalars(select(Warehouse).order_by(Warehouse.name.asc()).limit(limit))
    )
    wh_names = {w.id: w.name for w in warehouses}
    bal_stmt = select(StockBalance)
    if q is not None:
        bal_stmt = bal_stmt.where(StockBalance.internal_sku.ilike(f"%{q}%"))
    balances = list(
        session.scalars(bal_stmt.order_by(StockBalance.internal_sku.asc()).limit(limit))
    )
    cites = [_cite("stock_balance", str(b.id), "on_hand", str(b.on_hand)) for b in balances[:10]]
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
        _cite("purchase_order", str(po.id), "total_amount", _money_str(po.total_amount))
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
    cites = [_cite("kb_page", str(p.id), "title", p.title) for p in pages[:5]]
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
    """预演动作权限校验、风险档与 AI 执行策略。"""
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
            cites.append(_cite("import_batch", str(batch.id), "file_name", batch.file_name))

        issue = session.get(Issue, parsed)
        if issue is not None:
            provenance["issue"] = {
                "id": str(issue.id),
                "kind": issue.kind,
                "status": issue.status,
                "detail": issue.detail_json,
            }
            cites.append(_cite("issue", str(issue.id), "kind", issue.kind))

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
                _cite("settlement", str(settlement.id), "external_id", settlement.external_id)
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
                _cite("recon_run", str(recon.id), "rule_set_version", recon.rule_set_version)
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


def execute_controlled_action(
    session: Session,
    *,
    catalog: OntologyCatalog,
    principal: Principal,
    permission_service: PermissionService,
    run_id: UUID,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """受控进程内动作执行: Critical 禁用, Brand.create 中风险直达带 24h 撤销, 写账类生建议进审批."""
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
        return {
            "ok": True,
            "mode": "executed_with_24h_undo",
            "action": action_id,
            "brandId": brand_id,
            "name": brand_name,
            "undoId": undo_id,
            "message": f"已创建品牌「{brand_name}」（中风险动作已登记 24 小时一键撤销记录）",
        }, [_cite("brand", brand_id, "name", brand_name)]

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
        [{"targetType": target_type, "targetId": target_id, "origin": "agent"}]
        if target_id
        else []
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
        "message": (
            "已提交为智能体待审批建议并关联审批单，"
            "未直接修改正式账务或业务主表，请在审批中心确认后生效。"
        ),
    }, [_cite("agent_suggestion", str(sug_id), "status", "submitted")]
