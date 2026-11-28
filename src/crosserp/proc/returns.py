"""采购退货领域服务及请求模型。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import String, exists, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    Approval,
    EntityVersion,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    PurchaseReturn,
    PurchaseReturnLine,
    Warehouse,
)
from crosserp.iam.scope import (
    AllWarehouses,
    WarehouseScope,
    apply_warehouse_scope,
    warehouse_contains,
)
from crosserp.inv.posting import post_stock_movement
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.proc.orders import (
    has_pending_po_submit_approval,
    load_po_lines,
    purchase_order_detail_dict,
)

_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")

_RETURN_SORT_COLUMNS: dict[str, Any] = {
    "id": PurchaseReturn.id,
    "poId": PurchaseReturn.po_id,
    "supplierId": PurchaseReturn.supplier_id,
    "warehouseId": PurchaseReturn.warehouse_id,
    "status": PurchaseReturn.status,
    "confirmedAt": PurchaseReturn.confirmed_at,
    "currency": PurchaseReturn.currency,
    "totalAmount": PurchaseReturn.total_amount,
    "baseTotalAmount": PurchaseReturn.base_total_amount,
    "version": PurchaseReturn.version,
    "createdAt": PurchaseReturn.created_at,
    "updatedAt": PurchaseReturn.updated_at,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _round_half_up_fraction(value: Fraction) -> int:
    """对任意 Fraction 执行纯整数四舍五入 (ROUND_HALF_UP)."""
    sign = -1 if value < 0 else 1
    abs_val = abs(value)
    quotient, remainder = divmod(abs_val.numerator, abs_val.denominator)
    if remainder * 2 >= abs_val.denominator:
        quotient += 1
    return sign * quotient


class PurchaseReturnLineInput(CamelModel):
    """新建采购退货明细行请求模型 (对应 OpenAPI PurchaseReturnCreateInput.lines[])."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    qty: StrictInt = Field(ge=1)

    @field_validator("internal_sku")
    @classmethod
    def validate_internal_sku(cls, value: str) -> str:
        return _strip_non_empty(value, "internalSku")


class PurchaseReturnCreateInput(CamelModel):
    """新建采购退货草稿请求模型 (对应 OpenAPI PurchaseReturnCreateInput)."""

    po_id: StrictStr = Field(alias="poId", min_length=1, max_length=64)
    warehouse_id: StrictStr = Field(alias="warehouseId", min_length=1, max_length=64)
    purchase_order_expected_version: StrictInt = Field(alias="purchaseOrderExpectedVersion", ge=0)
    lines: list[PurchaseReturnLineInput] = Field(min_length=1)

    @field_validator("po_id")
    @classmethod
    def validate_po_id(cls, value: str) -> str:
        return _strip_non_empty(value, "poId")

    @field_validator("warehouse_id")
    @classmethod
    def validate_warehouse_id(cls, value: str) -> str:
        return _strip_non_empty(value, "warehouseId")

    @field_validator("lines")
    @classmethod
    def validate_unique_skus(
        cls, value: list[PurchaseReturnLineInput]
    ) -> list[PurchaseReturnLineInput]:
        seen: set[str] = set()
        for line in value:
            if line.internal_sku in seen:
                raise ValueError("lines 中 internalSku 不得重复")
            seen.add(line.internal_sku)
        return value


class PurchaseReturnConfirmInput(CamelModel):
    """采购退货确认请求模型 (对应 OpenAPI ActionInput, 强制显式提供 expectedVersion)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_proc_scopes(
    principal: Principal, permission_service: PermissionService, entity: str
) -> WarehouseScope:
    """触发店铺与仓库范围校验, 确保未实现维度立即拒绝 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    permission_service.store_scope(principal, entity)
    return permission_service.warehouse_scope(principal, entity)


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _parse_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _require_return_write_scope(
    w_scope: WarehouseScope,
    *,
    warehouse_id: UUID,
    po_warehouse_id: UUID | None,
) -> None:
    if isinstance(w_scope, AllWarehouses):
        return
    if len(w_scope) == 0:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if not warehouse_contains(w_scope, warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if po_warehouse_id is not None and not warehouse_contains(w_scope, po_warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)


def _assert_return_warehouse_valid(warehouse: Warehouse) -> None:
    if warehouse.id == TRANSIT_WAREHOUSE_ID or warehouse.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "退货仓库不得指定在途类型仓库",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )


def _load_po(session: Session, po_id: UUID, *, lock: bool) -> PurchaseOrder:
    stmt = select(PurchaseOrder).where(PurchaseOrder.id == po_id)
    if lock and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    po = session.scalar(stmt)
    if po is None:
        raise not_found(message="采购单不存在")
    return po


def _load_po_lines(session: Session, po_id: UUID, *, lock: bool) -> list[PurchaseOrderLine]:
    if lock and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = (
            select(PurchaseOrderLine)
            .where(PurchaseOrderLine.po_id == po_id)
            .order_by(PurchaseOrderLine.line_no.asc(), PurchaseOrderLine.id.asc())
            .with_for_update()
        )
        return list(session.scalars(stmt))
    return load_po_lines(session, po_id)


def _load_return(session: Session, return_id: UUID, *, lock: bool) -> PurchaseReturn:
    stmt = select(PurchaseReturn).where(PurchaseReturn.id == return_id)
    if lock and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="采购退货单不存在")
    return row


def load_return_lines(session: Session, return_id: UUID, *, lock: bool) -> list[PurchaseReturnLine]:
    """按行号顺序读取采购退货单明细行."""
    stmt = (
        select(PurchaseReturnLine)
        .where(PurchaseReturnLine.return_id == return_id)
        .order_by(PurchaseReturnLine.line_no.asc(), PurchaseReturnLine.id.asc())
    )
    if lock and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    return list(session.scalars(stmt))


def _is_return_confirm_approval(row: Approval) -> bool:
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] == "PurchaseReturn.confirm"
    return False


def has_pending_return_confirm_approval(session: Session, return_id: UUID) -> bool:
    """判断采购退货单是否存在未决的 PurchaseReturn.confirm 高风险审批."""
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "PurchaseReturn",
            Approval.target_id == str(return_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    return any(_is_return_confirm_approval(item) for item in approvals)


def _draft_qty_by_po_line(
    session: Session,
    *,
    po_id: UUID,
    po_lines: Sequence[PurchaseOrderLine],
    exclude_return_id: UUID | None,
) -> dict[UUID, int]:
    result: dict[UUID, int] = {line.id: 0 for line in po_lines}
    stmt = (
        select(PurchaseReturnLine.po_line_id, func.sum(PurchaseReturnLine.qty))
        .join(PurchaseReturn, PurchaseReturn.id == PurchaseReturnLine.return_id)
        .where(
            PurchaseReturn.po_id == po_id,
            PurchaseReturn.status == "draft",
        )
    )
    if exclude_return_id is not None:
        stmt = stmt.where(PurchaseReturn.id != exclude_return_id)
    stmt = stmt.group_by(PurchaseReturnLine.po_line_id)
    for po_line_id, total_qty in session.execute(stmt):
        result[po_line_id] = 0 if total_qty is None else int(total_qty)
    return result


def _warehouse_net_returnable_by_sku(
    session: Session,
    *,
    po_id: UUID,
    warehouse_id: UUID,
    skus: Sequence[str],
    exclude_return_id: UUID | None,
) -> dict[str, int]:
    """计算指定仓库对该采购单各 SKU 已确认收货净可退余量 (已确认收货 - 已确认与草稿退货)."""
    unique_skus = sorted(set(skus))
    received_by_sku: dict[str, int] = {sku: 0 for sku in unique_skus}
    used_by_sku: dict[str, int] = {sku: 0 for sku in unique_skus}
    if not unique_skus:
        return {}

    rec_stmt = (
        select(PurchaseReceiptLine.internal_sku, func.sum(PurchaseReceiptLine.qty))
        .join(PurchaseReceipt, PurchaseReceipt.id == PurchaseReceiptLine.receipt_id)
        .where(
            PurchaseReceipt.po_id == po_id,
            PurchaseReceipt.warehouse_id == warehouse_id,
            PurchaseReceipt.status == "confirmed",
            PurchaseReceiptLine.internal_sku.in_(unique_skus),
        )
        .group_by(PurchaseReceiptLine.internal_sku)
    )
    for sku, total_qty in session.execute(rec_stmt):
        received_by_sku[str(sku)] = 0 if total_qty is None else int(total_qty)

    ret_stmt = (
        select(PurchaseReturnLine.internal_sku, func.sum(PurchaseReturnLine.qty))
        .join(PurchaseReturn, PurchaseReturn.id == PurchaseReturnLine.return_id)
        .where(
            PurchaseReturn.po_id == po_id,
            PurchaseReturn.warehouse_id == warehouse_id,
            PurchaseReturn.status.in_(("draft", "confirmed")),
            PurchaseReturnLine.internal_sku.in_(unique_skus),
        )
    )
    if exclude_return_id is not None:
        ret_stmt = ret_stmt.where(PurchaseReturn.id != exclude_return_id)
    ret_stmt = ret_stmt.group_by(PurchaseReturnLine.internal_sku)
    for sku, total_qty in session.execute(ret_stmt):
        used_by_sku[str(sku)] = 0 if total_qty is None else int(total_qty)

    return {sku: received_by_sku[sku] - used_by_sku[sku] for sku in unique_skus}


def _plan_return_allocations(
    session: Session,
    *,
    po: PurchaseOrder,
    po_lines: Sequence[PurchaseOrderLine],
    warehouse_id: UUID,
    req_lines: Sequence[PurchaseReturnLineInput],
) -> list[tuple[PurchaseOrderLine, int]]:
    """按采购行顺序分配本次退货数量, 校验 SKU 存在、PO 行可退余量及仓内净收货余量."""
    by_sku: dict[str, list[PurchaseOrderLine]] = {}
    for po_line in po_lines:
        by_sku.setdefault(po_line.internal_sku, []).append(po_line)

    draft_by_po_line = _draft_qty_by_po_line(
        session, po_id=po.id, po_lines=po_lines, exclude_return_id=None
    )
    wh_net_by_sku = _warehouse_net_returnable_by_sku(
        session,
        po_id=po.id,
        warehouse_id=warehouse_id,
        skus=[line.internal_sku for line in req_lines],
        exclude_return_id=None,
    )

    allocations: list[tuple[PurchaseOrderLine, int]] = []
    for index, req_line in enumerate(req_lines):
        if req_line.internal_sku not in by_sku:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "退货行内部 SKU 不在采购单明细中",
                details={
                    "field": "lines",
                    "index": index,
                    "internalSku": req_line.internal_sku,
                },
                status_code=422,
            )
        matching_lines = by_sku[req_line.internal_sku]
        line_avail_map: dict[UUID, int] = {}
        po_remaining_total = 0
        for po_line in matching_lines:
            draft_used = draft_by_po_line[po_line.id]
            avail = int(po_line.received_qty) - int(po_line.returned_qty) - draft_used
            line_avail_map[po_line.id] = max(0, avail)
            po_remaining_total += max(0, avail)

        wh_remaining = wh_net_by_sku[req_line.internal_sku]
        effective_remaining = min(po_remaining_total, max(0, wh_remaining))
        if int(req_line.qty) > effective_remaining:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "退货数量超过可退余量",
                details={
                    "rule": "OVER_RETURN",
                    "internalSku": req_line.internal_sku,
                    "requestedQty": int(req_line.qty),
                    "remainingQty": effective_remaining,
                },
                status_code=422,
            )

        left = int(req_line.qty)
        for po_line in matching_lines:
            avail = line_avail_map[po_line.id]
            if avail <= 0:
                continue
            alloc_qty = min(left, avail)
            allocations.append((po_line, alloc_qty))
            left -= alloc_qty
            if left == 0:
                break
    return allocations


def _validate_existing_return_capacity(
    session: Session,
    *,
    ret: PurchaseReturn,
    ret_lines: Sequence[PurchaseReturnLine],
    po: PurchaseOrder,
    po_lines: Sequence[PurchaseOrderLine],
) -> None:
    """确认时复核退货单各行仍满足 PO 行可退余量与该仓库已确认收货净量."""
    if po.status not in {"partially_received", "received"} or has_pending_po_submit_approval(
        session, po.id
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前采购单状态不允许确认退货",
            status_code=409,
        )

    po_line_by_id = {line.id: line for line in po_lines}
    draft_by_po_line = _draft_qty_by_po_line(
        session,
        po_id=po.id,
        po_lines=po_lines,
        exclude_return_id=ret.id,
    )
    wh_net_by_sku = _warehouse_net_returnable_by_sku(
        session,
        po_id=po.id,
        warehouse_id=ret.warehouse_id,
        skus=[line.internal_sku for line in ret_lines],
        exclude_return_id=ret.id,
    )

    sku_requested_totals: dict[str, int] = {line.internal_sku: 0 for line in ret_lines}
    for line in ret_lines:
        if line.po_line_id not in po_line_by_id:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "退货行关联的采购明细不存在",
                details={"poLineId": str(line.po_line_id)},
                status_code=422,
            )
        po_line = po_line_by_id[line.po_line_id]
        draft_used = draft_by_po_line[po_line.id]
        po_avail = int(po_line.received_qty) - int(po_line.returned_qty) - draft_used
        if int(line.qty) > po_avail:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "退货数量超过采购单行可退余量",
                details={
                    "rule": "OVER_RETURN",
                    "internalSku": line.internal_sku,
                    "requestedQty": int(line.qty),
                    "remainingQty": max(0, po_avail),
                },
                status_code=422,
            )
        sku_requested_totals[line.internal_sku] += int(line.qty)

    for sku, req_qty in sku_requested_totals.items():
        wh_avail = wh_net_by_sku[sku]
        if req_qty > wh_avail:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "退货数量超过该仓库已确认收货可退余量",
                details={
                    "rule": "OVER_RETURN",
                    "internalSku": sku,
                    "requestedQty": req_qty,
                    "remainingQty": max(0, wh_avail),
                },
                status_code=422,
            )


def _ensure_baseline_po_entity_version(
    session: Session,
    po: PurchaseOrder,
    po_lines: Sequence[PurchaseOrderLine],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "PurchaseOrder",
            EntityVersion.entity_id == str(po.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="PurchaseOrder",
                entity_id=str(po.id),
                version=int(po.version),
                changed_at=po.created_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="PurchaseOrder.create",
                before_json=None,
                after_json=purchase_order_detail_dict(po, po_lines, po.status),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _ensure_baseline_return_entity_version(
    session: Session,
    ret: PurchaseReturn,
    ret_lines: Sequence[PurchaseReturnLine],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "PurchaseReturn",
            EntityVersion.entity_id == str(ret.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="PurchaseReturn",
                entity_id=str(ret.id),
                version=int(ret.version),
                changed_at=ret.created_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="PurchaseReturn.create",
                before_json=None,
                after_json=purchase_return_detail_dict(ret, ret_lines),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _return_line_dict(line: PurchaseReturnLine, currency: str) -> dict[str, Any]:
    return {
        "lineNo": int(line.line_no),
        "poLineId": str(line.po_line_id),
        "internalSku": line.internal_sku,
        "qty": int(line.qty),
        "lineAmount": {
            "amountMinor": to_amount_minor(line.line_amount),
            "currency": currency,
        },
        "baseLineAmount": {
            "amountMinor": to_amount_minor(line.base_line_amount),
            "currency": "CNY",
        },
    }


def purchase_return_detail_dict(
    row: PurchaseReturn,
    lines: Sequence[PurchaseReturnLine],
) -> dict[str, Any]:
    """序列化采购退货单详情."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "version": int(row.version),
        "poId": str(row.po_id),
        "supplierId": str(row.supplier_id),
        "warehouseId": str(row.warehouse_id),
        "status": row.status,
        "currency": row.currency,
        "totalAmount": {
            "amountMinor": to_amount_minor(row.total_amount),
            "currency": row.currency,
        },
        "baseTotalAmount": {
            "amountMinor": to_amount_minor(row.base_total_amount),
            "currency": "CNY",
        },
        "lines": [_return_line_dict(line, row.currency) for line in lines],
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.confirmed_at is not None:
        record["confirmedAt"] = row.confirmed_at.astimezone(UTC).isoformat()
    return record


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (PurchaseReturn.updated_at.desc(), PurchaseReturn.id.desc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _RETURN_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _RETURN_SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        PurchaseReturn.id.desc() if descending else PurchaseReturn.id.asc(),
    )


def list_purchase_returns(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的采购退货记录."""
    permission_service.require(principal, "purchase_order:read")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseReturn")

    if isinstance(w_scope, AllWarehouses):
        statement = select(PurchaseReturn)
    elif len(w_scope) == 0:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        statement = apply_warehouse_scope(
            select(PurchaseReturn), PurchaseReturn.warehouse_id, w_scope
        )

    if q:
        needle = f"%{q.strip().casefold()}%"
        has_matching_line = exists().where(
            PurchaseReturnLine.return_id == PurchaseReturn.id,
            func.lower(PurchaseReturnLine.internal_sku).like(needle),
        )
        statement = statement.where(
            or_(
                func.lower(PurchaseReturn.status).like(needle),
                func.lower(PurchaseReturn.currency).like(needle),
                func.lower(sa_cast(PurchaseReturn.__table__.c.id, String(36))).like(needle),
                func.lower(sa_cast(PurchaseReturn.__table__.c.po_id, String(36))).like(needle),
                func.lower(sa_cast(PurchaseReturn.__table__.c.supplier_id, String(36))).like(
                    needle
                ),
                func.lower(sa_cast(PurchaseReturn.__table__.c.warehouse_id, String(36))).like(
                    needle
                ),
                has_matching_line,
            )
        )

    ordering = _resolve_ordering(sort)
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    if not rows:
        return {"items": [], "page": page, "pageSize": page_size, "total": total}

    return_ids = [row.id for row in rows]
    all_lines = list(
        session.scalars(
            select(PurchaseReturnLine)
            .where(PurchaseReturnLine.return_id.in_(return_ids))
            .order_by(
                PurchaseReturnLine.return_id.asc(),
                PurchaseReturnLine.line_no.asc(),
                PurchaseReturnLine.id.asc(),
            )
        )
    )
    lines_by_return: dict[UUID, list[PurchaseReturnLine]] = {rid: [] for rid in return_ids}
    for line in all_lines:
        lines_by_return[line.return_id].append(line)

    items = [purchase_return_detail_dict(row, lines_by_return[row.id]) for row in rows]
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_purchase_return(
    session: Session,
    principal: Principal,
    payload: PurchaseReturnCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建采购退货草稿 (medium 风险: 24h 可撤销, 草稿阶段不扣库存且不改 PO)."""
    permission_service.require(principal, "purchase_order:create")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseReturn")

    po_id = _parse_uuid(payload.po_id, message="采购单不存在")
    warehouse_id = _parse_uuid(payload.warehouse_id, message="仓库不存在")
    po = _load_po(session, po_id, lock=True)
    warehouse = session.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise not_found(message="仓库不存在")
    _assert_return_warehouse_valid(warehouse)
    _require_return_write_scope(w_scope, warehouse_id=warehouse.id, po_warehouse_id=po.warehouse_id)
    if po.warehouse_id is not None and po.warehouse_id != warehouse.id:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "退货仓库与采购单绑定仓库不一致",
            details={"field": "warehouseId", "poWarehouseId": str(po.warehouse_id)},
            status_code=422,
        )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="PurchaseReturn.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if po.status not in {"partially_received", "received"} or has_pending_po_submit_approval(
        session, po.id
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前采购单状态不允许退货",
            status_code=409,
        )
    if int(po.version) != payload.purchase_order_expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "采购单版本已变化",
            details={
                "expectedVersion": payload.purchase_order_expected_version,
                "actualVersion": int(po.version),
            },
        )

    po_lines = _load_po_lines(session, po.id, lock=True)
    allocations = _plan_return_allocations(
        session,
        po=po,
        po_lines=po_lines,
        warehouse_id=warehouse.id,
        req_lines=payload.lines,
    )

    computed_lines: list[dict[str, Any]] = []
    for line_no, (po_line, alloc_qty) in enumerate(allocations, start=1):
        po_line_minor = to_amount_minor(po_line.line_amount)
        po_line_base_minor = to_amount_minor(po_line.base_line_amount)
        line_minor = _round_half_up_fraction(Fraction(po_line_minor * alloc_qty, int(po_line.qty)))
        base_minor = _round_half_up_fraction(
            Fraction(po_line_base_minor * alloc_qty, int(po_line.qty))
        )
        computed_lines.append(
            {
                "po_line": po_line,
                "line_no": line_no,
                "internal_sku": po_line.internal_sku,
                "qty": alloc_qty,
                "line_minor": line_minor,
                "base_minor": base_minor,
            }
        )

    total_minor = sum(item["line_minor"] for item in computed_lines)
    base_total_minor = sum(item["base_minor"] for item in computed_lines)
    new_return_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = PurchaseReturn(
            id=new_return_id,
            po_id=po.id,
            supplier_id=po.supplier_id,
            warehouse_id=warehouse.id,
            status="draft",
            confirmed_at=None,
            currency=po.currency,
            total_amount=Decimal(total_minor).scaleb(-4),
            base_total_amount=Decimal(base_total_minor).scaleb(-4),
            provenance_json=_provenance(principal, "PurchaseReturn.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        line_rows: list[PurchaseReturnLine] = []
        for item in computed_lines:
            line_row = PurchaseReturnLine(
                id=uuid4(),
                return_id=new_return_id,
                po_line_id=item["po_line"].id,
                line_no=item["line_no"],
                internal_sku=item["internal_sku"],
                qty=item["qty"],
                line_amount=Decimal(item["line_minor"]).scaleb(-4),
                base_line_amount=Decimal(item["base_minor"]).scaleb(-4),
            )
            line_rows.append(line_row)
            session.add(line_row)
        session.flush()

        detail = purchase_return_detail_dict(row, line_rows)
        return {
            **detail,
            **action_audit(
                before={"poId": str(po.id), "warehouseId": str(warehouse.id)},
                after=detail,
            ),
            "undo": {
                "action": "PurchaseReturn.cancel_draft",
                "payload": {"permission": "purchase_order:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="purchase_order:create",
            risk_tier=RiskTier.MEDIUM,
            action="PurchaseReturn.create",
            entity="PurchaseReturn",
            entity_id=new_return_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_purchase_return_confirm(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    return_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    permission_service.require(principal, "purchase_order:write")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseReturn")

    ret = _load_return(session, return_id, lock=True)
    ret_lines = load_return_lines(session, ret.id, lock=True)
    po = _load_po(session, ret.po_id, lock=True)
    po_lines = _load_po_lines(session, po.id, lock=True)

    _require_return_write_scope(
        w_scope, warehouse_id=ret.warehouse_id, po_warehouse_id=po.warehouse_id
    )
    if ret.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的采购退货单可确认",
            status_code=409,
        )
    if int(ret.version) != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "采购退货单版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(ret.version)},
        )

    _validate_existing_return_capacity(
        session,
        ret=ret,
        ret_lines=ret_lines,
        po=po,
        po_lines=po_lines,
    )
    _ensure_baseline_po_entity_version(session, po, po_lines)
    po_before = purchase_order_detail_dict(po, po_lines, po.status)
    ret_before = purchase_return_detail_dict(ret, ret_lines)

    confirmed_utc = datetime.now(UTC)
    po_line_by_id = {line.id: line for line in po_lines}
    for line in ret_lines:
        post_stock_movement(
            session,
            warehouse_id=ret.warehouse_id,
            internal_sku=line.internal_sku,
            batch_id=None,
            qty_delta=-int(line.qty),
            value_delta_minor=None,
            source_type="purchase_return",
            source_id=ret.id,
            posted_at=confirmed_utc,
            currency="CNY",
            is_sellable=True,
        )
        po_line = po_line_by_id[line.po_line_id]
        po_line.returned_qty = int(po_line.returned_qty) + int(line.qty)

    po.version = int(po.version) + 1
    po.updated_at = confirmed_utc
    ret.status = "confirmed"
    ret.confirmed_at = confirmed_utc
    ret.version = int(ret.version) + 1
    ret.updated_at = confirmed_utc
    session.flush()

    po_after = purchase_order_detail_dict(po, po_lines, po.status)
    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type="PurchaseOrder",
            entity_id=str(po.id),
            version=int(po.version),
            changed_at=confirmed_utc,
            actor_type="agent" if principal.is_agent else "human",
            actor_id=principal.user_id,
            on_behalf_of=principal.on_behalf_of,
            delegation_id=principal.delegation_id,
            run_id=principal.run_id,
            is_subagent=principal.is_subagent,
            channel=principal.channel,
            action_id="PurchaseReturn.confirm",
            before_json=po_before,
            after_json=po_after,
            diff_json=None,
            audit_log_id=None,
        )
    )
    session.flush()

    ret_after = purchase_return_detail_dict(ret, ret_lines)
    return {
        **ret_after,
        "poVersion": int(po.version),
        **action_audit(before=ret_before, after=ret_after),
    }


def confirm_purchase_return(
    session: Session,
    principal: Principal,
    return_id_raw: str,
    payload: PurchaseReturnConfirmInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """确认采购退货单 (high 风险: 审批生效前零库存与零 PO 变动, 生效后按 07 A-5.1 扣减库存)."""
    permission_service.require(principal, "purchase_order:write")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseReturn")

    return_id = _parse_uuid(return_id_raw, message="采购退货单不存在")
    ret = _load_return(session, return_id, lock=True)
    po = _load_po(session, ret.po_id, lock=False)
    _require_return_write_scope(
        w_scope, warehouse_id=ret.warehouse_id, po_warehouse_id=po.warehouse_id
    )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="PurchaseReturn.confirm",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if ret.status != "draft" or has_pending_return_confirm_approval(session, ret.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前采购退货单状态不可确认",
            status_code=409,
        )
    if int(ret.version) != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "采购退货单版本已变化",
            details={
                "expectedVersion": payload.expected_version,
                "actualVersion": int(ret.version),
            },
        )

    ret_lines = load_return_lines(session, ret.id, lock=False)
    po_lines = _load_po_lines(session, po.id, lock=False)
    _validate_existing_return_capacity(
        session,
        ret=ret,
        ret_lines=ret_lines,
        po=po,
        po_lines=po_lines,
    )
    _ensure_baseline_return_entity_version(session, ret, ret_lines)
    _ensure_baseline_po_entity_version(session, po, po_lines)

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="purchase_order:write",
            risk_tier=RiskTier.HIGH,
            action="PurchaseReturn.confirm",
            entity="PurchaseReturn",
            entity_id=ret.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_purchase_return_confirm(
                session,
                principal,
                permission_service,
                ret.id,
                expected_version=payload.expected_version,
            ),
        ),
    )


def purchase_return_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定与执行时的采购退货单版本号读取."""
    row = session.get(PurchaseReturn, UUID(entity_id))
    if row is None:
        raise not_found(message="采购退货单不存在")
    return int(row.version)


def apply_purchase_return_confirm(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 PurchaseReturn.confirm."""
    return _execute_purchase_return_confirm(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
    )


register_effect("PurchaseReturn.confirm", apply_purchase_return_confirm, purchase_return_version)

__all__ = [
    "PurchaseReturnConfirmInput",
    "PurchaseReturnCreateInput",
    "PurchaseReturnLineInput",
    "apply_purchase_return_confirm",
    "confirm_purchase_return",
    "create_purchase_return",
    "has_pending_return_confirm_approval",
    "list_purchase_returns",
    "load_return_lines",
    "purchase_return_detail_dict",
    "purchase_return_version",
]
