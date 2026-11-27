"""库存单据(入库、出库、调拨、红字冲销) 领域服务与高风险审批回调."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import ConfigDict, Field, StrictInt, StrictStr, field_validator, model_validator
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, Money, to_camel
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    Batch,
    InventoryDoc,
    InventoryDocLine,
    StockMovement,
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

_DOC_LINE_COST_FIELDS = {"amount": "sku.cost:read"}

_SORT_COLUMNS: dict[str, Any] = {
    "id": InventoryDoc.id,
    "kind": InventoryDoc.kind,
    "status": InventoryDoc.status,
    "version": InventoryDoc.version,
    "createdAt": InventoryDoc.created_at,
    "updatedAt": InventoryDoc.updated_at,
    "postedAt": InventoryDoc.posted_at,
}

# 冲销流水必须按因果逆序反向: 先冲目的仓到货与在途仓出库, 再冲在途仓入库与发出仓出库.
_REVERSE_ORDER_PRIORITY: dict[str, int] = {
    "inventory_doc_transfer_arrive": 0,
    "inventory_doc_transfer_transit_out": 1,
    "inventory_doc_transfer_in_transit": 2,
    "inventory_doc_transfer_depart": 3,
    "inventory_doc_in": 0,
    "inventory_doc_out": 0,
}


def _strip_required_text(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} 不能为空")
    return cleaned


class InventoryDocLineInput(CamelModel):
    """库存单据行输入模型."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    qty: StrictInt = Field(ge=1)
    batch_id: StrictStr | None = Field(default=None, alias="batchId", min_length=1, max_length=64)
    amount: Money | None = Field(default=None)

    @field_validator("internal_sku")
    @classmethod
    def validate_sku(cls, value: str) -> str:
        return _strip_required_text(value, "internalSku")

    @field_validator("batch_id")
    @classmethod
    def validate_batch_id(cls, value: str | None) -> str | None:
        return None if value is None else _strip_required_text(value, "batchId")


class InventoryDocCreateRequest(CamelModel):
    """创建库存单据请求模型 (对应 OpenAPI InventoryDocCreateInput)."""

    kind: Literal["in", "out", "transfer"]
    warehouse_id: StrictStr | None = Field(
        default=None, alias="warehouseId", min_length=1, max_length=64
    )
    source_warehouse_id: StrictStr | None = Field(
        default=None, alias="sourceWarehouseId", min_length=1, max_length=64
    )
    destination_warehouse_id: StrictStr | None = Field(
        default=None, alias="destinationWarehouseId", min_length=1, max_length=64
    )
    lines: list[InventoryDocLineInput] = Field(min_length=1)


class InventoryDocPostRequest(CamelModel):
    """库存单据或调拨过账请求模型 (对应 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class InventoryDocReverseRequest(CamelModel):
    """库存单据整单红字冲销请求模型 (对应 OpenAPI InventoryDocReverseInput)."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    reason: StrictStr = Field(min_length=5, max_length=2000)

    @model_validator(mode="before")
    @classmethod
    def reject_partial_reverse(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and "lines" in data:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "库存单据仅支持整单红字冲销, 禁止按行部分冲销",
                details={"rule": "PARTIAL_REVERSE_FORBIDDEN"},
                status_code=422,
            )
        return data

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 5:
            raise ValueError("红字冲销原因至少需要 5 个字符")
        return cleaned


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _parse_path_uuid(raw: str, *, message: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_input_uuid(raw: str, *, field_name: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 必须是合法 UUID",
            details={"field": field_name},
            status_code=422,
        ) from exc


def _assert_not_transit_warehouse(session: Session, warehouse_id: UUID) -> Warehouse | None:
    if warehouse_id == TRANSIT_WAREHOUSE_ID:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "单据仓库不得指定系统在途仓",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    row = session.get(Warehouse, warehouse_id)
    if row is not None and row.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "单据仓库不得指定在途类型仓库",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    return row


def _doc_in_scope(
    scope: WarehouseScope,
    *,
    kind: str,
    warehouse_id: UUID | None,
    source_warehouse_id: UUID | None,
    destination_warehouse_id: UUID | None,
) -> bool:
    if isinstance(scope, AllWarehouses):
        return True
    if kind == "transfer":
        return warehouse_contains(scope, source_warehouse_id) and warehouse_contains(
            scope, destination_warehouse_id
        )
    return warehouse_contains(scope, warehouse_id)


def _require_doc_scope(
    scope: WarehouseScope,
    *,
    kind: str,
    warehouse_id: UUID | None,
    source_warehouse_id: UUID | None,
    destination_warehouse_id: UUID | None,
    for_read: bool,
) -> None:
    if _doc_in_scope(
        scope,
        kind=kind,
        warehouse_id=warehouse_id,
        source_warehouse_id=source_warehouse_id,
        destination_warehouse_id=destination_warehouse_id,
    ):
        return
    if for_read:
        raise not_found(message="库存单据不存在")
    raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")


def _line_dict(
    row: InventoryDoc,
    line: InventoryDocLine,
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "internalSku": line.internal_sku,
        "qty": line.qty,
    }
    if line.batch_id is not None:
        record["batchId"] = str(line.batch_id)
    elif row.kind in {"out", "transfer"}:
        record["batchId"] = "unbatched"
    effective_amount = (
        line.posted_amount_minor if line.posted_amount_minor is not None else line.amount_minor
    )
    if effective_amount is not None:
        record["amount"] = {
            "amountMinor": to_amount_minor(effective_amount),
            "currency": line.currency,
        }
    return permission_service.serialize(principal, record, _DOC_LINE_COST_FIELDS)


def _line_audit_snapshot(row: InventoryDoc, line: InventoryDocLine) -> dict[str, Any]:
    record: dict[str, Any] = {
        "internalSku": line.internal_sku,
        "qty": line.qty,
    }
    if line.batch_id is not None:
        record["batchId"] = str(line.batch_id)
    elif row.kind in {"out", "transfer"}:
        record["batchId"] = "unbatched"
    effective_amount = (
        line.posted_amount_minor if line.posted_amount_minor is not None else line.amount_minor
    )
    if effective_amount is not None:
        record["amount"] = {
            "amountMinor": to_amount_minor(effective_amount),
            "currency": line.currency,
        }
    return record


def inventory_doc_detail_dict(
    row: InventoryDoc,
    lines: list[InventoryDocLine],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """序列化库存单据详情为严格匹配 OpenAPI InventoryDocDetail 的 camelCase 字典."""
    payload: dict[str, Any] = {
        "id": str(row.id),
        "version": row.version,
        "kind": row.kind,
        "status": row.status,
    }
    if row.kind in {"in", "out"}:
        payload["warehouseId"] = str(row.warehouse_id)
    else:
        payload["sourceWarehouseId"] = str(row.source_warehouse_id)
        payload["destinationWarehouseId"] = str(row.destination_warehouse_id)
    payload["lines"] = [_line_dict(row, line, principal, permission_service) for line in lines]
    payload["updatedAt"] = row.updated_at.astimezone(UTC).isoformat()
    return payload


def _doc_audit_snapshot(row: InventoryDoc, lines: list[InventoryDocLine]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": str(row.id),
        "version": row.version,
        "kind": row.kind,
        "status": row.status,
    }
    if row.kind in {"in", "out"}:
        payload["warehouseId"] = str(row.warehouse_id)
    else:
        payload["sourceWarehouseId"] = str(row.source_warehouse_id)
        payload["destinationWarehouseId"] = str(row.destination_warehouse_id)
    if row.reverse_reason is not None:
        payload["reverseReason"] = row.reverse_reason
    payload["lines"] = [_line_audit_snapshot(row, line) for line in lines]
    payload["updatedAt"] = row.updated_at.astimezone(UTC).isoformat()
    return payload


def _resolve_line_batch_id(
    session: Session,
    *,
    kind: str,
    internal_sku: str,
    raw_batch_id: str | None,
) -> UUID | None:
    if raw_batch_id is None:
        if kind in {"out", "transfer"}:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "出库单和调拨单行必须提供 batchId (可传 unbatched)",
                status_code=422,
            )
        return None
    if raw_batch_id == "unbatched":
        return None
    parsed_batch_id = _parse_input_uuid(raw_batch_id, field_name="batchId")
    batch = session.get(Batch, parsed_batch_id)
    if batch is None:
        raise not_found(message="批次不存在")
    if batch.internal_sku != internal_sku:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "批次与 internalSku 不匹配",
            details={"batchId": str(parsed_batch_id), "internalSku": internal_sku},
            status_code=422,
        )
    return parsed_batch_id


def _validate_create_lines(
    session: Session,
    *,
    kind: str,
    lines: list[InventoryDocLineInput],
) -> list[dict[str, Any]]:
    validated: list[dict[str, Any]] = []
    for index, line in enumerate(lines, start=1):
        if kind == "in":
            if line.amount is None:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "入库单行必须提供 amount",
                    details={"rule": "AMOUNT_REQUIRED", "lineNo": index},
                    status_code=422,
                )
            if isinstance(line.amount.amount_minor, bool) or line.amount.amount_minor < 0:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "入库金额 amountMinor 必须为非负整数",
                    details={"lineNo": index},
                    status_code=422,
                )
            if line.amount.currency != "CNY":
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "库存单据金额仅支持 CNY 币种",
                    details={"currency": line.amount.currency, "lineNo": index},
                    status_code=422,
                )
            amount_minor: int | None = line.amount.amount_minor
            currency = line.amount.currency
        else:
            if line.amount is not None or "amount" in line.model_fields_set:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "出库和调拨行不得携带 amount",
                    details={"rule": "AMOUNT_NOT_ACCEPTED", "lineNo": index},
                    status_code=422,
                )
            amount_minor = None
            currency = "CNY"
        resolved_batch_id = _resolve_line_batch_id(
            session,
            kind=kind,
            internal_sku=line.internal_sku,
            raw_batch_id=line.batch_id,
        )
        validated.append(
            {
                "line_no": index,
                "internal_sku": line.internal_sku,
                "qty": line.qty,
                "batch_id": resolved_batch_id,
                "amount_minor": amount_minor,
                "currency": currency,
            }
        )
    return validated


def _load_doc_lines(session: Session, doc_id: UUID) -> list[InventoryDocLine]:
    return list(
        session.scalars(
            select(InventoryDocLine)
            .where(InventoryDocLine.doc_id == doc_id)
            .order_by(InventoryDocLine.line_no.asc())
        )
    )


def list_inventory_docs(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前用户仓库数据范围内的库存单据列表."""
    permission_service.require(principal, "stock_entry:read")
    scope = permission_service.warehouse_scope(principal, "InventoryDoc")
    if isinstance(scope, AllWarehouses):
        statement = select(InventoryDoc)
    elif len(scope) == 0:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        authorized_ids = scope
        statement = select(InventoryDoc).where(
            or_(
                and_(
                    InventoryDoc.kind.in_(("in", "out")),
                    InventoryDoc.warehouse_id.in_(authorized_ids),
                ),
                and_(
                    InventoryDoc.kind == "transfer",
                    InventoryDoc.source_warehouse_id.in_(authorized_ids),
                    InventoryDoc.destination_warehouse_id.in_(authorized_ids),
                ),
            )
        )

    if q:
        pattern = f"%{q}%"
        has_matching_line = exists().where(
            InventoryDocLine.doc_id == InventoryDoc.id,
            InventoryDocLine.internal_sku.ilike(pattern),
        )
        statement = statement.where(
            or_(
                InventoryDoc.kind.ilike(pattern),
                InventoryDoc.status.ilike(pattern),
                has_matching_line,
            )
        )

    if sort is None:
        ordering: tuple[Any, ...] = (InventoryDoc.updated_at.desc(), InventoryDoc.id.desc())
    else:
        descending = sort.startswith("-")
        sort_key = sort[1:] if descending else sort
        if sort_key not in _SORT_COLUMNS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
        column = _SORT_COLUMNS[sort_key]
        ordering = (
            column.desc() if descending else column.asc(),
            InventoryDoc.id.desc() if descending else InventoryDoc.id.asc(),
        )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    if not rows:
        return {"items": [], "page": page, "pageSize": page_size, "total": total}

    doc_ids = [row.id for row in rows]
    all_lines = list(
        session.scalars(
            select(InventoryDocLine)
            .where(InventoryDocLine.doc_id.in_(doc_ids))
            .order_by(InventoryDocLine.doc_id.asc(), InventoryDocLine.line_no.asc())
        )
    )
    lines_by_doc: dict[UUID, list[InventoryDocLine]] = {doc_id: [] for doc_id in doc_ids}
    for line in all_lines:
        lines_by_doc[line.doc_id].append(line)

    items = [
        inventory_doc_detail_dict(row, lines_by_doc[row.id], principal, permission_service)
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def get_inventory_doc(
    session: Session,
    principal: Principal,
    doc_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单条库存单据详情, 范围外读返回 404, 成本字段按 sku.cost:read 裁剪."""
    permission_service.require(principal, "stock_entry:read")
    scope = permission_service.warehouse_scope(principal, "InventoryDoc")
    doc_id = _parse_path_uuid(doc_id_raw, message="库存单据不存在")
    row = session.get(InventoryDoc, doc_id)
    if row is None:
        raise not_found(message="库存单据不存在")
    _require_doc_scope(
        scope,
        kind=row.kind,
        warehouse_id=row.warehouse_id,
        source_warehouse_id=row.source_warehouse_id,
        destination_warehouse_id=row.destination_warehouse_id,
        for_read=True,
    )
    lines = _load_doc_lines(session, row.id)
    return inventory_doc_detail_dict(row, lines, principal, permission_service)


def create_inventory_doc(
    session: Session,
    principal: Principal,
    payload: InventoryDocCreateRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建入库/出库/调拨草稿 (medium 风险, AI 自动执行并写入 24 小时可撤销凭证)."""
    permission_service.require(principal, "stock_entry:create")
    scope = permission_service.warehouse_scope(principal, "InventoryDoc")

    warehouse_id: UUID | None
    source_warehouse_id: UUID | None
    destination_warehouse_id: UUID | None

    if payload.kind in {"in", "out"}:
        if payload.warehouse_id is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "入库单与出库单必须提供 warehouseId",
                details={"rule": "WAREHOUSE_REQUIRED"},
                status_code=422,
            )
        if payload.source_warehouse_id is not None or payload.destination_warehouse_id is not None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "入库单与出库单不得提供调拨源/目的仓字段",
                status_code=422,
            )
        warehouse_id = _parse_input_uuid(payload.warehouse_id, field_name="warehouseId")
        source_warehouse_id = None
        destination_warehouse_id = None
        wh_row = _assert_not_transit_warehouse(session, warehouse_id)
        _require_doc_scope(
            scope,
            kind=payload.kind,
            warehouse_id=warehouse_id,
            source_warehouse_id=None,
            destination_warehouse_id=None,
            for_read=False,
        )
        if wh_row is None:
            raise not_found(message="仓库不存在")
    else:
        if payload.warehouse_id is not None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "调拨单不得提供 warehouseId",
                status_code=422,
            )
        if payload.source_warehouse_id is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "调拨单必须提供 sourceWarehouseId",
                details={"rule": "ORIGIN_WAREHOUSE_REQUIRED"},
                status_code=422,
            )
        if payload.destination_warehouse_id is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "调拨单必须提供 destinationWarehouseId",
                details={"rule": "WAREHOUSE_REQUIRED"},
                status_code=422,
            )
        warehouse_id = None
        source_warehouse_id = _parse_input_uuid(
            payload.source_warehouse_id, field_name="sourceWarehouseId"
        )
        destination_warehouse_id = _parse_input_uuid(
            payload.destination_warehouse_id, field_name="destinationWarehouseId"
        )
        if source_warehouse_id == destination_warehouse_id:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "调拨发出仓与目的仓不能相同",
                status_code=422,
            )
        src_row = _assert_not_transit_warehouse(session, source_warehouse_id)
        dst_row = _assert_not_transit_warehouse(session, destination_warehouse_id)
        _require_doc_scope(
            scope,
            kind=payload.kind,
            warehouse_id=None,
            source_warehouse_id=source_warehouse_id,
            destination_warehouse_id=destination_warehouse_id,
            for_read=False,
        )
        if src_row is None or dst_row is None:
            raise not_found(message="仓库不存在")

    validated_lines = _validate_create_lines(session, kind=payload.kind, lines=payload.lines)
    doc_id = uuid4()
    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = InventoryDoc(
            id=doc_id,
            kind=payload.kind,
            warehouse_id=warehouse_id,
            source_warehouse_id=source_warehouse_id,
            destination_warehouse_id=destination_warehouse_id,
            status="draft",
            reverse_reason=None,
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
            posted_at=None,
            reversed_at=None,
        )
        session.add(row)
        line_rows: list[InventoryDocLine] = []
        for item in validated_lines:
            amount_dec = (
                Decimal(item["amount_minor"]).scaleb(-4)
                if item["amount_minor"] is not None
                else None
            )
            line_row = InventoryDocLine(
                id=uuid4(),
                doc_id=doc_id,
                line_no=item["line_no"],
                internal_sku=item["internal_sku"],
                qty=item["qty"],
                batch_id=item["batch_id"],
                amount_minor=amount_dec,
                currency=item["currency"],
                posted_amount_minor=None,
            )
            line_rows.append(line_row)
            session.add(line_row)
        session.flush()

        # before 仅保留仓库键供 AgentUndo 复核 warehouse_scope, 不含 status 以便走 cancel_draft.
        undo_scope_before: dict[str, Any] = (
            {"warehouseId": str(warehouse_id)}
            if payload.kind in {"in", "out"}
            else {
                "sourceWarehouseId": str(source_warehouse_id),
                "destinationWarehouseId": str(destination_warehouse_id),
            }
        )
        after_audit = _doc_audit_snapshot(row, line_rows)
        response_view = inventory_doc_detail_dict(row, line_rows, principal, permission_service)
        return {
            **response_view,
            **action_audit(before=undo_scope_before, after=after_audit),
            "undo": {
                "action": "InventoryDoc.cancel_draft",
                "payload": {"permission": "stock_entry:write"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_entry:create",
            risk_tier=RiskTier.MEDIUM,
            action="InventoryDoc.create",
            entity="InventoryDoc",
            entity_id=doc_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_inventory_doc_post(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    doc_id: UUID,
    *,
    route_kind: str,
    expected_version: int,
) -> dict[str, Any]:
    stmt = select(InventoryDoc).where(InventoryDoc.id == doc_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="库存单据不存在")

    scope = permission_service.warehouse_scope(principal, "InventoryDoc")
    _require_doc_scope(
        scope,
        kind=row.kind,
        warehouse_id=row.warehouse_id,
        source_warehouse_id=row.source_warehouse_id,
        destination_warehouse_id=row.destination_warehouse_id,
        for_read=False,
    )
    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
        )
    if route_kind == "doc" and row.kind == "transfer":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "调拨单必须通过 /inventory/transfers/{id}/post 过账",
            details={"rule": "TRANSFER_PATH_REQUIRED"},
            status_code=422,
        )
    if route_kind == "transfer" and row.kind != "transfer":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "非调拨单不得通过调拨过账路径",
            details={"kind": row.kind},
            status_code=422,
        )
    if route_kind == "doc" and row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的入库或出库单可过账",
            status_code=409,
        )
    if route_kind == "transfer" and row.status not in {"draft", "in_transit"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前调拨单状态不可过账",
            status_code=409,
        )

    lines = _load_doc_lines(session, row.id)
    before = _doc_audit_snapshot(row, lines)
    now = datetime.now(UTC)

    if row.kind == "in":
        assert row.warehouse_id is not None
        for line in lines:
            assert line.amount_minor is not None
            amount_minor = to_amount_minor(line.amount_minor)
            post_stock_movement(
                session,
                warehouse_id=row.warehouse_id,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_delta=line.qty,
                value_delta_minor=amount_minor,
                source_type="inventory_doc_in",
                source_id=row.id,
                posted_at=now,
                currency=line.currency,
                is_sellable=True,
            )
            line.posted_amount_minor = Decimal(amount_minor).scaleb(-4)
        row.status = "posted"
        row.posted_at = now
    elif row.kind == "out":
        assert row.warehouse_id is not None
        for line in lines:
            mv = post_stock_movement(
                session,
                warehouse_id=row.warehouse_id,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_delta=-line.qty,
                value_delta_minor=None,
                source_type="inventory_doc_out",
                source_id=row.id,
                posted_at=now,
                currency=line.currency,
                is_sellable=True,
            )
            issued_amount = -to_amount_minor(mv.value_delta_minor)
            line.posted_amount_minor = Decimal(issued_amount).scaleb(-4)
        row.status = "posted"
        row.posted_at = now
    elif row.status == "draft":
        assert row.source_warehouse_id is not None
        for line in lines:
            src_mv = post_stock_movement(
                session,
                warehouse_id=row.source_warehouse_id,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_delta=-line.qty,
                value_delta_minor=None,
                source_type="inventory_doc_transfer_depart",
                source_id=row.id,
                posted_at=now,
                currency=line.currency,
                is_sellable=True,
            )
            move_amount = -to_amount_minor(src_mv.value_delta_minor)
            post_stock_movement(
                session,
                warehouse_id=TRANSIT_WAREHOUSE_ID,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_delta=line.qty,
                value_delta_minor=move_amount,
                source_type="inventory_doc_transfer_in_transit",
                source_id=row.id,
                posted_at=now,
                currency=line.currency,
                is_sellable=True,
            )
            line.posted_amount_minor = Decimal(move_amount).scaleb(-4)
        row.status = "in_transit"
    else:
        assert row.destination_warehouse_id is not None
        for line in lines:
            assert line.posted_amount_minor is not None
            move_amount = to_amount_minor(line.posted_amount_minor)
            post_stock_movement(
                session,
                warehouse_id=TRANSIT_WAREHOUSE_ID,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_delta=-line.qty,
                value_delta_minor=-move_amount,
                source_type="inventory_doc_transfer_transit_out",
                source_id=row.id,
                posted_at=now,
                currency=line.currency,
                is_sellable=True,
            )
            post_stock_movement(
                session,
                warehouse_id=row.destination_warehouse_id,
                internal_sku=line.internal_sku,
                batch_id=line.batch_id,
                qty_delta=line.qty,
                value_delta_minor=move_amount,
                source_type="inventory_doc_transfer_arrive",
                source_id=row.id,
                posted_at=now,
                currency=line.currency,
                is_sellable=True,
            )
        row.status = "posted"
        row.posted_at = now

    row.version += 1
    row.updated_at = now
    session.flush()
    after = _doc_audit_snapshot(row, lines)
    response_view = inventory_doc_detail_dict(row, lines, principal, permission_service)
    return {**response_view, **action_audit(before=before, after=after)}


def _execute_inventory_doc_reverse(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    doc_id: UUID,
    *,
    reason: str,
    expected_version: int,
) -> dict[str, Any]:
    stmt = select(InventoryDoc).where(InventoryDoc.id == doc_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="库存单据不存在")

    scope = permission_service.warehouse_scope(principal, "InventoryDoc")
    _require_doc_scope(
        scope,
        kind=row.kind,
        warehouse_id=row.warehouse_id,
        source_warehouse_id=row.source_warehouse_id,
        destination_warehouse_id=row.destination_warehouse_id,
        for_read=False,
    )
    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
        )
    if row.status not in {"in_transit", "posted"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅在途或已过账库存单据可红字冲销",
            status_code=409,
        )

    lines = _load_doc_lines(session, row.id)
    before = _doc_audit_snapshot(row, lines)
    now = datetime.now(UTC)

    movements = list(
        session.scalars(
            select(StockMovement).where(
                StockMovement.source_id == row.id,
                StockMovement.source_type != "inventory_doc_reverse",
            )
        )
    )
    ordered_movements = sorted(
        movements,
        key=lambda mv: (
            _REVERSE_ORDER_PRIORITY[mv.source_type],
            -mv.posted_at.timestamp(),
            str(mv.id),
        ),
    )
    for mv in ordered_movements:
        post_stock_movement(
            session,
            warehouse_id=mv.warehouse_id,
            internal_sku=mv.internal_sku,
            batch_id=mv.batch_id,
            qty_delta=-mv.qty_delta,
            value_delta_minor=-to_amount_minor(mv.value_delta_minor),
            source_type="inventory_doc_reverse",
            source_id=row.id,
            posted_at=now,
            currency=mv.currency,
            is_sellable=True,
        )

    row.status = "reversed"
    row.reverse_reason = reason
    row.reversed_at = now
    row.updated_at = now
    row.version += 1
    session.flush()
    after = _doc_audit_snapshot(row, lines)
    response_view = inventory_doc_detail_dict(row, lines, principal, permission_service)
    return {**response_view, **action_audit(before=before, after=after)}


def post_inventory_doc(
    session: Session,
    principal: Principal,
    doc_id_raw: str,
    payload: InventoryDocPostRequest,
    *,
    route_kind: Literal["doc", "transfer"],
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """过账入库/出库单或两段式调拨单 (high 风险)."""
    permission_service.require(principal, "stock_entry:write")
    scope = permission_service.warehouse_scope(principal, "InventoryDoc")
    doc_id = _parse_path_uuid(doc_id_raw, message="库存单据不存在")
    row = session.get(InventoryDoc, doc_id)
    if row is None:
        raise not_found(message="库存单据不存在")
    _require_doc_scope(
        scope,
        kind=row.kind,
        warehouse_id=row.warehouse_id,
        source_warehouse_id=row.source_warehouse_id,
        destination_warehouse_id=row.destination_warehouse_id,
        for_read=False,
    )
    if route_kind == "doc" and row.kind == "transfer":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "调拨单必须通过 /inventory/transfers/{id}/post 过账",
            details={"rule": "TRANSFER_PATH_REQUIRED"},
            status_code=422,
        )
    if route_kind == "transfer" and row.kind != "transfer":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "非调拨单不得通过调拨过账路径",
            details={"kind": row.kind},
            status_code=422,
        )

    payload_data = {
        **payload.model_dump(by_alias=True, mode="json", exclude_unset=True),
        "routeKind": route_kind,
    }
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="InventoryDoc.post",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if route_kind == "doc" and row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的入库或出库单可过账",
            status_code=409,
        )
    if route_kind == "transfer" and row.status not in {"draft", "in_transit"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前调拨单状态不可过账",
            status_code=409,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_entry:write",
            risk_tier=RiskTier.HIGH,
            action="InventoryDoc.post",
            entity="InventoryDoc",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_inventory_doc_post(
                session,
                principal,
                permission_service,
                row.id,
                route_kind=route_kind,
                expected_version=row.version,
            ),
        ),
    )


def reverse_inventory_doc(
    session: Session,
    principal: Principal,
    doc_id_raw: str,
    payload: InventoryDocReverseRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """整单红字冲回在途或已过账库存单据 (high 风险)."""
    permission_service.require(principal, "stock_entry:cancel")
    scope = permission_service.warehouse_scope(principal, "InventoryDoc")
    doc_id = _parse_path_uuid(doc_id_raw, message="库存单据不存在")
    row = session.get(InventoryDoc, doc_id)
    if row is None:
        raise not_found(message="库存单据不存在")
    _require_doc_scope(
        scope,
        kind=row.kind,
        warehouse_id=row.warehouse_id,
        source_warehouse_id=row.source_warehouse_id,
        destination_warehouse_id=row.destination_warehouse_id,
        for_read=False,
    )

    payload_data = payload.model_dump(by_alias=True, mode="json")
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="InventoryDoc.reverse",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status not in {"in_transit", "posted"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅在途或已过账库存单据可红字冲销",
            status_code=409,
        )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="stock_entry:cancel",
            risk_tier=RiskTier.HIGH,
            action="InventoryDoc.reverse",
            entity="InventoryDoc",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_inventory_doc_reverse(
                session,
                principal,
                permission_service,
                row.id,
                reason=payload.reason,
                expected_version=row.version,
            ),
        ),
    )


def inventory_doc_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与校验的当前单据版本号读取."""
    row = session.get(InventoryDoc, UUID(entity_id))
    if row is None:
        raise not_found(message="库存单据不存在")
    return row.version


def apply_inventory_doc_post(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 InventoryDoc.post."""
    effect_payload = effect["payload"]
    return _execute_inventory_doc_post(
        session,
        principal,
        permission_service,
        UUID(effect["entityId"]),
        route_kind=str(effect_payload["routeKind"]),
        expected_version=int(effect["boundVersion"]),
    )


def apply_inventory_doc_reverse(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 InventoryDoc.reverse."""
    effect_payload = effect["payload"]
    return _execute_inventory_doc_reverse(
        session,
        principal,
        permission_service,
        UUID(effect["entityId"]),
        reason=str(effect_payload["reason"]).strip(),
        expected_version=int(effect["boundVersion"]),
    )


register_effect("InventoryDoc.post", apply_inventory_doc_post, inventory_doc_version)
register_effect("InventoryDoc.reverse", apply_inventory_doc_reverse, inventory_doc_version)

__all__ = [
    "InventoryDocCreateRequest",
    "InventoryDocLineInput",
    "InventoryDocPostRequest",
    "InventoryDocReverseRequest",
    "apply_inventory_doc_post",
    "apply_inventory_doc_reverse",
    "create_inventory_doc",
    "get_inventory_doc",
    "inventory_doc_detail_dict",
    "inventory_doc_version",
    "list_inventory_docs",
    "post_inventory_doc",
    "reverse_inventory_doc",
]
