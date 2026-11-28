"""采购收货领域服务及请求模型。"""

from __future__ import annotations

from collections.abc import Sequence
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
    EntityEvent,
    EntityVersion,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReceipt,
    PurchaseReceiptLine,
    Warehouse,
)
from crosserp.iam.scope import AllWarehouses, WarehouseScope, warehouse_contains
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

_RECEIPT_SORT_COLUMNS: dict[str, Any] = {
    "id": PurchaseReceipt.id,
    "poId": PurchaseReceipt.po_id,
    "supplierId": PurchaseReceipt.supplier_id,
    "warehouseId": PurchaseReceipt.warehouse_id,
    "status": PurchaseReceipt.status,
    "occurredAt": PurchaseReceipt.occurred_at,
    "currency": PurchaseReceipt.currency,
    "totalAmount": PurchaseReceipt.total_amount,
    "baseTotalAmount": PurchaseReceipt.base_total_amount,
    "version": PurchaseReceipt.version,
    "createdAt": PurchaseReceipt.created_at,
    "updatedAt": PurchaseReceipt.updated_at,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _reject_numeric_timestamp(value: Any) -> Any:
    if type(value) in {int, float, bool} or (type(value) is str and value.strip().isdigit()):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "occurredAt 必须是合法 ISO-8601 日期时间字符串",
            details={"field": "occurredAt"},
            status_code=422,
        )
    return value


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "occurredAt 必须包含时区信息",
            details={"field": "occurredAt"},
            status_code=422,
        )
    return value.astimezone(UTC)


def _round_half_up_fraction(value: Fraction) -> int:
    """对任意 Fraction 执行纯整数四舍五入 (ROUND_HALF_UP)。"""
    sign = -1 if value < 0 else 1
    abs_val = abs(value)
    quotient, remainder = divmod(abs_val.numerator, abs_val.denominator)
    if remainder * 2 >= abs_val.denominator:
        quotient += 1
    return sign * quotient


class PurchaseReceiptLineInput(CamelModel):
    """新建采购收货明细行请求模型 (对应 OpenAPI PurchaseReceiptCreateInput.lines[])."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    qty: StrictInt = Field(ge=1)

    @field_validator("internal_sku")
    @classmethod
    def validate_internal_sku(cls, value: str) -> str:
        return _strip_non_empty(value, "internalSku")


class PurchaseReceiptCreateInput(CamelModel):
    """新建采购收货请求模型 (对应 OpenAPI PurchaseReceiptCreateInput)."""

    po_id: StrictStr = Field(alias="poId", min_length=1, max_length=64)
    warehouse_id: StrictStr = Field(alias="warehouseId", min_length=1, max_length=64)
    purchase_order_expected_version: StrictInt = Field(alias="purchaseOrderExpectedVersion", ge=0)
    occurred_at: datetime = Field(alias="occurredAt")
    lines: list[PurchaseReceiptLineInput] = Field(min_length=1)

    @field_validator("po_id")
    @classmethod
    def validate_po_id(cls, value: str) -> str:
        return _strip_non_empty(value, "poId")

    @field_validator("warehouse_id")
    @classmethod
    def validate_warehouse_id(cls, value: str) -> str:
        return _strip_non_empty(value, "warehouseId")

    @field_validator("occurred_at", mode="before")
    @classmethod
    def reject_numeric_occurred_at(cls, value: Any) -> Any:
        return _reject_numeric_timestamp(value)

    @field_validator("occurred_at")
    @classmethod
    def validate_occurred_at(cls, value: datetime) -> datetime:
        return _require_aware_utc(value)

    @field_validator("lines")
    @classmethod
    def validate_unique_skus(
        cls, value: list[PurchaseReceiptLineInput]
    ) -> list[PurchaseReceiptLineInput]:
        seen: set[str] = set()
        for line in value:
            if line.internal_sku in seen:
                raise ValueError("lines 中 internalSku 不得重复")
            seen.add(line.internal_sku)
        return value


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


def _require_receipt_write_scope(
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


def _assert_receipt_warehouse_valid(warehouse: Warehouse) -> None:
    if warehouse.id == TRANSIT_WAREHOUSE_ID or warehouse.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "收货仓库不得指定在途类型仓库",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )


def _load_po_for_receipt(session: Session, po_id: UUID, *, lock: bool) -> PurchaseOrder:
    stmt = select(PurchaseOrder).where(PurchaseOrder.id == po_id)
    if lock and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    po = session.scalar(stmt)
    if po is None:
        raise not_found(message="采购单不存在")
    return po


def _load_po_lines_for_receipt(
    session: Session, po_id: UUID, *, lock: bool
) -> list[PurchaseOrderLine]:
    if lock and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = (
            select(PurchaseOrderLine)
            .where(PurchaseOrderLine.po_id == po_id)
            .order_by(PurchaseOrderLine.line_no.asc(), PurchaseOrderLine.id.asc())
            .with_for_update()
        )
        return list(session.scalars(stmt))
    return load_po_lines(session, po_id)


def _plan_receipt_allocations(
    po_lines: Sequence[PurchaseOrderLine],
    req_lines: Sequence[PurchaseReceiptLineInput],
) -> list[tuple[PurchaseOrderLine, int]]:
    """按采购行顺序分配本次收货数量, 校验 SKU 存在且不超收."""
    by_sku: dict[str, list[PurchaseOrderLine]] = {}
    for po_line in po_lines:
        by_sku.setdefault(po_line.internal_sku, []).append(po_line)

    allocations: list[tuple[PurchaseOrderLine, int]] = []
    for index, req_line in enumerate(req_lines):
        matching_lines = by_sku.get(req_line.internal_sku)
        if matching_lines is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "收货行内部 SKU 不在采购单明细中",
                details={
                    "field": "lines",
                    "index": index,
                    "internalSku": req_line.internal_sku,
                },
                status_code=422,
            )
        remaining_total = sum(int(line.qty) - int(line.received_qty) for line in matching_lines)
        if req_line.qty > remaining_total:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "收货数量超过采购单未收余量",
                details={
                    "rule": "OVER_RECEIPT",
                    "internalSku": req_line.internal_sku,
                    "requestedQty": int(req_line.qty),
                    "remainingQty": remaining_total,
                },
                status_code=422,
            )
        left = int(req_line.qty)
        for po_line in matching_lines:
            avail = int(po_line.qty) - int(po_line.received_qty)
            if avail <= 0:
                continue
            alloc_qty = min(left, avail)
            allocations.append((po_line, alloc_qty))
            left -= alloc_qty
            if left == 0:
                break
    return allocations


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


def _receipt_line_dict(line: PurchaseReceiptLine, currency: str) -> dict[str, Any]:
    return {
        "id": str(line.id),
        "poLineId": str(line.po_line_id),
        "lineNo": int(line.line_no),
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


def purchase_receipt_detail_dict(
    row: PurchaseReceipt,
    lines: Sequence[PurchaseReceiptLine],
) -> dict[str, Any]:
    """序列化采购收货单详情."""
    return {
        "id": str(row.id),
        "poId": str(row.po_id),
        "supplierId": str(row.supplier_id),
        "warehouseId": str(row.warehouse_id),
        "status": row.status,
        "occurredAt": row.occurred_at.astimezone(UTC).isoformat(),
        "currency": row.currency,
        "total": {
            "amountMinor": to_amount_minor(row.total_amount),
            "currency": row.currency,
        },
        "baseTotal": {
            "amountMinor": to_amount_minor(row.base_total_amount),
            "currency": "CNY",
        },
        "lines": [_receipt_line_dict(line, row.currency) for line in lines],
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (PurchaseReceipt.occurred_at.desc(), PurchaseReceipt.id.desc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _RECEIPT_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _RECEIPT_SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        PurchaseReceipt.id.desc() if descending else PurchaseReceipt.id.asc(),
    )


def list_purchase_receipts(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的采购收货记录."""
    permission_service.require(principal, "purchase_receipt:read")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseReceipt")

    if isinstance(w_scope, AllWarehouses):
        statement = select(PurchaseReceipt)
    elif len(w_scope) == 0:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        statement = select(PurchaseReceipt).where(PurchaseReceipt.warehouse_id.in_(w_scope))

    if q:
        needle = f"%{q.strip().casefold()}%"
        has_matching_line = exists().where(
            PurchaseReceiptLine.receipt_id == PurchaseReceipt.id,
            func.lower(PurchaseReceiptLine.internal_sku).like(needle),
        )
        statement = statement.where(
            or_(
                func.lower(PurchaseReceipt.status).like(needle),
                func.lower(PurchaseReceipt.currency).like(needle),
                func.lower(sa_cast(PurchaseReceipt.__table__.c.id, String(36))).like(needle),
                func.lower(sa_cast(PurchaseReceipt.__table__.c.po_id, String(36))).like(needle),
                func.lower(sa_cast(PurchaseReceipt.__table__.c.supplier_id, String(36))).like(
                    needle
                ),
                func.lower(sa_cast(PurchaseReceipt.__table__.c.warehouse_id, String(36))).like(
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

    receipt_ids = [row.id for row in rows]
    all_lines = list(
        session.scalars(
            select(PurchaseReceiptLine)
            .where(PurchaseReceiptLine.receipt_id.in_(receipt_ids))
            .order_by(
                PurchaseReceiptLine.receipt_id.asc(),
                PurchaseReceiptLine.line_no.asc(),
                PurchaseReceiptLine.id.asc(),
            )
        )
    )
    lines_by_receipt: dict[UUID, list[PurchaseReceiptLine]] = {rid: [] for rid in receipt_ids}
    for line in all_lines:
        lines_by_receipt[line.receipt_id].append(line)

    items = [purchase_receipt_detail_dict(row, lines_by_receipt[row.id]) for row in rows]
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def _execute_purchase_receipt_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    *,
    receipt_id: UUID,
    payload: PurchaseReceiptCreateInput,
) -> dict[str, Any]:
    permission_service.require(principal, "purchase_receipt:submit")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseReceipt")

    po_id = _parse_uuid(payload.po_id, message="采购单不存在")
    warehouse_id = _parse_uuid(payload.warehouse_id, message="仓库不存在")
    po = _load_po_for_receipt(session, po_id, lock=True)
    warehouse = session.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise not_found(message="仓库不存在")
    _assert_receipt_warehouse_valid(warehouse)
    _require_receipt_write_scope(
        w_scope, warehouse_id=warehouse.id, po_warehouse_id=po.warehouse_id
    )
    if po.warehouse_id is not None and po.warehouse_id != warehouse.id:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "收货仓库与采购单绑定仓库不一致",
            details={"field": "warehouseId", "poWarehouseId": str(po.warehouse_id)},
            status_code=422,
        )

    if po.status not in {"approved", "partially_received"} or has_pending_po_submit_approval(
        session, po.id
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前采购单状态不允许收货",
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

    po_lines = _load_po_lines_for_receipt(session, po.id, lock=True)
    allocations = _plan_receipt_allocations(po_lines, payload.lines)
    _ensure_baseline_po_entity_version(session, po, po_lines)
    po_before = purchase_order_detail_dict(po, po_lines, po.status)

    occurred_utc = payload.occurred_at.astimezone(UTC)
    now = datetime.now(UTC)

    computed_lines: list[dict[str, Any]] = []
    for line_no, (po_line, alloc_qty) in enumerate(allocations, start=1):
        po_line_minor = to_amount_minor(po_line.line_amount)
        po_line_base_minor = to_amount_minor(po_line.base_line_amount)
        line_minor = _round_half_up_fraction(Fraction(po_line_minor * alloc_qty, int(po_line.qty)))
        base_minor = _round_half_up_fraction(
            Fraction(po_line_base_minor * alloc_qty, int(po_line.qty))
        )
        post_stock_movement(
            session,
            warehouse_id=warehouse.id,
            internal_sku=po_line.internal_sku,
            batch_id=None,
            qty_delta=alloc_qty,
            value_delta_minor=base_minor,
            source_type="purchase_receipt",
            source_id=receipt_id,
            posted_at=occurred_utc,
            currency="CNY",
            is_sellable=True,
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

    receipt_row = PurchaseReceipt(
        id=receipt_id,
        po_id=po.id,
        supplier_id=po.supplier_id,
        warehouse_id=warehouse.id,
        status="confirmed",
        occurred_at=occurred_utc,
        currency=po.currency,
        total_amount=Decimal(total_minor).scaleb(-4),
        base_total_amount=Decimal(base_total_minor).scaleb(-4),
        provenance_json=_provenance(principal, "PurchaseReceipt.create"),
        version=1,
        created_at=now,
        updated_at=now,
    )
    session.add(receipt_row)

    receipt_lines: list[PurchaseReceiptLine] = []
    for item in computed_lines:
        po_line = item["po_line"]
        po_line.received_qty = int(po_line.received_qty) + int(item["qty"])
        receipt_line = PurchaseReceiptLine(
            id=uuid4(),
            receipt_id=receipt_id,
            po_line_id=po_line.id,
            line_no=item["line_no"],
            internal_sku=item["internal_sku"],
            qty=item["qty"],
            line_amount=Decimal(item["line_minor"]).scaleb(-4),
            base_line_amount=Decimal(item["base_minor"]).scaleb(-4),
        )
        receipt_lines.append(receipt_line)
        session.add(receipt_line)

    po.status = (
        "received"
        if all(int(line.received_qty) == int(line.qty) for line in po_lines)
        else "partially_received"
    )
    po.version = int(po.version) + 1
    po.updated_at = now
    session.flush()

    po_after = purchase_order_detail_dict(po, po_lines, po.status)
    session.add(
        EntityVersion(
            id=uuid4(),
            entity_type="PurchaseOrder",
            entity_id=str(po.id),
            version=int(po.version),
            changed_at=now,
            actor_type="agent" if principal.is_agent else "human",
            actor_id=principal.user_id,
            on_behalf_of=principal.on_behalf_of,
            delegation_id=principal.delegation_id,
            run_id=principal.run_id,
            is_subagent=principal.is_subagent,
            channel=principal.channel,
            action_id="PurchaseReceipt.create",
            before_json=po_before,
            after_json=po_after,
            diff_json=None,
            audit_log_id=None,
        )
    )

    detail = purchase_receipt_detail_dict(receipt_row, receipt_lines)
    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="procurement.receipt.confirmed",
            entity_type="PurchaseReceipt",
            entity_id=str(receipt_row.id),
            action_id="PurchaseReceipt.create",
            payload_json={
                "receiptId": str(receipt_row.id),
                "poId": str(po.id),
                "supplierId": str(po.supplier_id),
                "warehouseId": str(warehouse.id),
                "occurredAt": occurred_utc.isoformat(),
                "poStatus": po.status,
                "poVersion": int(po.version),
                "total": detail["total"],
                "baseTotal": detail["baseTotal"],
            },
            created_at=now,
        )
    )
    session.flush()

    return {
        **detail,
        "poStatus": po.status,
        "poVersion": int(po.version),
        **action_audit(before=None, after=detail),
    }


def create_purchase_receipt(
    session: Session,
    principal: Principal,
    payload: PurchaseReceiptCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """创建采购收货单并入库 (high 风险: 审批生效前零收货、零库存变动且 PO 不变)."""
    permission_service.require(principal, "purchase_receipt:submit")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseReceipt")

    po_id = _parse_uuid(payload.po_id, message="采购单不存在")
    warehouse_id = _parse_uuid(payload.warehouse_id, message="仓库不存在")
    po = _load_po_for_receipt(session, po_id, lock=True)
    warehouse = session.get(Warehouse, warehouse_id)
    if warehouse is None:
        raise not_found(message="仓库不存在")
    _assert_receipt_warehouse_valid(warehouse)
    _require_receipt_write_scope(
        w_scope, warehouse_id=warehouse.id, po_warehouse_id=po.warehouse_id
    )
    if po.warehouse_id is not None and po.warehouse_id != warehouse.id:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "收货仓库与采购单绑定仓库不一致",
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
            action="PurchaseReceipt.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if po.status not in {"approved", "partially_received"} or has_pending_po_submit_approval(
        session, po.id
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前采购单状态不允许收货",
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
    po_lines = load_po_lines(session, po.id)
    _plan_receipt_allocations(po_lines, payload.lines)
    _ensure_baseline_po_entity_version(session, po, po_lines)

    new_receipt_id = uuid4()

    def business_action() -> dict[str, Any]:
        return _execute_purchase_receipt_create(
            session,
            principal,
            permission_service,
            receipt_id=new_receipt_id,
            payload=payload,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="purchase_receipt:submit",
            risk_tier=RiskTier.HIGH,
            action="PurchaseReceipt.create",
            entity="PurchaseReceipt",
            entity_id=new_receipt_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def purchase_receipt_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定与执行时的收货单版本号读取 (未落表返回 0)."""
    row = session.get(PurchaseReceipt, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def apply_purchase_receipt_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 PurchaseReceipt.create."""
    permission_service.require(principal, "purchase_receipt:submit")
    payload = PurchaseReceiptCreateInput.model_validate(effect["payload"])
    receipt_id = UUID(str(effect["entityId"]))
    if session.get(PurchaseReceipt, receipt_id) is not None:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "收货单已存在",
            details={"expectedVersion": effect["boundVersion"], "actualVersion": 1},
        )
    return _execute_purchase_receipt_create(
        session,
        principal,
        permission_service,
        receipt_id=receipt_id,
        payload=payload,
    )


register_effect("PurchaseReceipt.create", apply_purchase_receipt_create, purchase_receipt_version)

__all__ = [
    "PurchaseReceiptCreateInput",
    "PurchaseReceiptLineInput",
    "apply_purchase_receipt_create",
    "create_purchase_receipt",
    "list_purchase_receipts",
    "purchase_receipt_detail_dict",
    "purchase_receipt_version",
]
