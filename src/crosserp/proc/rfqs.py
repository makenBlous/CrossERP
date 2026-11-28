"""询价单 (RFQ)、供应商报价、定标与站内通知领域服务及请求模型。"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import String, exists, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import (
    Approval,
    EntityVersion,
    Notification,
    PurchaseOrder,
    PurchaseOrderLine,
    Rfq,
    RfqLine,
    RfqQuote,
    Sku,
    Supplier,
)
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.proc.orders import purchase_order_detail_dict

_PENDING_APPROVAL_STATES = ("pending", "awaiting_initiator")
_POSITIVE_DECIMAL_PATTERN = re.compile(r"^\d+(?:\.\d{1,8})?$")
_CALENDAR_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_RFQ_SORT_COLUMNS: dict[str, Any] = {
    "id": Rfq.id,
    "status": Rfq.status,
    "delivery": Rfq.delivery,
    "dueAt": Rfq.due_at,
    "version": Rfq.version,
    "createdAt": Rfq.created_at,
    "updatedAt": Rfq.updated_at,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _round_half_up_fraction(value: Fraction) -> int:
    """对任意 Fraction 执行纯整数四舍五入 (ROUND_HALF_UP)。"""
    sign = -1 if value < 0 else 1
    abs_val = abs(value)
    quotient, remainder = divmod(abs_val.numerator, abs_val.denominator)
    if remainder * 2 >= abs_val.denominator:
        quotient += 1
    return sign * quotient


class RfqLineInput(CamelModel):
    """新建询价单明细行请求模型 (对应 OpenAPI RfqCreateInput.lines[])."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    qty: StrictInt = Field(ge=1)

    @field_validator("internal_sku")
    @classmethod
    def validate_internal_sku(cls, value: str) -> str:
        return _strip_non_empty(value, "internalSku")


class RfqCreateInput(CamelModel):
    """新建询价单草稿请求模型 (对应 OpenAPI RfqCreateInput)."""

    supplier_ids: list[StrictStr] = Field(alias="supplierIds", min_length=1, max_length=20)
    lines: list[RfqLineInput] = Field(min_length=1)
    due_at: date = Field(alias="dueAt")

    @field_validator("supplier_ids")
    @classmethod
    def validate_supplier_ids(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            stripped = _strip_non_empty(item, "supplierIds")
            if len(stripped) > 64:
                raise ValueError("supplierIds 每项长度不能超过 64")
            cleaned.append(stripped)
        deduped = list(dict.fromkeys(cleaned))
        if not deduped or len(deduped) > 20:
            raise ValueError("supplierIds 去重后数量必须在 1..20 之间")
        return deduped

    @field_validator("lines")
    @classmethod
    def validate_unique_skus(cls, value: list[RfqLineInput]) -> list[RfqLineInput]:
        seen: set[str] = set()
        for line in value:
            if line.internal_sku in seen:
                raise ValueError("lines 中 internalSku 不得重复")
            seen.add(line.internal_sku)
        return value

    @field_validator("due_at", mode="before")
    @classmethod
    def validate_calendar_date(cls, value: Any) -> Any:
        if type(value) in {bool, int, float, datetime}:
            raise ValueError("dueAt 必须是有效的日历日")
        if type(value) is str and not _CALENDAR_DATE_PATTERN.fullmatch(value):
            raise ValueError("dueAt 必须是 YYYY-MM-DD 格式日历日")
        return value


class RfqQuoteLineInput(CamelModel):
    """供应商报价明细行请求模型 (对应 OpenAPI RfqQuoteInput.lines[])."""

    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=64)
    unit_price: StrictStr = Field(alias="unitPrice")
    currency: Literal["CNY", "USD", "EUR", "GBP", "JPY"]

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


class RfqQuoteInput(CamelModel):
    """录入供应商报价请求模型 (对应 OpenAPI RfqQuoteInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    supplier_id: StrictStr = Field(alias="supplierId", min_length=1, max_length=64)
    lines: list[RfqQuoteLineInput] = Field(min_length=1)

    @field_validator("supplier_id")
    @classmethod
    def validate_supplier_id(cls, value: str) -> str:
        return _strip_non_empty(value, "supplierId")

    @field_validator("lines")
    @classmethod
    def validate_quote_lines(cls, value: list[RfqQuoteLineInput]) -> list[RfqQuoteLineInput]:
        seen: set[str] = set()
        currencies: set[str] = set()
        for line in value:
            if line.internal_sku in seen:
                raise ValueError("报价行 internalSku 不得重复")
            seen.add(line.internal_sku)
            currencies.add(line.currency)
        if len(currencies) != 1:
            raise ValueError("同一次报价的所有行币种必须一致")
        return value


class RfqAwardInput(CamelModel):
    """定标并生成采购单草稿请求模型 (对应 OpenAPI RfqAwardInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    supplier_id: StrictStr = Field(alias="supplierId", min_length=1, max_length=64)

    @field_validator("supplier_id")
    @classmethod
    def validate_supplier_id(cls, value: str) -> str:
        return _strip_non_empty(value, "supplierId")


class RfqSendInput(CamelModel):
    """登记发送询价请求模型 (对应 OpenAPI RfqSendInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_proc_scopes(
    principal: Principal, permission_service: PermissionService, entity: str
) -> None:
    """触发店铺与仓库范围校验, 确保存在未实现维度时立即拒绝 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    permission_service.store_scope(principal, entity)
    permission_service.warehouse_scope(principal, entity)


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


def _parse_supplier_uuid_422(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "supplierId 格式无效",
            details={"field": "supplierId"},
            status_code=422,
        ) from exc


def load_rfq_lines(session: Session, rfq_id: UUID) -> list[RfqLine]:
    """按行号顺序读取询价单明细行."""
    return list(
        session.scalars(
            select(RfqLine)
            .where(RfqLine.rfq_id == rfq_id)
            .order_by(RfqLine.line_no.asc(), RfqLine.id.asc())
        )
    )


def has_pending_rfq_send_approval(session: Session, rfq_id: UUID) -> bool:
    """检查是否存在未决的 Rfq.send 高风险审批单."""
    pending_id = session.scalar(
        select(Approval.id).where(
            Approval.target_type == "Rfq",
            Approval.target_id == str(rfq_id),
            Approval.state.in_(_PENDING_APPROVAL_STATES),
        )
    )
    return pending_id is not None


def rfq_detail_dict(row: Rfq) -> dict[str, Any]:
    """序列化询价单详情 (严格匹配 OpenAPI RfqDetail)."""
    return {
        "id": str(row.id),
        "version": int(row.version),
        "status": row.status,
        "delivery": row.delivery,
        "dueAt": row.due_at.isoformat(),
        "supplierIds": [str(item) for item in row.supplier_ids_json],
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _ensure_baseline_entity_version(
    session: Session,
    *,
    entity_type: str,
    entity_id: UUID,
    version: int,
    changed_at: datetime,
    action_id: str,
    after_json: dict[str, Any],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == entity_type,
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type=entity_type,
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
                action_id=action_id,
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (Rfq.updated_at.desc(), Rfq.id.desc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _RFQ_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _RFQ_SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        Rfq.id.desc() if descending else Rfq.id.asc(),
    )


def list_rfqs(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询询价单列表."""
    permission_service.require(principal, "request_for_quotation:read")
    _check_proc_scopes(principal, permission_service, "Rfq")

    statement = select(Rfq)
    if q:
        needle = f"%{q.strip().casefold()}%"
        has_matching_line = exists().where(
            RfqLine.rfq_id == Rfq.id,
            func.lower(RfqLine.internal_sku).like(needle),
        )
        statement = statement.where(
            or_(
                func.lower(Rfq.status).like(needle),
                func.lower(Rfq.delivery).like(needle),
                func.lower(sa_cast(Rfq.__table__.c.id, String(36))).like(needle),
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
    return {
        "items": [rfq_detail_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_rfq(
    session: Session,
    principal: Principal,
    rfq_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单个询价单详情."""
    permission_service.require(principal, "request_for_quotation:read")
    _check_proc_scopes(principal, permission_service, "Rfq")

    rfq_id = _parse_uuid(rfq_id_raw, message="询价单不存在")
    row = session.get(Rfq, rfq_id)
    if row is None:
        raise not_found(message="询价单不存在")
    return rfq_detail_dict(row)


def create_rfq(
    session: Session,
    principal: Principal,
    payload: RfqCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建询价单草稿 (medium 风险, 24h 可撤销删除草稿)."""
    permission_service.require(principal, "request_for_quotation:create")
    _check_proc_scopes(principal, permission_service, "Rfq")

    supplier_uuids: list[UUID] = []
    for raw_sup_id in payload.supplier_ids:
        sup_uuid = _parse_uuid(raw_sup_id, message="供应商不存在")
        supplier_row = session.get(Supplier, sup_uuid)
        if supplier_row is None:
            raise not_found(message="供应商不存在")
        if supplier_row.status != "active":
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "仅已启用的供应商可加入询价单",
                details={"field": "supplierIds", "supplierId": raw_sup_id},
                status_code=422,
            )
        supplier_uuids.append(sup_uuid)

    for index, line in enumerate(payload.lines):
        sku_exists = session.scalar(
            select(Sku.id).where(Sku.internal_sku == line.internal_sku).limit(1)
        )
        if sku_exists is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "询价行内部 SKU 不存在",
                details={"field": "lines", "index": index, "internalSku": line.internal_sku},
                status_code=422,
            )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Rfq.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    rfq_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = Rfq(
            id=rfq_id,
            status="draft",
            delivery="not_applicable",
            due_at=payload.due_at,
            supplier_ids_json=[str(sid) for sid in supplier_uuids],
            awarded_supplier_id=None,
            awarded_po_id=None,
            provenance_json=_provenance(principal, "Rfq.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        for index, line in enumerate(payload.lines):
            session.add(
                RfqLine(
                    id=uuid4(),
                    rfq_id=rfq_id,
                    line_no=index + 1,
                    internal_sku=line.internal_sku,
                    qty=int(line.qty),
                )
            )
        session.flush()
        detail = rfq_detail_dict(row)
        return {
            **detail,
            **action_audit(before={}, after=detail),
            "undo": {
                "action": "Rfq.cancel_draft",
                "payload": {"permission": "request_for_quotation:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="request_for_quotation:create",
            risk_tier=RiskTier.MEDIUM,
            action="Rfq.create",
            entity="Rfq",
            entity_id=rfq_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _execute_rfq_send(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    rfq_id: UUID,
    *,
    expected_version: int,
) -> dict[str, Any]:
    permission_service.require(principal, "request_for_quotation:submit")
    _check_proc_scopes(principal, permission_service, "Rfq")

    stmt = select(Rfq).where(Rfq.id == rfq_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="询价单不存在")
    if row.version != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": row.version},
        )
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的询价单可登记发送",
            status_code=409,
        )

    recipient_user_id = principal.effective_user_id
    if recipient_user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

    before = rfq_detail_dict(row)
    now = datetime.now(UTC)
    row.status = "sent"
    row.delivery = "not_sent"
    row.version += 1
    row.updated_at = now
    session.add(
        Notification(
            id=uuid4(),
            recipient_user_id=recipient_user_id,
            kind="rfq_recorded",
            status="unread",
            ref_entity="Rfq",
            ref_id=str(row.id),
            payload_json={"reason": "EXTERNAL_CHANNEL_NOT_IN_P2"},
            read_at=None,
            created_at=now,
        )
    )
    session.flush()
    after = rfq_detail_dict(row)
    return {
        **after,
        "reason": "EXTERNAL_CHANNEL_NOT_IN_P2",
        **action_audit(before=before, after=after),
    }


def send_rfq(
    session: Session,
    principal: Principal,
    rfq_id_raw: str,
    payload: RfqSendInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """登记发送询价单 (high 风险: 审批通过后更新 sent/not_sent 并写站内通知)."""
    permission_service.require(principal, "request_for_quotation:submit")
    _check_proc_scopes(principal, permission_service, "Rfq")

    rfq_id = _parse_uuid(rfq_id_raw, message="询价单不存在")
    stmt = select(Rfq).where(Rfq.id == rfq_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="询价单不存在")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Rfq.send",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "draft" or has_pending_rfq_send_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前询价单状态不可发起发送",
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
        )
    _ensure_baseline_entity_version(
        session,
        entity_type="Rfq",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="Rfq.create",
        after_json=rfq_detail_dict(row),
    )

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="request_for_quotation:submit",
            risk_tier=RiskTier.HIGH,
            action="Rfq.send",
            entity="Rfq",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_rfq_send(
                session,
                principal,
                permission_service,
                row.id,
                expected_version=payload.expected_version,
            ),
        ),
    )


def record_rfq_quote(
    session: Session,
    principal: Principal,
    rfq_id_raw: str,
    payload: RfqQuoteInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """录入供应商报价 (medium 风险, 支持 24h 撤销还原)."""
    permission_service.require(principal, "request_for_quotation:write")
    _check_proc_scopes(principal, permission_service, "Rfq")

    rfq_id = _parse_uuid(rfq_id_raw, message="询价单不存在")
    stmt = select(Rfq).where(Rfq.id == rfq_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="询价单不存在")

    supplier_uuid = _parse_supplier_uuid_422(payload.supplier_id)
    allowed_suppliers = {str(item) for item in row.supplier_ids_json}
    if str(supplier_uuid) not in allowed_suppliers:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "该供应商不在当前询价单的询价名单内",
            details={"field": "supplierId"},
            status_code=422,
        )

    rfq_lines = load_rfq_lines(session, row.id)
    rfq_skus = {line.internal_sku for line in rfq_lines}
    for index, line in enumerate(payload.lines):
        if line.internal_sku not in rfq_skus:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "报价行内部 SKU 不属于当前询价单",
                details={"field": "lines", "index": index, "internalSku": line.internal_sku},
                status_code=422,
            )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Rfq.quotes",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status not in {"sent", "quoted"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已发出或已报价状态的询价单可录入报价",
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
        )
    _ensure_baseline_entity_version(
        session,
        entity_type="Rfq",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="Rfq.create",
        after_json=rfq_detail_dict(row),
    )

    quote_currency = payload.lines[0].currency
    quote_lines_payload = [
        {
            "internalSku": line.internal_sku,
            "unitPrice": line.unit_price,
            "currency": line.currency,
        }
        for line in payload.lines
    ]

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        existing_quote = session.scalar(
            select(RfqQuote).where(
                RfqQuote.rfq_id == row.id,
                RfqQuote.supplier_id == supplier_uuid,
            )
        )
        if existing_quote is None:
            quote_before: dict[str, Any] = {"exists": False}
            session.add(
                RfqQuote(
                    id=uuid4(),
                    rfq_id=row.id,
                    supplier_id=supplier_uuid,
                    currency=quote_currency,
                    lines_json=quote_lines_payload,
                    updated_at=now,
                )
            )
        else:
            quote_before = {
                "exists": True,
                "currency": existing_quote.currency,
                "lines": [dict(item) for item in existing_quote.lines_json],
                "updatedAt": existing_quote.updated_at.astimezone(UTC).isoformat(),
            }
            existing_quote.currency = quote_currency
            existing_quote.lines_json = quote_lines_payload
            flag_modified(existing_quote, "lines_json")
            existing_quote.updated_at = now

        before = {
            "status": row.status,
            "supplierId": str(supplier_uuid),
            "quote": quote_before,
        }
        row.status = "quoted"
        row.version += 1
        row.updated_at = now
        session.flush()
        detail = rfq_detail_dict(row)
        after = {
            **detail,
            "quote": {
                "supplierId": str(supplier_uuid),
                "currency": quote_currency,
                "lines": quote_lines_payload,
            },
        }
        return {
            **detail,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="request_for_quotation:write",
            risk_tier=RiskTier.MEDIUM,
            action="Rfq.quotes",
            entity="Rfq",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def award_rfq(
    session: Session,
    principal: Principal,
    rfq_id_raw: str,
    payload: RfqAwardInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """定标并生成采购单草稿 (medium 风险, 仅支持 CNY 报价, 24h 可撤销)."""
    permission_service.require(principal, "request_for_quotation:submit")
    _check_proc_scopes(principal, permission_service, "Rfq")

    rfq_id = _parse_uuid(rfq_id_raw, message="询价单不存在")
    stmt = select(Rfq).where(Rfq.id == rfq_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="询价单不存在")

    supplier_uuid = _parse_supplier_uuid_422(payload.supplier_id)
    allowed_suppliers = {str(item) for item in row.supplier_ids_json}
    if str(supplier_uuid) not in allowed_suppliers:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "定标供应商不在当前询价单名单内",
            details={"field": "supplierId"},
            status_code=422,
        )

    quote_row = session.scalar(
        select(RfqQuote).where(
            RfqQuote.rfq_id == row.id,
            RfqQuote.supplier_id == supplier_uuid,
        )
    )
    if quote_row is None:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "定标供应商尚未录入报价",
            details={"field": "supplierId"},
            status_code=422,
        )

    rfq_lines = load_rfq_lines(session, row.id)
    unit_price_by_sku = {
        str(item["internalSku"]): str(item["unitPrice"]) for item in quote_row.lines_json
    }
    missing_skus = [
        line.internal_sku for line in rfq_lines if line.internal_sku not in unit_price_by_sku
    ]
    if missing_skus:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "定标供应商报价未覆盖全部询价 SKU",
            details={"field": "supplierId", "missingSkus": missing_skus},
            status_code=422,
        )

    if quote_row.currency != "CNY":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "非 CNY 报价定标必须提供汇率",
            details={"rule": "FX_RATE_REQUIRED"},
            status_code=422,
        )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Rfq.award",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "quoted":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅已报价状态的询价单可执行定标",
            status_code=409,
        )
    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
        )
    _ensure_baseline_entity_version(
        session,
        entity_type="Rfq",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="Rfq.create",
        after_json=rfq_detail_dict(row),
    )

    po_id = uuid4()
    expected_at = datetime(
        row.due_at.year, row.due_at.month, row.due_at.day, 23, 59, 59, tzinfo=UTC
    )
    computed_po_lines: list[dict[str, Any]] = []
    for rfq_line in rfq_lines:
        unit_price = unit_price_by_sku[rfq_line.internal_sku]
        line_amount_minor = _round_half_up_fraction(rfq_line.qty * Fraction(unit_price) * 10000)
        computed_po_lines.append(
            {
                "line_no": int(rfq_line.line_no),
                "internal_sku": rfq_line.internal_sku,
                "qty": int(rfq_line.qty),
                "unit_price": unit_price,
                "expected_at": expected_at,
                "line_amount_minor": line_amount_minor,
            }
        )
    total_minor = sum(item["line_amount_minor"] for item in computed_po_lines)

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        po_row = PurchaseOrder(
            id=po_id,
            supplier_id=supplier_uuid,
            warehouse_id=None,
            currency="CNY",
            fx_rate=None,
            status="draft",
            total_amount=Decimal(total_minor).scaleb(-4),
            base_total_amount=Decimal(total_minor).scaleb(-4),
            origin="agent" if principal.is_agent else "human",
            from_plan_line_id=None,
            from_rfq_id=row.id,
            provenance_json=_provenance(principal, "Rfq.award"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(po_row)
        po_line_rows: list[PurchaseOrderLine] = []
        for item in computed_po_lines:
            amount_dec = Decimal(item["line_amount_minor"]).scaleb(-4)
            po_line = PurchaseOrderLine(
                id=uuid4(),
                po_id=po_id,
                line_no=item["line_no"],
                internal_sku=item["internal_sku"],
                qty=item["qty"],
                received_qty=0,
                returned_qty=0,
                unit_price=item["unit_price"],
                expected_at=item["expected_at"],
                line_amount=amount_dec,
                base_line_amount=amount_dec,
            )
            po_line_rows.append(po_line)
            session.add(po_line)
        session.flush()

        po_detail = purchase_order_detail_dict(po_row, po_line_rows, "draft")
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="PurchaseOrder",
                entity_id=str(po_id),
                version=1,
                changed_at=now,
                actor_type="agent" if principal.is_agent else "human",
                actor_id=principal.user_id,
                on_behalf_of=principal.on_behalf_of,
                delegation_id=principal.delegation_id,
                run_id=principal.run_id,
                is_subagent=principal.is_subagent,
                channel=principal.channel,
                action_id="PurchaseOrder.create",
                before_json=None,
                after_json=po_detail,
                diff_json=None,
                audit_log_id=None,
            )
        )

        before = {
            "status": row.status,
            "awardedSupplierId": None
            if row.awarded_supplier_id is None
            else str(row.awarded_supplier_id),
            "awardedPoId": None if row.awarded_po_id is None else str(row.awarded_po_id),
        }
        row.status = "awarded"
        row.awarded_supplier_id = supplier_uuid
        row.awarded_po_id = po_id
        row.version += 1
        row.updated_at = now
        session.flush()

        detail = rfq_detail_dict(row)
        after = {
            **detail,
            "awardedSupplierId": str(supplier_uuid),
            "awardedPoId": str(po_id),
        }
        return {
            **detail,
            "awardedSupplierId": str(supplier_uuid),
            "awardedPoId": str(po_id),
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="request_for_quotation:submit",
            risk_tier=RiskTier.MEDIUM,
            action="Rfq.award",
            entity="Rfq",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def rfq_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定与执行时的询价单版本号读取."""
    row = session.get(Rfq, UUID(entity_id))
    if row is None:
        raise not_found(message="询价单不存在")
    return int(row.version)


def apply_rfq_send(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Rfq.send."""
    return _execute_rfq_send(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        expected_version=int(effect["boundVersion"]),
    )


register_effect("Rfq.send", apply_rfq_send, rfq_version)

__all__ = [
    "RfqAwardInput",
    "RfqCreateInput",
    "RfqLineInput",
    "RfqQuoteInput",
    "RfqQuoteLineInput",
    "RfqSendInput",
    "apply_rfq_send",
    "award_rfq",
    "create_rfq",
    "get_rfq",
    "has_pending_rfq_send_approval",
    "list_rfqs",
    "load_rfq_lines",
    "record_rfq_quote",
    "rfq_detail_dict",
    "rfq_version",
    "send_rfq",
]
