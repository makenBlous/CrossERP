"""头程运单领域服务、高风险审批生效回调与请求模型。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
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
    Batch,
    Carrier,
    EntityEvent,
    EntityVersion,
    FreightCheck,
    RateCard,
    Shipment,
    ShipmentCharge,
    ShipmentLine,
    Sku,
    TrackingEvent,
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

SHIPMENT_STATUSES = frozenset({"planned", "in_transit", "arrived", "closed"})
SHIPMENT_CHARGE_TYPES = frozenset({"freight", "duty", "customs", "port", "storage", "accessory"})

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_POSITIVE_DECIMAL_PATTERN = re.compile(r"^\d+(?:\.\d{1,8})?$")
_CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")

_SHIPMENT_SORT_COLUMNS: dict[str, Any] = {
    "id": Shipment.id,
    "carrierId": Shipment.carrier_id,
    "originWarehouseId": Shipment.origin_warehouse_id,
    "destinationWarehouseId": Shipment.destination_warehouse_id,
    "status": Shipment.status,
    "eta": Shipment.eta,
    "version": Shipment.version,
    "createdAt": Shipment.created_at,
    "updatedAt": Shipment.updated_at,
}


def _strip_required(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_required(value, field_name)


def _reject_numeric_timestamp(value: Any) -> Any:
    if type(value) in {int, float, bool}:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "occurredAt 必须是合法 ISO-8601 日期时间字符串",
            details={"field": "occurredAt"},
            status_code=422,
        )
    return value


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "occurredAt 必须包含时区信息",
            details={"field": "occurredAt"},
            status_code=422,
        )
    return value.astimezone(UTC)


class ShipmentLineInput(CamelModel):
    """新建头程运单行模型。"""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    qty: StrictInt = Field(ge=1)
    batch_id: StrictStr | None = Field(default=None, alias="batchId", min_length=1, max_length=64)

    @field_validator("internal_sku")
    @classmethod
    def validate_sku(cls, value: str) -> str:
        return _strip_required(value, "internalSku")

    @field_validator("batch_id")
    @classmethod
    def validate_batch_id(cls, value: str | None) -> str | None:
        return _strip_optional(value, "batchId")


class ShipmentCreateInput(CamelModel):
    """新建头程运单请求模型 (对应 OpenAPI ShipmentCreateInput)."""

    carrier_id: StrictStr = Field(alias="carrierId", min_length=1, max_length=64)
    origin_warehouse_id: StrictStr = Field(
        alias="originWarehouseId", min_length=1, max_length=64
    )
    destination_warehouse_id: StrictStr = Field(
        alias="destinationWarehouseId", min_length=1, max_length=64
    )
    eta: date | None = Field(default=None)
    lines: list[ShipmentLineInput] = Field(min_length=1)

    @field_validator("carrier_id", "origin_warehouse_id", "destination_warehouse_id")
    @classmethod
    def validate_ids(cls, value: str) -> str:
        return _strip_required(value, "id")

    @field_validator("eta", mode="before")
    @classmethod
    def validate_eta_raw(cls, value: Any) -> Any:
        if value is not None:
            if type(value) is not str and type(value) is not date:
                raise ValueError("eta 必须是 YYYY-MM-DD 格式的日期字符串")
            if type(value) is str and not _DATE_PATTERN.fullmatch(value):
                raise ValueError("eta 必须是 YYYY-MM-DD 格式的日期字符串")
        return value


class ShipmentMoneyInput(CamelModel):
    """头程费用金额模型 (对应 OpenAPI Money)."""

    amount_minor: StrictInt = Field(alias="amountMinor", ge=0)
    currency: StrictStr = Field(min_length=3, max_length=3)

    @field_validator("amount_minor")
    @classmethod
    def validate_int64(cls, value: int) -> int:
        if value > 2**63 - 1:
            raise ValueError("amountMinor 超出 int64 上限")
        return value

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        if not _CURRENCY_PATTERN.fullmatch(value):
            raise ValueError("currency 必须是 3 位大写字母")
        return value


class ShipmentChargeItemInput(CamelModel):
    """头程费用单行输入模型。"""

    charge_type: Literal["freight", "duty", "customs", "port", "storage", "accessory"] = Field(
        alias="chargeType"
    )
    amount: ShipmentMoneyInput
    rate: StrictStr | None = Field(default=None)


class ShipmentChargesInput(CamelModel):
    """录入头程费用请求模型 (对应 OpenAPI ShipmentChargesInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    charges: list[ShipmentChargeItemInput] = Field(min_length=1)


class ShipmentDepartInput(CamelModel):
    """头程发运请求模型 (对应 OpenAPI ShipmentDepartInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    occurred_at: datetime = Field(alias="occurredAt")

    @field_validator("occurred_at", mode="before")
    @classmethod
    def reject_numeric_occurred_at(cls, value: Any) -> Any:
        return _reject_numeric_timestamp(value)

    @field_validator("occurred_at")
    @classmethod
    def validate_occurred_at(cls, value: datetime) -> datetime:
        return _require_aware_utc(value)


class ShipmentArriveInput(CamelModel):
    """头程到仓请求模型 (对应 OpenAPI ShipmentArriveInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    occurred_at: datetime = Field(alias="occurredAt")

    @field_validator("occurred_at", mode="before")
    @classmethod
    def reject_numeric_occurred_at(cls, value: Any) -> Any:
        return _reject_numeric_timestamp(value)

    @field_validator("occurred_at")
    @classmethod
    def validate_occurred_at(cls, value: datetime) -> datetime:
        return _require_aware_utc(value)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _shipment_scopes(
    principal: Principal, permission_service: PermissionService
) -> WarehouseScope:
    """触发店铺与仓库范围解析, 拦截任意未实现维度."""
    permission_service.store_scope(principal, "Shipment")
    return permission_service.warehouse_scope(principal, "Shipment")


def _shipment_in_scope(scope: WarehouseScope, origin_id: UUID, dest_id: UUID) -> bool:
    if isinstance(scope, AllWarehouses):
        return True
    return warehouse_contains(scope, origin_id) and warehouse_contains(scope, dest_id)


def _require_shipment_scope(
    scope: WarehouseScope,
    origin_id: UUID,
    dest_id: UUID,
    *,
    for_read: bool,
) -> None:
    if _shipment_in_scope(scope, origin_id, dest_id):
        return
    if for_read:
        raise not_found(message="头程运单不存在")
    raise APIError(
        ErrorCode.DATA_SCOPE_DENIED,
        "超出仓库数据范围",
        details={
            "originWarehouseId": str(origin_id),
            "destinationWarehouseId": str(dest_id),
        },
        status_code=403,
    )


def _parse_entity_uuid(raw_id: str, *, message: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_input_uuid(raw_id: str, *, field_name: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"{field_name} 必须是合法 UUID",
            details={"field": field_name},
            status_code=422,
        ) from exc


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _round_half_up_fraction(value: Fraction) -> int:
    """对任意 Fraction 执行纯整数四舍五入 (ROUND_HALF_UP)。"""
    sign = -1 if value < 0 else 1
    abs_val = abs(value)
    quotient, remainder = divmod(abs_val.numerator, abs_val.denominator)
    if remainder * 2 >= abs_val.denominator:
        quotient += 1
    return sign * quotient


def _load_shipment_lines(session: Session, shipment_id: UUID) -> list[ShipmentLine]:
    return list(
        session.scalars(
            select(ShipmentLine)
            .where(ShipmentLine.shipment_id == shipment_id)
            .order_by(ShipmentLine.line_no.asc(), ShipmentLine.id.asc())
        )
    )


def _load_shipment_charges(session: Session, shipment_id: UUID) -> list[ShipmentCharge]:
    return list(
        session.scalars(
            select(ShipmentCharge)
            .where(ShipmentCharge.shipment_id == shipment_id)
            .order_by(ShipmentCharge.created_at.asc(), ShipmentCharge.id.asc())
        )
    )


def _load_shipment(session: Session, shipment_id: UUID, *, lock_row: bool) -> Shipment:
    stmt = select(Shipment).where(Shipment.id == shipment_id)
    if lock_row and session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="头程运单不存在")
    return row


def shipment_detail_dict(
    row: Shipment,
    lines: Sequence[ShipmentLine],
    charges: Sequence[ShipmentCharge],
) -> dict[str, Any]:
    """序列化为严格匹配 OpenAPI ShipmentDetail 的 camelCase 字典。"""
    line_items: list[dict[str, Any]] = []
    for line in lines:
        item: dict[str, Any] = {
            "internalSku": line.internal_sku,
            "qty": line.qty,
        }
        if line.batch_id is not None:
            item["batchId"] = str(line.batch_id)
        line_items.append(item)

    charge_items: list[dict[str, Any]] = [
        {
            "chargeType": charge.charge_type,
            "amount": {
                "amountMinor": to_amount_minor(charge.amount_minor),
                "currency": charge.currency,
            },
        }
        for charge in charges
    ]

    result: dict[str, Any] = {
        "id": str(row.id),
        "version": row.version,
        "status": row.status,
        "carrierId": str(row.carrier_id),
        "originWarehouseId": str(row.origin_warehouse_id),
        "destinationWarehouseId": str(row.destination_warehouse_id),
        "lines": line_items,
        "charges": charge_items,
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.eta is not None:
        result["eta"] = row.eta.isoformat()
    return result


def _shipment_audit_snapshot(
    row: Shipment,
    lines: Sequence[ShipmentLine],
    charges: Sequence[ShipmentCharge],
) -> dict[str, Any]:
    snapshot = shipment_detail_dict(row, lines, charges)
    snapshot["lineMoves"] = [
        {
            "lineNo": line.line_no,
            "internalSku": line.internal_sku,
            "qty": line.qty,
            "batchId": None if line.batch_id is None else str(line.batch_id),
            "moveAmountMinor": (
                None if line.move_amount_minor is None else to_amount_minor(line.move_amount_minor)
            ),
        }
        for line in lines
    ]
    snapshot["chargeDetails"] = [
        {
            "id": str(charge.id),
            "chargeType": charge.charge_type,
            "amountMinor": to_amount_minor(charge.amount_minor),
            "currency": charge.currency,
            "fxRate": None if charge.fx_rate is None else format(charge.fx_rate, "f"),
            "baseAmountMinor": to_amount_minor(charge.base_amount_minor),
        }
        for charge in charges
    ]
    if row.last_tracking_at is not None:
        snapshot["lastTrackingAt"] = row.last_tracking_at.astimezone(UTC).isoformat()
    return snapshot


def _ensure_baseline_entity_version(
    session: Session,
    row: Shipment,
    lines: Sequence[ShipmentLine],
    charges: Sequence[ShipmentCharge],
) -> None:
    """为直接插入测试数据库的运单补齐基线 EntityVersion, 避免版本对齐失败."""
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "Shipment",
            EntityVersion.entity_id == str(row.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="Shipment",
                entity_id=str(row.id),
                version=int(row.version),
                changed_at=row.created_at,
                actor_type="human",
                actor_id=None,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="Shipment.create",
                before_json=None,
                after_json=shipment_detail_dict(row, lines, charges),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (Shipment.created_at.desc(), Shipment.id.asc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _SHIPMENT_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _SHIPMENT_SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        Shipment.id.desc() if descending else Shipment.id.asc(),
    )


def list_shipments(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询头程运单列表 (仅返回发出仓与目的仓均在权限范围内的运单)。"""
    permission_service.require(principal, "shipment:read")
    w_scope = _shipment_scopes(principal, permission_service)

    statement = select(Shipment)
    if isinstance(w_scope, AllWarehouses):
        pass
    elif not w_scope:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}
    else:
        statement = statement.where(
            Shipment.origin_warehouse_id.in_(w_scope),
            Shipment.destination_warehouse_id.in_(w_scope),
        )
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                Shipment.status.like(pattern),
                sa_cast(Shipment.id, String).like(pattern),
                exists(
                    select(ShipmentLine.id).where(
                        ShipmentLine.shipment_id == Shipment.id,
                        ShipmentLine.internal_sku.like(pattern),
                    )
                ),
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
    items = [
        shipment_detail_dict(
            row,
            _load_shipment_lines(session, row.id),
            _load_shipment_charges(session, row.id),
        )
        for row in rows
    ]
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_shipment(
    session: Session,
    principal: Principal,
    shipment_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单笔头程运单详情 (范围外单条返回 404)。"""
    permission_service.require(principal, "shipment:read")
    w_scope = _shipment_scopes(principal, permission_service)
    shipment_id = _parse_entity_uuid(shipment_id_raw, message="头程运单不存在")
    row = _load_shipment(session, shipment_id, lock_row=False)
    _require_shipment_scope(
        w_scope,
        row.origin_warehouse_id,
        row.destination_warehouse_id,
        for_read=True,
    )
    return shipment_detail_dict(
        row,
        _load_shipment_lines(session, row.id),
        _load_shipment_charges(session, row.id),
    )


def _validate_shipment_create_inputs(
    session: Session,
    *,
    origin_wh: Warehouse,
    dest_wh: Warehouse,
    carrier: Carrier,
    lines: Sequence[ShipmentLineInput],
) -> list[dict[str, Any]]:
    """校验非 transit 仓、异仓、承运商状态及运单行 SKU/批次存在性。"""
    if (
        origin_wh.id == TRANSIT_WAREHOUSE_ID
        or origin_wh.kind == "transit"
        or dest_wh.id == TRANSIT_WAREHOUSE_ID
        or dest_wh.kind == "transit"
    ):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "头程运单不得指定系统在途仓",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    if origin_wh.id == dest_wh.id:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "头程发出仓与目的仓不能相同",
            details={"field": "destinationWarehouseId"},
            status_code=422,
        )
    if carrier.status != "active":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "承运商已停用, 无法新建头程运单",
            details={"field": "carrierId"},
            status_code=422,
        )

    validated_lines: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        sku_id = session.scalar(
            select(Sku.id).where(Sku.internal_sku == line.internal_sku).limit(1)
        )
        if sku_id is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "运单行内部 SKU 不存在",
                details={"field": "lines", "index": index, "internalSku": line.internal_sku},
                status_code=422,
            )
        if line.batch_id is not None:
            parsed_batch_id: UUID | None = _parse_input_uuid(line.batch_id, field_name="batchId")
            batch_row = session.get(Batch, parsed_batch_id)
            if batch_row is None or batch_row.internal_sku != line.internal_sku:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "运单行批次不存在或与 SKU 不匹配",
                    details={"field": "lines", "index": index, "batchId": line.batch_id},
                    status_code=422,
                )
        else:
            parsed_batch_id = None
        validated_lines.append(
            {
                "line_no": index + 1,
                "internal_sku": line.internal_sku,
                "qty": line.qty,
                "batch_id": parsed_batch_id,
            }
        )
    return validated_lines


def create_shipment(
    session: Session,
    principal: Principal,
    payload: ShipmentCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建头程运单 (medium 风险, 24h 可逆作废)."""
    permission_service.require(principal, "shipment:create")
    w_scope = _shipment_scopes(principal, permission_service)

    carrier_id = _parse_entity_uuid(payload.carrier_id, message="承运商不存在")
    origin_id = _parse_entity_uuid(payload.origin_warehouse_id, message="发出仓不存在")
    dest_id = _parse_entity_uuid(payload.destination_warehouse_id, message="目的仓不存在")

    origin_wh = session.get(Warehouse, origin_id)
    if origin_wh is None:
        if origin_id == TRANSIT_WAREHOUSE_ID:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "头程运单不得指定系统在途仓",
                details={"rule": "KIND_TRANSIT_FORBIDDEN"},
                status_code=422,
            )
        raise not_found(message="发出仓不存在")

    dest_wh = session.get(Warehouse, dest_id)
    if dest_wh is None:
        if dest_id == TRANSIT_WAREHOUSE_ID:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "头程运单不得指定系统在途仓",
                details={"rule": "KIND_TRANSIT_FORBIDDEN"},
                status_code=422,
            )
        raise not_found(message="目的仓不存在")

    carrier = session.get(Carrier, carrier_id)
    if carrier is None:
        raise not_found(message="承运商不存在")

    # 双仓范围校验优先于其余静态业务规则与幂等回放
    _require_shipment_scope(w_scope, origin_wh.id, dest_wh.id, for_read=False)

    validated_lines = _validate_shipment_create_inputs(
        session,
        origin_wh=origin_wh,
        dest_wh=dest_wh,
        carrier=carrier,
        lines=payload.lines,
    )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Shipment.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    shipment_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = Shipment(
            id=shipment_id,
            carrier_id=carrier.id,
            origin_warehouse_id=origin_wh.id,
            destination_warehouse_id=dest_wh.id,
            status="planned",
            eta=payload.eta,
            last_tracking_at=None,
            provenance_json=_provenance(principal, "Shipment.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        line_rows: list[ShipmentLine] = []
        for item in validated_lines:
            line_row = ShipmentLine(
                id=uuid4(),
                shipment_id=shipment_id,
                line_no=int(item["line_no"]),
                internal_sku=str(item["internal_sku"]),
                qty=int(item["qty"]),
                batch_id=item["batch_id"],
                move_amount_minor=None,
            )
            line_rows.append(line_row)
            session.add(line_row)
        session.flush()

        detail = shipment_detail_dict(row, line_rows, [])
        after_audit = _shipment_audit_snapshot(row, line_rows, [])
        return {
            **detail,
            **action_audit(
                before={
                    "originWarehouseId": str(row.origin_warehouse_id),
                    "destinationWarehouseId": str(row.destination_warehouse_id),
                    "status": "planned",
                },
                after=after_audit,
            ),
            "undo": {
                "action": "Shipment.cancel_planned",
                "payload": {"permission": "shipment:write"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:create",
            risk_tier=RiskTier.MEDIUM,
            action="Shipment.create",
            entity="Shipment",
            entity_id=shipment_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _validate_and_convert_charges(
    charges: Sequence[ShipmentChargeItemInput],
) -> list[dict[str, Any]]:
    """校验费用行币种与汇率并按 Fraction 整数半入折算本位币 (CNY) 万分位。"""
    converted: list[dict[str, Any]] = []
    for index, item in enumerate(charges):
        currency = item.amount.currency
        amount_minor = item.amount.amount_minor
        if currency == "CNY":
            if item.rate is not None:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "CNY 费用行不得提供汇率",
                    details={"rule": "AMOUNT_NOT_ACCEPTED", "index": index},
                    status_code=422,
                )
            base_minor = amount_minor
            rate_str = cast(str | None, None)
        else:
            if item.rate is None:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "非 CNY 费用行必须提供汇率",
                    details={"rule": "FX_RATE_REQUIRED", "index": index},
                    status_code=422,
                )
            if not _POSITIVE_DECIMAL_PATTERN.fullmatch(item.rate) or Decimal(item.rate) <= 0:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "rate 必须是大于 0 且最多 8 位小数的十进制字符串",
                    details={"field": "rate", "index": index},
                    status_code=422,
                )
            base_minor = _round_half_up_fraction(Fraction(amount_minor) * Fraction(item.rate))
            rate_str = item.rate

        converted_item: dict[str, Any] = {
            "chargeType": item.charge_type,
            "amountMinor": amount_minor,
            "currency": currency,
            "baseAmountMinor": base_minor,
        }
        if rate_str is not None:
            converted_item["rate"] = rate_str
        converted.append(converted_item)
    return converted


def _sync_freight_check(
    session: Session,
    principal: Principal,
    row: Shipment,
    lines: Sequence[ShipmentLine],
    all_charges: Sequence[ShipmentCharge],
    *,
    now: datetime,
) -> bool:
    """按匹配运价卡生成或更新 FreightCheck; 无匹配运价卡或币种不兼容时不生成."""
    dest_wh = session.get(Warehouse, row.destination_warehouse_id)
    if dest_wh is None:
        return False
    rate_card = session.scalar(
        select(RateCard)
        .where(
            RateCard.carrier_id == row.carrier_id,
            RateCard.zone == dest_wh.country,
            RateCard.charge_basis == "qty",
        )
        .order_by(RateCard.updated_at.desc(), RateCard.created_at.desc(), RateCard.id.desc())
        .limit(1)
    )
    if rate_card is None:
        return False

    total_qty = sum(line.qty for line in lines)
    matched_band = cast(dict[str, Any] | None, None)
    for band in rate_card.bands_json:
        min_inc = int(band["minInclusive"])
        in_upper = (
            "maxExclusive" not in band
            or band["maxExclusive"] is None
            or total_qty < int(band["maxExclusive"])
        )
        if total_qty >= min_inc and in_upper:
            matched_band = band
            break
    if matched_band is None:
        return False

    expected_minor = _round_half_up_fraction(
        Fraction(total_qty) * Fraction(str(matched_band["unitPrice"])) * 10000
    )
    expected_currency = rate_card.currency

    if all(charge.currency == expected_currency for charge in all_charges):
        billed_minor = sum(to_amount_minor(charge.amount_minor) for charge in all_charges)
        billed_currency = expected_currency
    elif expected_currency == "CNY":
        billed_minor = sum(to_amount_minor(charge.base_amount_minor) for charge in all_charges)
        billed_currency = "CNY"
    else:
        return False

    existing_fc = session.scalar(
        select(FreightCheck).where(FreightCheck.shipment_id == row.id)
    )
    expected_dec = Decimal(expected_minor).scaleb(-4)
    billed_dec = Decimal(billed_minor).scaleb(-4)
    if existing_fc is not None:
        if existing_fc.status != "open":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "该运单运费核对已处理, 无法继续更新",
                details={"freightCheckId": str(existing_fc.id), "status": existing_fc.status},
                status_code=409,
            )
        existing_fc.expected_amount = expected_dec
        existing_fc.expected_currency = expected_currency
        existing_fc.billed_amount = billed_dec
        existing_fc.billed_currency = billed_currency
        existing_fc.version += 1
        existing_fc.updated_at = now
    else:
        session.add(
            FreightCheck(
                id=uuid4(),
                shipment_id=row.id,
                expected_amount=expected_dec,
                expected_currency=expected_currency,
                billed_amount=billed_dec,
                billed_currency=billed_currency,
                status="open",
                resolution_note=None,
                provenance_json=_provenance(principal, "Shipment.charges"),
                version=1,
                created_at=now,
                updated_at=now,
            )
        )
    return True


def _execute_shipment_charges(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    shipment_id: UUID,
    *,
    expected_version: int,
    converted_charges: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    w_scope = _shipment_scopes(principal, permission_service)
    row = _load_shipment(session, shipment_id, lock_row=True)
    _require_shipment_scope(
        w_scope, row.origin_warehouse_id, row.destination_warehouse_id, for_read=False
    )
    if row.status == "closed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已关闭的头程运单不允许录入费用",
            details={"shipmentId": str(row.id), "status": row.status},
            status_code=409,
        )
    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
            status_code=409,
        )

    lines = _load_shipment_lines(session, row.id)
    prev_charges = _load_shipment_charges(session, row.id)
    before = _shipment_audit_snapshot(row, lines, prev_charges)

    now = datetime.now(UTC)
    new_charge_rows: list[ShipmentCharge] = []
    for item in converted_charges:
        fx_rate_val = Decimal(str(item["rate"])) if "rate" in item else None
        charge_row = ShipmentCharge(
            id=uuid4(),
            shipment_id=row.id,
            charge_type=str(item["chargeType"]),
            amount_minor=Decimal(int(item["amountMinor"])).scaleb(-4),
            currency=str(item["currency"]),
            fx_rate=fx_rate_val,
            base_amount_minor=Decimal(int(item["baseAmountMinor"])).scaleb(-4),
            created_at=now,
        )
        new_charge_rows.append(charge_row)
        session.add(charge_row)

    row.version += 1
    row.updated_at = now
    session.flush()

    all_charges = [*prev_charges, *new_charge_rows]
    _sync_freight_check(session, principal, row, lines, all_charges, now=now)

    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="logistics.charge.recorded",
            entity_type="Shipment",
            entity_id=str(row.id),
            action_id="Shipment.charges",
            payload_json={
                "shipmentId": str(row.id),
                "chargeCount": len(new_charge_rows),
                "version": row.version,
            },
            created_at=now,
        )
    )
    session.flush()

    after = _shipment_audit_snapshot(row, lines, all_charges)
    detail = shipment_detail_dict(row, lines, all_charges)
    return {**detail, **action_audit(before=before, after=after)}


def _execute_shipment_depart(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    shipment_id: UUID,
    *,
    expected_version: int,
    occurred_utc: datetime,
) -> dict[str, Any]:
    w_scope = _shipment_scopes(principal, permission_service)
    row = _load_shipment(session, shipment_id, lock_row=True)
    _require_shipment_scope(
        w_scope, row.origin_warehouse_id, row.destination_warehouse_id, for_read=False
    )
    if row.status != "planned":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 planned 状态的头程运单允许发运",
            details={"shipmentId": str(row.id), "status": row.status},
            status_code=409,
        )
    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
            status_code=409,
        )

    origin_wh = session.get(Warehouse, row.origin_warehouse_id)
    if origin_wh is None:
        raise not_found(message="发出仓不存在")

    lines = _load_shipment_lines(session, row.id)
    charges = _load_shipment_charges(session, row.id)
    before = _shipment_audit_snapshot(row, lines, charges)

    for line in lines:
        out_mv = post_stock_movement(
            session,
            warehouse_id=row.origin_warehouse_id,
            internal_sku=line.internal_sku,
            batch_id=line.batch_id,
            qty_delta=-line.qty,
            value_delta_minor=None,
            source_type="shipment_depart",
            source_id=row.id,
            posted_at=occurred_utc,
            currency="CNY",
            is_sellable=True,
        )
        move_amount = -to_amount_minor(out_mv.value_delta_minor)
        line.move_amount_minor = Decimal(move_amount).scaleb(-4)
        post_stock_movement(
            session,
            warehouse_id=TRANSIT_WAREHOUSE_ID,
            internal_sku=line.internal_sku,
            batch_id=line.batch_id,
            qty_delta=line.qty,
            value_delta_minor=move_amount,
            source_type="shipment_depart_in_transit",
            source_id=row.id,
            posted_at=occurred_utc,
            currency="CNY",
            is_sellable=True,
        )

    now = datetime.now(UTC)
    row.status = "in_transit"
    row.last_tracking_at = occurred_utc
    row.version += 1
    row.updated_at = now
    session.add(
        TrackingEvent(
            id=uuid4(),
            shipment_id=row.id,
            occurred_at=occurred_utc,
            status="departed",
            location=origin_wh.country,
            tags_json=[],
            provenance_json=_provenance(principal, "Shipment.depart"),
            version=1,
            created_at=now,
            updated_at=now,
        )
    )
    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="shipment.departed",
            entity_type="Shipment",
            entity_id=str(row.id),
            action_id="Shipment.depart",
            payload_json={
                "shipmentId": str(row.id),
                "originWarehouseId": str(row.origin_warehouse_id),
                "destinationWarehouseId": str(row.destination_warehouse_id),
                "occurredAt": occurred_utc.isoformat(),
                "version": row.version,
            },
            created_at=now,
        )
    )
    session.flush()

    after = _shipment_audit_snapshot(row, lines, charges)
    detail = shipment_detail_dict(row, lines, charges)
    return {**detail, **action_audit(before=before, after=after)}


def _execute_shipment_arrive(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    shipment_id: UUID,
    *,
    expected_version: int,
    occurred_utc: datetime,
) -> dict[str, Any]:
    w_scope = _shipment_scopes(principal, permission_service)
    row = _load_shipment(session, shipment_id, lock_row=True)
    _require_shipment_scope(
        w_scope, row.origin_warehouse_id, row.destination_warehouse_id, for_read=False
    )
    if row.status != "in_transit":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 in_transit 状态的头程运单允许到仓",
            details={"shipmentId": str(row.id), "status": row.status},
            status_code=409,
        )
    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
            status_code=409,
        )

    dest_wh = session.get(Warehouse, row.destination_warehouse_id)
    if dest_wh is None:
        raise not_found(message="目的仓不存在")

    lines = _load_shipment_lines(session, row.id)
    charges = _load_shipment_charges(session, row.id)
    before = _shipment_audit_snapshot(row, lines, charges)

    for line in lines:
        if line.move_amount_minor is None:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "运单行缺少发运在途金额, 无法到仓入库",
                details={"shipmentId": str(row.id), "lineNo": line.line_no},
                status_code=409,
            )
        move_amount = to_amount_minor(line.move_amount_minor)
        post_stock_movement(
            session,
            warehouse_id=TRANSIT_WAREHOUSE_ID,
            internal_sku=line.internal_sku,
            batch_id=line.batch_id,
            qty_delta=-line.qty,
            value_delta_minor=-move_amount,
            source_type="shipment_arrive_transit_out",
            source_id=row.id,
            posted_at=occurred_utc,
            currency="CNY",
            is_sellable=True,
        )
        post_stock_movement(
            session,
            warehouse_id=row.destination_warehouse_id,
            internal_sku=line.internal_sku,
            batch_id=line.batch_id,
            qty_delta=line.qty,
            value_delta_minor=move_amount,
            source_type="shipment_arrive",
            source_id=row.id,
            posted_at=occurred_utc,
            currency="CNY",
            is_sellable=True,
        )

    now = datetime.now(UTC)
    row.status = "arrived"
    row.last_tracking_at = occurred_utc
    row.version += 1
    row.updated_at = now
    session.add(
        TrackingEvent(
            id=uuid4(),
            shipment_id=row.id,
            occurred_at=occurred_utc,
            status="arrived",
            location=dest_wh.country,
            tags_json=[],
            provenance_json=_provenance(principal, "Shipment.arrive"),
            version=1,
            created_at=now,
            updated_at=now,
        )
    )
    event_payload = {
        "shipmentId": str(row.id),
        "originWarehouseId": str(row.origin_warehouse_id),
        "destinationWarehouseId": str(row.destination_warehouse_id),
        "occurredAt": occurred_utc.isoformat(),
        "version": row.version,
    }
    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="shipment.arrived",
            entity_type="Shipment",
            entity_id=str(row.id),
            action_id="Shipment.arrive",
            payload_json=event_payload,
            created_at=now,
        )
    )
    session.add(
        EntityEvent(
            id=uuid4(),
            event_type="logistics.shipment.arrived",
            entity_type="Shipment",
            entity_id=str(row.id),
            action_id="Shipment.arrive",
            payload_json=event_payload,
            created_at=now,
        )
    )
    session.flush()

    after = _shipment_audit_snapshot(row, lines, charges)
    detail = shipment_detail_dict(row, lines, charges)
    return {**detail, **action_audit(before=before, after=after)}


def _format_shipment_action_response(
    session: Session,
    shipment_id: UUID,
    fallback_version: int,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    if dispatched["applied"] is False:
        return {
            "id": str(shipment_id),
            "status": str(dispatched["status"]),
            "version": fallback_version,
            "approvalId": str(dispatched["approvalId"]),
            "jobId": None,
            "applied": False,
        }

    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "Shipment",
            EntityVersion.entity_id == str(shipment_id),
            EntityVersion.version == version_num,
        )
    )
    approval_id: Any = None
    if "approvalId" in dispatched:
        approval_id = dispatched["approvalId"]
    response: dict[str, Any] = {
        "id": str(shipment_id),
        "status": str(dispatched["status"]),
        "version": version_num,
        "approvalId": approval_id,
        "jobId": None,
        "applied": True,
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    return response


def record_shipment_charges(
    session: Session,
    principal: Principal,
    shipment_id_raw: str,
    payload: ShipmentChargesInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """录入头程费用 (high 风险, 审批通过后生效并按匹配运价卡生成 FreightCheck)."""
    permission_service.require(principal, "shipment:write")
    w_scope = _shipment_scopes(principal, permission_service)
    shipment_id = _parse_entity_uuid(shipment_id_raw, message="头程运单不存在")
    row = _load_shipment(session, shipment_id, lock_row=False)
    _require_shipment_scope(
        w_scope, row.origin_warehouse_id, row.destination_warehouse_id, for_read=False
    )

    converted_charges = _validate_and_convert_charges(payload.charges)
    payload_data = {
        "shipmentId": str(row.id),
        "expectedVersion": payload.expected_version,
        "charges": payload.model_dump(by_alias=True, mode="json", exclude_none=True)["charges"],
        "convertedCharges": converted_charges,
    }

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Shipment.charges",
        )
        if replay is not None:
            return _format_shipment_action_response(
                session, row.id, payload.expected_version, cast(dict[str, Any], replay)
            )

    if row.status == "closed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已关闭的头程运单不允许录入费用",
            details={"shipmentId": str(row.id), "status": row.status},
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
            status_code=409,
        )

    lines = _load_shipment_lines(session, row.id)
    charges = _load_shipment_charges(session, row.id)
    _ensure_baseline_entity_version(session, row, lines, charges)

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:write",
            risk_tier=RiskTier.HIGH,
            action="Shipment.charges",
            entity="Shipment",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_shipment_charges(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
                converted_charges=converted_charges,
            ),
        ),
    )
    return _format_shipment_action_response(session, row.id, row.version, dispatched)


def depart_shipment(
    session: Session,
    principal: Principal,
    shipment_id_raw: str,
    payload: ShipmentDepartInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """头程发运转在途 (high 风险, 审批通过后扣减发出仓并转入系统在途仓)."""
    permission_service.require(principal, "shipment:write")
    w_scope = _shipment_scopes(principal, permission_service)
    shipment_id = _parse_entity_uuid(shipment_id_raw, message="头程运单不存在")
    row = _load_shipment(session, shipment_id, lock_row=False)
    _require_shipment_scope(
        w_scope, row.origin_warehouse_id, row.destination_warehouse_id, for_read=False
    )

    occurred_utc = payload.occurred_at.astimezone(UTC)
    payload_data = {
        "shipmentId": str(row.id),
        "expectedVersion": payload.expected_version,
        "occurredAt": occurred_utc.isoformat(),
    }

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Shipment.depart",
        )
        if replay is not None:
            return _format_shipment_action_response(
                session, row.id, payload.expected_version, cast(dict[str, Any], replay)
            )

    if row.status != "planned":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 planned 状态的头程运单允许发运",
            details={"shipmentId": str(row.id), "status": row.status},
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
            status_code=409,
        )

    lines = _load_shipment_lines(session, row.id)
    charges = _load_shipment_charges(session, row.id)
    _ensure_baseline_entity_version(session, row, lines, charges)

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:write",
            risk_tier=RiskTier.HIGH,
            action="Shipment.depart",
            entity="Shipment",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_shipment_depart(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
                occurred_utc=occurred_utc,
            ),
        ),
    )
    return _format_shipment_action_response(session, row.id, row.version, dispatched)


def arrive_shipment(
    session: Session,
    principal: Principal,
    shipment_id_raw: str,
    payload: ShipmentArriveInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """头程到仓入库 (high 风险, 审批通过后等额从系统在途仓出库并入目的仓)."""
    permission_service.require(principal, "shipment:write")
    w_scope = _shipment_scopes(principal, permission_service)
    shipment_id = _parse_entity_uuid(shipment_id_raw, message="头程运单不存在")
    row = _load_shipment(session, shipment_id, lock_row=False)
    _require_shipment_scope(
        w_scope, row.origin_warehouse_id, row.destination_warehouse_id, for_read=False
    )

    occurred_utc = payload.occurred_at.astimezone(UTC)
    payload_data = {
        "shipmentId": str(row.id),
        "expectedVersion": payload.expected_version,
        "occurredAt": occurred_utc.isoformat(),
    }

    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Shipment.arrive",
        )
        if replay is not None:
            return _format_shipment_action_response(
                session, row.id, payload.expected_version, cast(dict[str, Any], replay)
            )

    if row.status != "in_transit":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 in_transit 状态的头程运单允许到仓",
            details={"shipmentId": str(row.id), "status": row.status},
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
            status_code=409,
        )

    lines = _load_shipment_lines(session, row.id)
    charges = _load_shipment_charges(session, row.id)
    _ensure_baseline_entity_version(session, row, lines, charges)

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:write",
            risk_tier=RiskTier.HIGH,
            action="Shipment.arrive",
            entity="Shipment",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_shipment_arrive(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
                occurred_utc=occurred_utc,
            ),
        ),
    )
    return _format_shipment_action_response(session, row.id, row.version, dispatched)


def shipment_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与校验的当前头程运单版本号读取。"""
    row = session.get(Shipment, UUID(entity_id))
    if row is None:
        raise not_found(message="头程运单不存在")
    return row.version


def apply_shipment_charges(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Shipment.charges。"""
    effect_payload = effect["payload"]
    return _execute_shipment_charges(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
        converted_charges=list(effect_payload["convertedCharges"]),
    )


def apply_shipment_depart(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Shipment.depart。"""
    effect_payload = effect["payload"]
    occurred_utc = _require_aware_utc(datetime.fromisoformat(str(effect_payload["occurredAt"])))
    return _execute_shipment_depart(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
        occurred_utc=occurred_utc,
    )


def apply_shipment_arrive(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Shipment.arrive。"""
    effect_payload = effect["payload"]
    occurred_utc = _require_aware_utc(datetime.fromisoformat(str(effect_payload["occurredAt"])))
    return _execute_shipment_arrive(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
        occurred_utc=occurred_utc,
    )


register_effect("Shipment.charges", apply_shipment_charges, shipment_version)
register_effect("Shipment.depart", apply_shipment_depart, shipment_version)
register_effect("Shipment.arrive", apply_shipment_arrive, shipment_version)

__all__ = [
    "SHIPMENT_CHARGE_TYPES",
    "SHIPMENT_STATUSES",
    "ShipmentArriveInput",
    "ShipmentChargeItemInput",
    "ShipmentChargesInput",
    "ShipmentCreateInput",
    "ShipmentDepartInput",
    "ShipmentLineInput",
    "ShipmentMoneyInput",
    "apply_shipment_arrive",
    "apply_shipment_charges",
    "apply_shipment_depart",
    "arrive_shipment",
    "create_shipment",
    "depart_shipment",
    "get_shipment",
    "list_shipments",
    "record_shipment_charges",
    "shipment_detail_dict",
    "shipment_version",
]
