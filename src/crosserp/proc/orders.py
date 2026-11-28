"""采购单领域服务及请求模型。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal, cast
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
    Sku,
    Supplier,
    Warehouse,
)
from crosserp.iam.scope import AllWarehouses, WarehouseScope, warehouse_contains
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")
_POSITIVE_DECIMAL_PATTERN = re.compile(r"^\d+(?:\.\d{1,8})?$")

_PO_SORT_COLUMNS: dict[str, Any] = {
    "id": PurchaseOrder.id,
    "supplierId": PurchaseOrder.supplier_id,
    "warehouseId": PurchaseOrder.warehouse_id,
    "currency": PurchaseOrder.currency,
    "status": PurchaseOrder.status,
    "totalAmount": PurchaseOrder.total_amount,
    "baseTotalAmount": PurchaseOrder.base_total_amount,
    "version": PurchaseOrder.version,
    "createdAt": PurchaseOrder.created_at,
    "updatedAt": PurchaseOrder.updated_at,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional_non_empty(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_non_empty(value, field_name)


def _reject_numeric_timestamp(value: Any) -> Any:
    if type(value) in {int, float, bool}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "expectedAt 必须是合法 ISO-8601 日期时间字符串",
            details={"field": "expectedAt"},
            status_code=422,
        )
    return value


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "expectedAt 必须包含时区信息",
            details={"field": "expectedAt"},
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


class PurchaseOrderLineInput(CamelModel):
    """新建采购单明细行请求模型 (对应 OpenAPI PurchaseOrderCreateInput.lines[])."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    qty: StrictInt = Field(ge=1)
    unit_price: StrictStr = Field(alias="unitPrice")
    expected_at: datetime = Field(alias="expectedAt")

    @field_validator("internal_sku")
    @classmethod
    def validate_internal_sku(cls, value: str) -> str:
        return _strip_non_empty(value, "internalSku")

    @field_validator("unit_price")
    @classmethod
    def validate_unit_price(cls, value: str) -> str:
        cleaned = _strip_non_empty(value, "unitPrice")
        if not _POSITIVE_DECIMAL_PATTERN.fullmatch(cleaned) or Decimal(cleaned) <= 0:
            raise ValueError("unitPrice 必须是大于 0 且最多 8 位小数的十进制字符串")
        return cleaned

    @field_validator("expected_at", mode="before")
    @classmethod
    def reject_numeric_expected_at(cls, value: Any) -> Any:
        return _reject_numeric_timestamp(value)

    @field_validator("expected_at")
    @classmethod
    def validate_expected_at(cls, value: datetime) -> datetime:
        return _require_aware_utc(value)


class PurchaseOrderCreateInput(CamelModel):
    """新建采购单草稿请求模型 (对应 OpenAPI PurchaseOrderCreateInput)."""

    supplier_id: StrictStr = Field(alias="supplierId", min_length=1, max_length=64)
    currency: Literal["CNY", "USD", "EUR", "GBP", "JPY"]
    rate: StrictStr | None = Field(default=None)
    warehouse_id: StrictStr | None = Field(
        default=None, alias="warehouseId", min_length=1, max_length=64
    )
    lines: list[PurchaseOrderLineInput] = Field(min_length=1)

    @field_validator("supplier_id")
    @classmethod
    def validate_supplier_id(cls, value: str) -> str:
        return _strip_non_empty(value, "supplierId")

    @field_validator("warehouse_id")
    @classmethod
    def validate_warehouse_id(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "warehouseId")


class PurchaseOrderActionInput(CamelModel):
    """采购单提交审批与作废请求模型 (带乐观锁 expectedVersion)."""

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


def _assert_not_transit_warehouse(session: Session, warehouse_id: UUID) -> Warehouse | None:
    if warehouse_id == TRANSIT_WAREHOUSE_ID:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "采购单仓库不得指定系统在途仓",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    row = session.get(Warehouse, warehouse_id)
    if row is not None and row.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "采购单仓库不得指定在途类型仓库",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    return row


def _require_po_warehouse_scope(
    w_scope: WarehouseScope,
    warehouse_id: UUID | None,
    *,
    for_read: bool,
) -> None:
    if isinstance(w_scope, AllWarehouses):
        return
    if for_read:
        if len(w_scope) == 0:
            raise not_found(message="采购单不存在")
        if warehouse_id is not None and not warehouse_contains(w_scope, warehouse_id):
            raise not_found(message="采购单不存在")
        return
    if len(w_scope) == 0:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if warehouse_id is not None and not warehouse_contains(w_scope, warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)


def _is_po_submit_approval(row: Approval) -> bool:
    resolution = row.resolution
    if isinstance(resolution, Mapping) and "effect" in resolution:
        effect = resolution["effect"]
        return isinstance(effect, Mapping) and effect["action"] == "PurchaseOrder.submit"
    return False


def has_pending_po_submit_approval(session: Session, po_id: UUID) -> bool:
    """判断采购单是否存在未决的 PurchaseOrder.submit 高风险审批."""
    approvals = session.scalars(
        select(Approval).where(
            Approval.target_type == "PurchaseOrder",
            Approval.target_id == str(po_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    return any(_is_po_submit_approval(item) for item in approvals)


def _projected_status_from_approvals(base_status: str, submit_approvals: Sequence[Approval]) -> str:
    if base_status != "draft":
        return base_status
    if any(item.state in _PENDING_APPROVAL_STATES for item in submit_approvals):
        return "pending"
    if submit_approvals and submit_approvals[0].state == "rejected":
        return "rejected"
    return base_status


def _projected_status_for_po(session: Session, row: PurchaseOrder) -> str:
    if row.status != "draft":
        return row.status
    approvals = list(
        session.scalars(
            select(Approval)
            .where(
                Approval.target_type == "PurchaseOrder",
                Approval.target_id == str(row.id),
            )
            .order_by(Approval.requested_at.desc(), Approval.id.desc())
        )
    )
    submit_approvals = [item for item in approvals if _is_po_submit_approval(item)]
    return _projected_status_from_approvals(row.status, submit_approvals)


def _projected_statuses_for_pos(session: Session, rows: Sequence[PurchaseOrder]) -> dict[UUID, str]:
    draft_ids = [row.id for row in rows if row.status == "draft"]
    grouped: dict[UUID, list[Approval]] = {po_id: [] for po_id in draft_ids}
    if draft_ids:
        approvals = session.scalars(
            select(Approval)
            .where(
                Approval.target_type == "PurchaseOrder",
                Approval.target_id.in_([str(po_id) for po_id in draft_ids]),
            )
            .order_by(Approval.requested_at.desc(), Approval.id.desc())
        )
        for item in approvals:
            if _is_po_submit_approval(item):
                grouped[UUID(item.target_id)].append(item)

    projected: dict[UUID, str] = {}
    for row in rows:
        if row.status == "draft":
            projected[row.id] = _projected_status_from_approvals(row.status, grouped[row.id])
        else:
            projected[row.id] = row.status
    return projected


def load_po_lines(session: Session, po_id: UUID) -> list[PurchaseOrderLine]:
    """按行号顺序读取采购单明细行."""
    return list(
        session.scalars(
            select(PurchaseOrderLine)
            .where(PurchaseOrderLine.po_id == po_id)
            .order_by(PurchaseOrderLine.line_no.asc(), PurchaseOrderLine.id.asc())
        )
    )


def _format_fx_rate(rate: Decimal) -> str:
    return format(rate.normalize(), "f")


def _line_detail_dict(line: PurchaseOrderLine, currency: str) -> dict[str, Any]:
    return {
        "internalSku": line.internal_sku,
        "qty": int(line.qty),
        "unitPrice": line.unit_price,
        "expectedAt": line.expected_at.astimezone(UTC).isoformat(),
        "lineAmount": {
            "amountMinor": to_amount_minor(line.line_amount),
            "currency": currency,
        },
        "baseLineAmount": {
            "amountMinor": to_amount_minor(line.base_line_amount),
            "currency": "CNY",
        },
    }


def purchase_order_detail_dict(
    row: PurchaseOrder,
    lines: Sequence[PurchaseOrderLine],
    projected_status: str,
) -> dict[str, Any]:
    """序列化采购单详情 (严格匹配 OpenAPI PurchaseOrderDetail)."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "version": int(row.version),
        "supplierId": str(row.supplier_id),
        "currency": row.currency,
        "status": projected_status,
        "total": {
            "amountMinor": to_amount_minor(row.total_amount),
            "currency": row.currency,
        },
        "baseTotal": {
            "amountMinor": to_amount_minor(row.base_total_amount),
            "currency": "CNY",
        },
        "lines": [_line_detail_dict(line, row.currency) for line in lines],
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.fx_rate is not None:
        record["rate"] = _format_fx_rate(row.fx_rate)
    return record


def _ensure_baseline_entity_version(
    session: Session,
    *,
    entity_id: UUID,
    version: int,
    changed_at: datetime,
    after_json: dict[str, Any],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "PurchaseOrder",
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="PurchaseOrder",
                entity_id=str(entity_id),
                version=int(version),
                changed_at=changed_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="PurchaseOrder.create",
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (PurchaseOrder.updated_at.desc(), PurchaseOrder.id.desc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _PO_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _PO_SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        PurchaseOrder.id.desc() if descending else PurchaseOrder.id.asc(),
    )


def _matching_projected_status_ids(session: Session, q_lower: str) -> list[UUID]:
    match_pending = q_lower in "pending"
    match_rejected = q_lower in "rejected"
    if not match_pending and not match_rejected:
        return []
    draft_ids = list(
        session.scalars(select(PurchaseOrder.id).where(PurchaseOrder.status == "draft"))
    )
    if not draft_ids:
        return []
    approvals = session.scalars(
        select(Approval)
        .where(
            Approval.target_type == "PurchaseOrder",
            Approval.target_id.in_([str(po_id) for po_id in draft_ids]),
        )
        .order_by(Approval.requested_at.desc(), Approval.id.desc())
    )
    grouped: dict[UUID, list[Approval]] = {po_id: [] for po_id in draft_ids}
    for item in approvals:
        if _is_po_submit_approval(item):
            grouped[UUID(item.target_id)].append(item)

    matched: list[UUID] = []
    for po_id in draft_ids:
        projected = _projected_status_from_approvals("draft", grouped[po_id])
        if (match_pending and projected == "pending") or (
            match_rejected and projected == "rejected"
        ):
            matched.append(po_id)
    return matched


def list_purchase_orders(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前用户仓库范围内的采购单列表."""
    permission_service.require(principal, "purchase_order:read")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseOrder")

    if isinstance(w_scope, AllWarehouses):
        statement = select(PurchaseOrder)
    elif len(w_scope) == 0:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        statement = select(PurchaseOrder).where(
            PurchaseOrder.warehouse_id.is_(None) | PurchaseOrder.warehouse_id.in_(w_scope)
        )

    if q:
        needle = f"%{q.strip().casefold()}%"
        has_matching_line = exists().where(
            PurchaseOrderLine.po_id == PurchaseOrder.id,
            func.lower(PurchaseOrderLine.internal_sku).like(needle),
        )
        filters: list[Any] = [
            func.lower(PurchaseOrder.currency).like(needle),
            func.lower(PurchaseOrder.status).like(needle),
            func.lower(sa_cast(PurchaseOrder.__table__.c.supplier_id, String(36))).like(needle),
            func.lower(sa_cast(PurchaseOrder.__table__.c.id, String(36))).like(needle),
            has_matching_line,
        ]
        projected_ids = _matching_projected_status_ids(session, q.strip().casefold())
        if projected_ids:
            filters.append(PurchaseOrder.id.in_(projected_ids))
        statement = statement.where(or_(*filters))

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

    po_ids = [row.id for row in rows]
    projected_map = _projected_statuses_for_pos(session, rows)
    all_lines = list(
        session.scalars(
            select(PurchaseOrderLine)
            .where(PurchaseOrderLine.po_id.in_(po_ids))
            .order_by(
                PurchaseOrderLine.po_id.asc(),
                PurchaseOrderLine.line_no.asc(),
                PurchaseOrderLine.id.asc(),
            )
        )
    )
    lines_by_po: dict[UUID, list[PurchaseOrderLine]] = {po_id: [] for po_id in po_ids}
    for line in all_lines:
        lines_by_po[line.po_id].append(line)

    items = [
        purchase_order_detail_dict(row, lines_by_po[row.id], projected_map[row.id]) for row in rows
    ]
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_purchase_order(
    session: Session,
    principal: Principal,
    po_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单条采购单详情 (范围外读返回 404)."""
    permission_service.require(principal, "purchase_order:read")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseOrder")

    po_id = _parse_uuid(po_id_raw, message="采购单不存在")
    row = session.get(PurchaseOrder, po_id)
    if row is None:
        raise not_found(message="采购单不存在")
    _require_po_warehouse_scope(w_scope, row.warehouse_id, for_read=True)
    lines = load_po_lines(session, row.id)
    projected = _projected_status_for_po(session, row)
    return purchase_order_detail_dict(row, lines, projected)


def _validate_currency_and_rate(currency: str, raw_rate: str | None) -> Decimal | None:
    if currency == "CNY":
        if raw_rate is not None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "CNY 采购单不得提供汇率",
                details={"rule": "AMOUNT_NOT_ACCEPTED"},
                status_code=422,
            )
        return None
    if raw_rate is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "非 CNY 采购单必须提供汇率",
            details={"rule": "FX_RATE_REQUIRED"},
            status_code=422,
        )
    cleaned_rate = raw_rate.strip()
    if not _POSITIVE_DECIMAL_PATTERN.fullmatch(cleaned_rate) or Decimal(cleaned_rate) <= 0:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "rate 必须是大于 0 且最多 8 位小数的十进制字符串",
            details={"field": "rate"},
            status_code=422,
        )
    return Decimal(cleaned_rate)


def create_purchase_order(
    session: Session,
    principal: Principal,
    payload: PurchaseOrderCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建采购单草稿 (medium 风险, 24h 可撤销删除草稿)."""
    permission_service.require(principal, "purchase_order:create")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseOrder")

    supplier_id = _parse_uuid(payload.supplier_id, message="供应商不存在")
    supplier_row = session.get(Supplier, supplier_id)
    if supplier_row is None:
        raise not_found(message="供应商不存在")
    if supplier_row.status != "active":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "仅已启用的供应商可创建采购单",
            details={"field": "supplierId"},
            status_code=422,
        )

    warehouse_uuid = (
        None
        if payload.warehouse_id is None
        else _parse_uuid(payload.warehouse_id, message="仓库不存在")
    )
    if warehouse_uuid is not None:
        wh_row = _assert_not_transit_warehouse(session, warehouse_uuid)
        if wh_row is None:
            raise not_found(message="仓库不存在")
    _require_po_warehouse_scope(w_scope, warehouse_uuid, for_read=False)

    fx_rate = _validate_currency_and_rate(payload.currency, payload.rate)

    computed_lines: list[dict[str, Any]] = []
    for index, line in enumerate(payload.lines):
        sku_exists = session.scalar(
            select(Sku.id).where(Sku.internal_sku == line.internal_sku).limit(1)
        )
        if sku_exists is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "采购行内部 SKU 不存在",
                details={"field": "lines", "index": index, "internalSku": line.internal_sku},
                status_code=422,
            )
        line_amount_minor = _round_half_up_fraction(line.qty * Fraction(line.unit_price) * 10000)
        if payload.currency == "CNY":
            base_line_amount_minor = line_amount_minor
        else:
            assert fx_rate is not None
            base_line_amount_minor = _round_half_up_fraction(line_amount_minor * Fraction(fx_rate))
        computed_lines.append(
            {
                "line_no": index + 1,
                "internal_sku": line.internal_sku,
                "qty": int(line.qty),
                "unit_price": line.unit_price,
                "expected_at": line.expected_at.astimezone(UTC),
                "line_amount_minor": line_amount_minor,
                "base_line_amount_minor": base_line_amount_minor,
            }
        )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="PurchaseOrder.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    po_id = uuid4()
    total_minor = sum(item["line_amount_minor"] for item in computed_lines)
    base_total_minor = sum(item["base_line_amount_minor"] for item in computed_lines)

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = PurchaseOrder(
            id=po_id,
            supplier_id=supplier_id,
            warehouse_id=warehouse_uuid,
            currency=payload.currency,
            fx_rate=fx_rate,
            status="draft",
            total_amount=Decimal(total_minor).scaleb(-4),
            base_total_amount=Decimal(base_total_minor).scaleb(-4),
            origin="agent" if principal.is_agent else "human",
            from_plan_line_id=None,
            from_rfq_id=None,
            provenance_json=_provenance(principal, "PurchaseOrder.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        line_rows: list[PurchaseOrderLine] = []
        for item in computed_lines:
            line_row = PurchaseOrderLine(
                id=uuid4(),
                po_id=po_id,
                line_no=item["line_no"],
                internal_sku=item["internal_sku"],
                qty=item["qty"],
                received_qty=0,
                returned_qty=0,
                unit_price=item["unit_price"],
                expected_at=item["expected_at"],
                line_amount=Decimal(item["line_amount_minor"]).scaleb(-4),
                base_line_amount=Decimal(item["base_line_amount_minor"]).scaleb(-4),
            )
            line_rows.append(line_row)
            session.add(line_row)
        session.flush()

        undo_scope_before: dict[str, Any] = (
            {} if warehouse_uuid is None else {"warehouseId": str(warehouse_uuid)}
        )
        detail = purchase_order_detail_dict(row, line_rows, row.status)
        return {
            **detail,
            **action_audit(before=undo_scope_before, after=detail),
            "undo": {
                "action": "PurchaseOrder.cancel_draft",
                "payload": {"permission": "purchase_order:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="purchase_order:create",
            risk_tier=RiskTier.MEDIUM,
            action="PurchaseOrder.create",
            entity="PurchaseOrder",
            entity_id=po_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_po_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    po_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    permission_service.require(principal, "purchase_order:submit")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseOrder")

    stmt = select(PurchaseOrder).where(PurchaseOrder.id == po_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="采购单不存在")
    if row.warehouse_id is not None:
        _assert_not_transit_warehouse(session, row.warehouse_id)
    _require_po_warehouse_scope(w_scope, row.warehouse_id, for_read=False)

    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
        )
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿或驳回状态的采购单可提交审批",
            status_code=409,
        )

    lines = load_po_lines(session, row.id)
    before = purchase_order_detail_dict(row, lines, _projected_status_for_po(session, row))
    row.status = "approved"
    row.version += 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    after = purchase_order_detail_dict(row, lines, row.status)
    return {**after, **action_audit(before=before, after=after)}


def submit_purchase_order(
    session: Session,
    principal: Principal,
    po_id_raw: str,
    payload: PurchaseOrderActionInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交采购单审批 (high 风险: 审批生效前保持 draft 与原版本不变)."""
    permission_service.require(principal, "purchase_order:submit")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseOrder")

    po_id = _parse_uuid(po_id_raw, message="采购单不存在")
    stmt = select(PurchaseOrder).where(PurchaseOrder.id == po_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="采购单不存在")
    if row.warehouse_id is not None:
        _assert_not_transit_warehouse(session, row.warehouse_id)
    _require_po_warehouse_scope(w_scope, row.warehouse_id, for_read=False)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="PurchaseOrder.submit",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    projected = _projected_status_for_po(session, row)
    if projected not in {"draft", "rejected"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前采购单状态不可提交审批",
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
        )
    lines = load_po_lines(session, row.id)
    _ensure_baseline_entity_version(
        session,
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        after_json=purchase_order_detail_dict(row, lines, row.status),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="purchase_order:submit",
            risk_tier=RiskTier.HIGH,
            action="PurchaseOrder.submit",
            entity="PurchaseOrder",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_po_submit(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
            ),
        ),
    )


def _execute_po_cancel(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    po_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    permission_service.require(principal, "purchase_order:write")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseOrder")

    stmt = select(PurchaseOrder).where(PurchaseOrder.id == po_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="采购单不存在")
    if row.warehouse_id is not None:
        _assert_not_transit_warehouse(session, row.warehouse_id)
    _require_po_warehouse_scope(w_scope, row.warehouse_id, for_read=False)

    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
        )

    projected = _projected_status_for_po(session, row)
    lines = load_po_lines(session, row.id)
    if (
        projected not in {"draft", "approved"}
        or has_pending_po_submit_approval(session, row.id)
        or any(line.received_qty > 0 for line in lines)
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前采购单状态不可作废",
            status_code=409,
        )

    before = purchase_order_detail_dict(row, lines, projected)
    row.status = "cancelled"
    row.version += 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    after = purchase_order_detail_dict(row, lines, row.status)
    return {**after, **action_audit(before=before, after=after)}


def cancel_purchase_order(
    session: Session,
    principal: Principal,
    po_id_raw: str,
    payload: PurchaseOrderActionInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """作废采购单 (critical 风险, 仅真人可执行)."""
    permission_service.require(principal, "purchase_order:write")
    w_scope = _check_proc_scopes(principal, permission_service, "PurchaseOrder")

    po_id = _parse_uuid(po_id_raw, message="采购单不存在")
    stmt = select(PurchaseOrder).where(PurchaseOrder.id == po_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="采购单不存在")
    if row.warehouse_id is not None:
        _assert_not_transit_warehouse(session, row.warehouse_id)
    _require_po_warehouse_scope(w_scope, row.warehouse_id, for_read=False)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="PurchaseOrder.cancel",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    lines = load_po_lines(session, row.id)
    _ensure_baseline_entity_version(
        session,
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        after_json=purchase_order_detail_dict(row, lines, row.status),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="purchase_order:write",
            risk_tier=RiskTier.CRITICAL,
            action="PurchaseOrder.cancel",
            entity="PurchaseOrder",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_po_cancel(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
            ),
        ),
    )


def po_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与执行时的采购单版本号读取."""
    row = session.get(PurchaseOrder, UUID(entity_id))
    if row is None:
        raise not_found(message="采购单不存在")
    return int(row.version)


def apply_po_submit(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 PurchaseOrder.submit."""
    return _execute_po_submit(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
    )


register_effect("PurchaseOrder.submit", apply_po_submit, po_version)

__all__ = [
    "PurchaseOrderActionInput",
    "PurchaseOrderCreateInput",
    "PurchaseOrderLineInput",
    "apply_po_submit",
    "cancel_purchase_order",
    "create_purchase_order",
    "get_purchase_order",
    "has_pending_po_submit_approval",
    "list_purchase_orders",
    "load_po_lines",
    "po_version",
    "purchase_order_detail_dict",
    "submit_purchase_order",
]
