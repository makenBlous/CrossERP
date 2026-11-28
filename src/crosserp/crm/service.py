"""P5-02a CRM 客户、线索、商机、联系人、跟进与售后工单核心服务."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator, model_validator
from sqlalchemy import false, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.agent.guard import get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, Money
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import lock_for_update
from crosserp.db.schema import (
    AppUser,
    CrmActivity,
    CrmContact,
    CrmCustomer,
    CrmCustomerReview,
    CrmLead,
    CrmOpportunity,
    CrmTicket,
    EntityEvent,
    EntityVersion,
    IamFieldPolicy,
    SalesOrder,
    SalesOrderLine,
    Sku,
    Store,
)
from crosserp.iam.scope import AllStores, StoreScope, apply_store_scope, store_contains
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_MINOR_DIVISOR = Decimal(10000)
_UNIT_PRICE_QUANTUM = Decimal("0.0001")

_LEAD_EDITABLE_STAGES = frozenset({"new", "qualified", "lost"})
_LEAD_CONVERTIBLE_STAGES = frozenset({"new", "qualified"})
_TICKET_STATUSES = frozenset({"open", "in_progress", "resolved", "closed"})
_OPEN_TICKET_STATUSES = frozenset({"open", "in_progress"})

_CUSTOMER_SORT_COLUMNS: dict[str, Any] = {
    "id": CrmCustomer.id,
    "name": CrmCustomer.name,
    "kind": CrmCustomer.kind,
    "country": CrmCustomer.country,
    "currency": CrmCustomer.currency,
    "status": CrmCustomer.status,
    "version": CrmCustomer.version,
    "createdAt": CrmCustomer.created_at,
    "updatedAt": CrmCustomer.updated_at,
}

_LEAD_SORT_COLUMNS: dict[str, Any] = {
    "id": CrmLead.id,
    "name": CrmLead.name,
    "company": CrmLead.company,
    "source": CrmLead.source,
    "stage": CrmLead.stage,
    "version": CrmLead.version,
    "createdAt": CrmLead.created_at,
    "updatedAt": CrmLead.updated_at,
}

_OPP_SORT_COLUMNS: dict[str, Any] = {
    "id": CrmOpportunity.id,
    "name": CrmOpportunity.name,
    "stage": CrmOpportunity.stage,
    "expectedAmount": CrmOpportunity.expected_amount,
    "currency": CrmOpportunity.currency,
    "version": CrmOpportunity.version,
    "createdAt": CrmOpportunity.created_at,
    "updatedAt": CrmOpportunity.updated_at,
}

_CONTACT_SORT_COLUMNS: dict[str, Any] = {
    "id": CrmContact.id,
    "name": CrmContact.name,
    "title": CrmContact.title,
    "isPrimary": CrmContact.is_primary,
    "version": CrmContact.version,
    "createdAt": CrmContact.created_at,
    "updatedAt": CrmContact.updated_at,
}

_ACTIVITY_SORT_COLUMNS: dict[str, Any] = {
    "id": CrmActivity.id,
    "scheduledAt": CrmActivity.scheduled_at,
    "kind": CrmActivity.kind,
    "status": CrmActivity.status,
    "subject": CrmActivity.subject,
    "createdAt": CrmActivity.created_at,
    "updatedAt": CrmActivity.updated_at,
}

_TICKET_SORT_COLUMNS: dict[str, Any] = {
    "id": CrmTicket.id,
    "subject": CrmTicket.subject,
    "category": CrmTicket.category,
    "priority": CrmTicket.priority,
    "status": CrmTicket.status,
    "version": CrmTicket.version,
    "createdAt": CrmTicket.created_at,
    "updatedAt": CrmTicket.updated_at,
}

_REVIEW_SORT_COLUMNS: dict[str, Any] = {
    "id": CrmCustomerReview.id,
    "reviewedAt": CrmCustomerReview.reviewed_at,
    "rating": CrmCustomerReview.rating,
    "source": CrmCustomerReview.source,
    "status": CrmCustomerReview.status,
    "createdAt": CrmCustomerReview.created_at,
    "updatedAt": CrmCustomerReview.updated_at,
}


def _strip_required(value: str, message: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(message)
    return cleaned


def _strip_optional(value: str | None, message: str) -> str | None:
    if value is not None:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(message)
        return cleaned
    return None


def _normalize_currency(value: str) -> str:
    cleaned = value.strip().upper()
    if len(cleaned) != 3 or not cleaned.isalpha():
        raise ValueError("币种必须是 3 位大写字母代码")
    return cleaned


class CustomerCreateBody(CamelModel):
    """新建 CRM 客户请求体."""

    name: StrictStr = Field(min_length=1, max_length=128)
    kind: StrictStr = Field(default="enterprise", min_length=1, max_length=32)
    country: StrictStr = Field(default="US", min_length=1, max_length=32)
    currency: StrictStr = Field(default="USD", min_length=3, max_length=3)
    owner_user_id: UUID | None = Field(default=None, alias="ownerUserId")
    website: StrictStr = Field(default="", max_length=255)
    email: StrictStr = Field(default="", max_length=255)
    phone: StrictStr = Field(default="", max_length=64)
    note: StrictStr = Field(default="", max_length=512)
    tags: list[StrictStr] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _strip_required(value, "客户名称不能为空")

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        return _normalize_currency(value)


class CustomerDeactivateBody(CamelModel):
    """停用客户请求体."""

    reason: StrictStr | None = Field(default=None, max_length=255)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class LeadCreateBody(CamelModel):
    """新建 CRM 线索请求体."""

    name: StrictStr = Field(min_length=1, max_length=128)
    company: StrictStr = Field(default="", max_length=128)
    email: StrictStr = Field(default="", max_length=255)
    phone: StrictStr = Field(default="", max_length=64)
    source: StrictStr = Field(default="website", min_length=1, max_length=64)
    owner_user_id: UUID | None = Field(default=None, alias="ownerUserId")

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _strip_required(value, "线索名称不能为空")

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        return _strip_required(value, "线索来源不能为空")


class LeadStageBody(CamelModel):
    """线索阶段变更请求体."""

    stage: Literal["new", "qualified", "lost"]
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class LeadConvertBody(CamelModel):
    """线索转化客户与商机请求体."""

    customer_id: UUID | None = Field(default=None, alias="customerId")
    customer_name: StrictStr | None = Field(
        default=None, alias="customerName", min_length=1, max_length=128
    )
    contact_id: UUID | None = Field(default=None, alias="contactId")
    opportunity_name: StrictStr | None = Field(
        default=None, alias="opportunityName", min_length=1, max_length=128
    )
    store_id: UUID | None = Field(default=None, alias="storeId")
    expected_amount: Money | None = Field(default=None, alias="expectedAmount")
    expected_amount_minor: StrictInt | None = Field(default=None, alias="expectedAmountMinor", ge=0)
    currency: StrictStr | None = Field(default=None, min_length=3, max_length=3)
    internal_sku: StrictStr | None = Field(default=None, alias="internalSku", max_length=64)
    qty: StrictInt = Field(default=1, ge=1)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("customer_name")
    @classmethod
    def _validate_customer_name(cls, value: str | None) -> str | None:
        return _strip_optional(value, "客户名称不能为空")

    @field_validator("opportunity_name")
    @classmethod
    def _validate_opp_name(cls, value: str | None) -> str | None:
        return _strip_optional(value, "商机名称不能为空")

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str | None) -> str | None:
        if value is not None:
            return _normalize_currency(value)
        return None


class OpportunityWinBody(CamelModel):
    """商机赢单并生成销售订单草稿请求体."""

    store_id: UUID | None = Field(default=None, alias="storeId")
    internal_sku: StrictStr | None = Field(default=None, alias="internalSku", max_length=64)
    qty: StrictInt | None = Field(default=None, ge=1)
    amount: Money | None = Field(default=None)
    warehouse_id: UUID | None = Field(default=None, alias="warehouseId")
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("internal_sku")
    @classmethod
    def _validate_sku(cls, value: str | None) -> str | None:
        return _strip_optional(value, "SKU 不能为空")


class OpportunityLoseBody(CamelModel):
    """商机输单请求体."""

    loss_reason: StrictStr | None = Field(default=None, alias="lossReason", max_length=512)
    lose_reason: StrictStr | None = Field(default=None, alias="loseReason", max_length=512)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @model_validator(mode="after")
    def _require_reason(self) -> OpportunityLoseBody:
        resolved = self.loss_reason if self.loss_reason is not None else self.lose_reason
        if resolved is None or not resolved.strip():
            raise ValueError("输单原因 lossReason 不能为空")
        return self

    def resolved_reason(self) -> str:
        raw = self.loss_reason if self.loss_reason is not None else self.lose_reason
        assert raw is not None
        return raw.strip()


class ActivityCreateBody(CamelModel):
    """新建跟进记录请求体."""

    customer_id: UUID | None = Field(default=None, alias="customerId")
    lead_id: UUID | None = Field(default=None, alias="leadId")
    opportunity_id: UUID | None = Field(default=None, alias="opportunityId")
    kind: StrictStr = Field(default="call", min_length=1, max_length=32)
    subject: StrictStr = Field(min_length=1, max_length=255)
    scheduled_at: datetime | None = Field(default=None, alias="scheduledAt")
    owner_user_id: UUID | None = Field(default=None, alias="ownerUserId")
    status: Literal["planned", "completed", "cancelled"] = Field(default="planned")
    note: StrictStr = Field(default="", max_length=512)

    @field_validator("subject")
    @classmethod
    def _validate_subject(cls, value: str) -> str:
        return _strip_required(value, "跟进主题不能为空")

    @field_validator("kind")
    @classmethod
    def _validate_kind(cls, value: str) -> str:
        return _strip_required(value, "跟进类型不能为空")


class TicketCreateBody(CamelModel):
    """新建售后工单请求体."""

    customer_id: UUID | None = Field(default=None, alias="customerId")
    sales_order_id: UUID | None = Field(default=None, alias="salesOrderId")
    order_no: StrictStr | None = Field(default=None, alias="orderNo", max_length=128)
    subject: StrictStr = Field(min_length=1, max_length=255)
    category: StrictStr = Field(default="after_sales", min_length=1, max_length=64)
    priority: Literal["low", "medium", "high", "urgent"] = Field(default="medium")
    assignee_user_id: UUID | None = Field(default=None, alias="assigneeUserId")

    @field_validator("subject")
    @classmethod
    def _validate_subject(cls, value: str) -> str:
        return _strip_required(value, "工单标题不能为空")

    @field_validator("category")
    @classmethod
    def _validate_category(cls, value: str) -> str:
        return _strip_required(value, "工单分类不能为空")


class TicketStatusBody(CamelModel):
    """更新工单状态/分类/优先级请求体."""

    status: Literal["open", "in_progress", "resolved", "closed"] | None = Field(default=None)
    category: StrictStr | None = Field(default=None, min_length=1, max_length=64)
    priority: Literal["low", "medium", "high", "urgent"] | None = Field(default=None)
    assignee_user_id: UUID | None = Field(default=None, alias="assigneeUserId")
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("category")
    @classmethod
    def _validate_category(cls, value: str | None) -> str | None:
        return _strip_optional(value, "工单分类不能为空")

    @model_validator(mode="after")
    def _require_any_change(self) -> TicketStatusBody:
        fields = self.model_fields_set - {"expected_version"}
        if not fields:
            raise ValueError("至少需要提供一个更新字段")
        return self


class TicketReplyBody(CamelModel):
    """工单对外回复请求体(L2 高风险, 经审批后生效)."""

    content: StrictStr | None = Field(default=None, max_length=4000)
    body: StrictStr | None = Field(default=None, max_length=4000)
    message: StrictStr | None = Field(default=None, max_length=4000)
    channel: StrictStr = Field(default="platform_message", min_length=1, max_length=32)
    next_status: Literal["open", "in_progress", "resolved", "closed"] | None = Field(
        default=None, alias="nextStatus"
    )
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @model_validator(mode="after")
    def _require_content(self) -> TicketReplyBody:
        text = self.resolved_content()
        if not text:
            raise ValueError("回复内容不能为空")
        return self

    def resolved_content(self) -> str:
        for candidate in (self.content, self.body, self.message):
            if candidate is not None and candidate.strip():
                return candidate.strip()
        return ""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime) -> str:
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return aware.isoformat()


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse_uuid(raw_id: str, message: str) -> UUID:
    try:
        return UUID(str(raw_id).strip())
    except ValueError as exc:
        raise not_found(message=message) from exc


def _parse_filter_uuid(raw_id: str, message: str) -> UUID:
    try:
        return UUID(str(raw_id).strip())
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, message, status_code=422) from exc


def _build_dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _require_actor_uid(principal: Principal) -> UUID:
    uid = principal.effective_user_id
    if uid is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    return uid


def _provenance(
    principal: Principal,
    action: str,
    *,
    extra: dict[str, Any] | None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "actionId": action,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }
    if extra is not None:
        for key, value in extra.items():
            data[key] = value
    return data


def _current_entity_version(session: Session, entity: str, entity_id: UUID) -> int:
    value = session.scalar(
        select(func.max(EntityVersion.version)).where(
            EntityVersion.entity_type == entity,
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if value is None:
        return 0
    return int(value)


def _check_optimistic_lock(
    session: Session,
    *,
    entity: str,
    entity_id: UUID,
    row_version: int,
    expected_version: int | None,
) -> int | None:
    """校验乐观锁并返回传给 ActionDispatcher 的版本号 (未同步基线时放行内部比对)."""
    if expected_version is not None and expected_version != int(row_version):
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(row_version)},
        )
    ev = _current_entity_version(session, entity, entity_id)
    if ev == 0 or ev != int(row_version):
        return None
    return expected_version


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    default_order: list[Any],
) -> list[Any]:
    if sort is None or sort.strip() == "":
        return default_order
    clauses: list[Any] = []
    for raw_part in sort.split(","):
        part = raw_part.strip()
        if not part:
            continue
        desc = part.startswith("-")
        field = part[1:] if desc else part
        if field not in columns:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                f"不支持的排序字段: {field}",
                status_code=422,
            )
        col = columns[field]
        clauses.append(col.desc() if desc else col.asc())
    return clauses if clauses else default_order


def _validate_active_user(session: Session, user_id: UUID, *, label: str) -> None:
    user = session.get(AppUser, user_id)
    if user is None or not user.is_active:
        raise not_found(message=f"{label}不存在或已停用")


def _contact_field_permissions(session: Session) -> dict[str, str]:
    """解析联系人敏感字段权限映射, 优先采用数据库 IamFieldPolicy 配置."""
    perms: dict[str, str] = {
        "phone": "buyer.contact:read",
        "email": "buyer.contact:read",
    }
    for policy in session.scalars(
        select(IamFieldPolicy).where(IamFieldPolicy.field_key.in_(("phone", "email")))
    ):
        perms[policy.field_key] = policy.permission
    return perms


def _customer_dict(row: CrmCustomer) -> dict[str, Any]:
    tags = list(row.tags_json) if type(row.tags_json) is list else []
    return {
        "id": str(row.id),
        "name": row.name,
        "kind": row.kind,
        "country": row.country,
        "currency": row.currency,
        "ownerUserId": None if row.owner_user_id is None else str(row.owner_user_id),
        "website": row.website,
        "email": row.email,
        "phone": row.phone,
        "note": row.note,
        "tags": tags,
        "status": row.status,
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _contact_dict(
    row: CrmContact,
    *,
    account_name: str | None,
    principal: Principal,
    permission_service: PermissionService,
    field_perms: dict[str, str],
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": str(row.id),
        "customerId": str(row.customer_id),
        "accountId": str(row.customer_id),
        "accountName": account_name if account_name is not None else str(row.customer_id),
        "name": row.name,
        "title": row.title,
        "phone": row.phone,
        "email": row.email,
        "isPrimary": bool(row.is_primary),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }
    return permission_service.serialize(principal, record, field_perms)


def _lead_dict(row: CrmLead) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "company": row.company,
        "email": row.email,
        "phone": row.phone,
        "source": row.source,
        "ownerUserId": None if row.owner_user_id is None else str(row.owner_user_id),
        "stage": row.stage,
        "customerId": None if row.customer_id is None else str(row.customer_id),
        "contactId": None if row.contact_id is None else str(row.contact_id),
        "opportunityId": None if row.opportunity_id is None else str(row.opportunity_id),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _opportunity_dict(
    row: CrmOpportunity,
    *,
    account_name: str | None,
    related_orders: Sequence[SalesOrder] | None,
) -> dict[str, Any]:
    amount_minor = to_amount_minor(row.expected_amount)
    data: dict[str, Any] = {
        "id": str(row.id),
        "customerId": str(row.customer_id),
        "accountId": str(row.customer_id),
        "accountName": account_name if account_name is not None else str(row.customer_id),
        "leadId": None if row.lead_id is None else str(row.lead_id),
        "storeId": None if row.store_id is None else str(row.store_id),
        "name": row.name,
        "expectedAmount": {"amountMinor": amount_minor, "currency": row.currency},
        "amount": {"amountMinor": amount_minor, "currency": row.currency},
        "currency": row.currency,
        "internalSku": row.internal_sku,
        "qty": int(row.qty),
        "stage": row.stage,
        "lossReason": row.lose_reason,
        "loseReason": row.lose_reason,
        "salesOrderId": None if row.sales_order_id is None else str(row.sales_order_id),
        "ownerUserId": None if row.owner_user_id is None else str(row.owner_user_id),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }
    if related_orders is not None:
        data["relatedOrders"] = [
            {"id": str(o.id), "orderNo": o.order_no, "status": o.status} for o in related_orders
        ]
    return data


def _activity_dict(row: CrmActivity) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "customerId": None if row.customer_id is None else str(row.customer_id),
        "leadId": None if row.lead_id is None else str(row.lead_id),
        "opportunityId": None if row.opportunity_id is None else str(row.opportunity_id),
        "kind": row.kind,
        "subject": row.subject,
        "scheduledAt": _iso_utc(row.scheduled_at),
        "ownerUserId": None if row.owner_user_id is None else str(row.owner_user_id),
        "status": row.status,
        "note": row.note,
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _ticket_dict(
    row: CrmTicket,
    *,
    account_name: str | None,
    order_no: str | None,
) -> dict[str, Any]:
    replies = list(row.replies_json) if type(row.replies_json) is list else []
    return {
        "id": str(row.id),
        "customerId": None if row.customer_id is None else str(row.customer_id),
        "accountId": None if row.customer_id is None else str(row.customer_id),
        "accountName": account_name,
        "salesOrderId": None if row.sales_order_id is None else str(row.sales_order_id),
        "orderId": None if row.sales_order_id is None else str(row.sales_order_id),
        "orderNo": order_no,
        "subject": row.subject,
        "category": row.category,
        "priority": row.priority,
        "status": row.status,
        "replies": replies,
        "messages": replies,
        "assigneeUserId": None if row.assignee_user_id is None else str(row.assignee_user_id),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _review_dict(row: CrmCustomerReview) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "storeId": None if row.store_id is None else str(row.store_id),
        "listingId": None if row.listing_id is None else str(row.listing_id),
        "internalSku": row.internal_sku,
        "source": row.source,
        "author": row.author,
        "rating": int(row.rating),
        "title": row.title,
        "content": row.content,
        "status": row.status,
        "reviewedAt": _iso_utc(row.reviewed_at),
        "version": int(row.version),
        "createdAt": _iso_utc(row.created_at),
        "updatedAt": _iso_utc(row.updated_at),
    }


def _apply_nullable_store_scope(statement: Any, column: Any, scope: StoreScope) -> Any:
    """对允许为空的店铺列应用数据范围: AllStores 放行, 空集拒绝, 非空集合允许未绑定或命中范围."""
    if isinstance(scope, AllStores):
        return statement
    if not scope:
        return statement.where(false())
    return statement.where(or_(column.is_(None), column.in_(scope)))


def _require_store_allowed(
    permission_service: PermissionService,
    principal: Principal,
    entity: str,
    store_id: UUID,
) -> StoreScope:
    scope = permission_service.store_scope(principal, entity)
    if not store_contains(scope, store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    return scope


def _require_ticket_order_scope(
    session: Session,
    permission_service: PermissionService,
    principal: Principal,
    sales_order_id: UUID | None,
) -> None:
    if sales_order_id is not None:
        order = session.get(SalesOrder, sales_order_id)
        if order is not None:
            _require_store_allowed(permission_service, principal, "SalesOrder", order.store_id)


def _paginate(
    session: Session,
    statement: Any,
    ordering: list[Any],
    *,
    page: int,
    page_size: int,
) -> tuple[list[Any], int]:
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return rows, total


def _dedup_tags(raw_tags: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in raw_tags:
        cleaned = raw.strip()
        if not cleaned:
            raise APIError(ErrorCode.VALIDATION_ERROR, "标签不能为空白字符串", status_code=422)
        if cleaned not in seen:
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


def _customer_names_map(session: Session, customer_ids: Sequence[UUID]) -> dict[UUID, str]:
    if not customer_ids:
        return {}
    rows = session.execute(
        select(CrmCustomer.id, CrmCustomer.name).where(CrmCustomer.id.in_(customer_ids))
    )
    return {cid: cname for cid, cname in rows}


def _order_nos_map(session: Session, order_ids: Sequence[UUID]) -> dict[UUID, str]:
    if not order_ids:
        return {}
    rows = session.execute(
        select(SalesOrder.id, SalesOrder.order_no).where(SalesOrder.id.in_(order_ids))
    )
    return {oid: ono for oid, ono in rows}


# ---------------------------------------------------------------------------
# 1. CRM 看板
# ---------------------------------------------------------------------------


def get_crm_dashboard(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    store_id: str | None,
) -> dict[str, Any]:
    """CRM 只读看板汇总(商机与评价按店铺范围前置过滤)."""
    permission_service.require(principal, "customer:read")
    opp_scope = permission_service.store_scope(principal, "Opportunity")
    review_scope = permission_service.store_scope(principal, "CustomerReview")

    filter_store_uuid: UUID | None
    if store_id is not None and store_id.strip() != "":
        filter_store_uuid = _parse_filter_uuid(store_id, "storeId 格式无效")
        if not store_contains(opp_scope, filter_store_uuid):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    else:
        filter_store_uuid = None

    total_accounts_raw = session.scalar(select(func.count()).select_from(CrmCustomer))
    active_accounts_raw = session.scalar(
        select(func.count()).select_from(CrmCustomer).where(CrmCustomer.status == "active")
    )
    total_leads_raw = session.scalar(select(func.count()).select_from(CrmLead))
    open_leads_raw = session.scalar(
        select(func.count()).select_from(CrmLead).where(CrmLead.stage.in_(("new", "qualified")))
    )
    ticket_stmt = select(CrmTicket).where(CrmTicket.status.in_(tuple(_OPEN_TICKET_STATUSES)))
    sales_scope = permission_service.store_scope(principal, "SalesOrder")
    if not isinstance(sales_scope, AllStores):
        if not sales_scope:
            ticket_stmt = ticket_stmt.where(CrmTicket.sales_order_id.is_(None))
        else:
            ticket_stmt = ticket_stmt.outerjoin(
                SalesOrder, CrmTicket.sales_order_id == SalesOrder.id
            ).where(or_(CrmTicket.sales_order_id.is_(None), SalesOrder.store_id.in_(sales_scope)))
    open_tickets_raw = session.scalar(select(func.count()).select_from(ticket_stmt.subquery()))

    opp_stmt = _apply_nullable_store_scope(
        select(CrmOpportunity), CrmOpportunity.store_id, opp_scope
    )
    if filter_store_uuid is not None:
        opp_stmt = opp_stmt.where(CrmOpportunity.store_id == filter_store_uuid)
    if q is not None and q.strip() != "":
        opp_stmt = opp_stmt.where(CrmOpportunity.name.ilike(f"%{q.strip()}%"))

    opps = list(session.scalars(opp_stmt))
    total_opps = len(opps)
    open_opps = [row for row in opps if row.stage == "open"]
    won_opps = [row for row in opps if row.stage == "won"]

    pipeline_by_currency: dict[str, Decimal] = {}
    total_pipeline_decimal = Decimal("0")
    for row in open_opps:
        cur = row.currency.upper()
        prev = pipeline_by_currency[cur] if cur in pipeline_by_currency else Decimal("0")
        pipeline_by_currency[cur] = prev + row.expected_amount
        total_pipeline_decimal += row.expected_amount

    review_stmt = apply_store_scope(
        select(CrmCustomerReview), CrmCustomerReview.store_id, review_scope
    )
    if filter_store_uuid is not None:
        review_stmt = review_stmt.where(CrmCustomerReview.store_id == filter_store_uuid)
    reviews_count_raw = session.scalar(select(func.count()).select_from(review_stmt.subquery()))

    stage_counts: dict[str, int] = {"open": 0, "won": 0, "lost": 0}
    stage_totals: dict[str, Decimal] = {
        "open": Decimal("0"),
        "won": Decimal("0"),
        "lost": Decimal("0"),
    }
    for row in opps:
        if row.stage in stage_counts:
            stage_counts[row.stage] += 1
            stage_totals[row.stage] += row.expected_amount

    summary_items = [
        {
            "stage": stage_name,
            "count": stage_counts[stage_name],
            "amountMinor": to_amount_minor(stage_totals[stage_name]),
        }
        for stage_name in ("open", "won", "lost")
    ]
    if sort == "-count":
        summary_items.sort(key=lambda item: cast(int, item["count"]), reverse=True)
    elif sort == "count":
        summary_items.sort(key=lambda item: cast(int, item["count"]))

    paged_items = summary_items[(page - 1) * page_size : page * page_size]
    return {
        "accounts": 0 if total_accounts_raw is None else int(total_accounts_raw),
        "activeAccounts": 0 if active_accounts_raw is None else int(active_accounts_raw),
        "leads": 0 if total_leads_raw is None else int(total_leads_raw),
        "openLeads": 0 if open_leads_raw is None else int(open_leads_raw),
        "opportunities": total_opps,
        "openOpportunities": len(open_opps),
        "wonOpportunities": len(won_opps),
        "openTickets": 0 if open_tickets_raw is None else int(open_tickets_raw),
        "reviews": 0 if reviews_count_raw is None else int(reviews_count_raw),
        "pipeline": to_amount_minor(total_pipeline_decimal),
        "pipelineMinor": to_amount_minor(total_pipeline_decimal),
        "pipelineByCurrency": [
            {"currency": cur, "amountMinor": to_amount_minor(amt)}
            for cur, amt in sorted(pipeline_by_currency.items())
        ],
        "items": paged_items,
        "page": page,
        "pageSize": page_size,
        "total": len(summary_items),
    }


# ---------------------------------------------------------------------------
# 2. 客户主档案 (Accounts / Customer)
# ---------------------------------------------------------------------------


def list_customers(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    status: str | None,
) -> dict[str, Any]:
    """分页查询 CRM 客户列表."""
    permission_service.require(principal, "customer:read")
    statement = select(CrmCustomer)
    if status is not None and status.strip() != "":
        statement = statement.where(CrmCustomer.status == status.strip())
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            or_(
                CrmCustomer.name.ilike(pattern),
                CrmCustomer.kind.ilike(pattern),
                CrmCustomer.country.ilike(pattern),
                CrmCustomer.email.ilike(pattern),
                CrmCustomer.status.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _CUSTOMER_SORT_COLUMNS,
        [CrmCustomer.created_at.desc(), CrmCustomer.id.asc()],
    )
    rows, total = _paginate(session, statement, ordering, page=page, page_size=page_size)
    items = [permission_service.serialize(principal, _customer_dict(row), {}) for row in rows]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def create_customer(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: CustomerCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建 CRM 客户(中风险, 支持 24h Customer.cancel_draft 撤销)."""
    permission_service.require(principal, "customer:create")
    actor_uid = _require_actor_uid(principal)
    if body.owner_user_id is not None:
        _validate_active_user(session, body.owner_user_id, label="负责人")
    tags = _dedup_tags(body.tags)

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Customer.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    cust_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        row = CrmCustomer(
            id=cust_id,
            name=body.name,
            kind=body.kind.strip(),
            country=body.country.strip(),
            currency=body.currency,
            owner_user_id=body.owner_user_id,
            website=body.website.strip(),
            email=body.email.strip(),
            phone=body.phone.strip(),
            note=body.note.strip(),
            tags_json=tags,
            status="active",
            version=1,
            created_by=actor_uid,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "Customer.create", extra=None),
        )
        session.add(row)
        session.flush()
        after = permission_service.serialize(principal, _customer_dict(row), {})
        return {
            **after,
            "applied": True,
            **action_audit(before={"exists": False, "id": str(cust_id)}, after=after),
            "undo": {
                "action": "Customer.cancel_draft",
                "payload": {"permission": "customer:create"},
            },
        }

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="customer:create",
            risk_tier=RiskTier.MEDIUM,
            action="Customer.create",
            entity="Customer",
            entity_id=cust_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_customer(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    customer_id_raw: str,
) -> dict[str, Any]:
    """查询单个 CRM 客户详情."""
    permission_service.require(principal, "customer:read")
    cust_id = _parse_uuid(customer_id_raw, message="客户不存在")
    row = session.get(CrmCustomer, cust_id)
    if row is None:
        raise not_found(message="客户不存在")
    return permission_service.serialize(principal, _customer_dict(row), {})


def deactivate_customer(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    customer_id_raw: str,
    body: CustomerDeactivateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """停用客户不删除(中风险, 支持 24h Customer.revert_deactivate 撤销)."""
    permission_service.require(principal, "customer:write")
    _require_actor_uid(principal)
    cust_id = _parse_uuid(customer_id_raw, message="客户不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Customer.deactivate",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    row = session.scalar(
        lock_for_update(session, select(CrmCustomer).where(CrmCustomer.id == cust_id))
    )
    if row is None:
        raise not_found(message="客户不存在")
    if row.status == "inactive":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "客户已处于停用状态", status_code=409)

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Customer",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    def business_action() -> dict[str, Any]:
        prev_status = row.status
        before = _customer_dict(row)
        row.status = "inactive"
        row.version = int(row.version) + 1
        row.updated_at = _utc_now()
        if body.reason is not None and body.reason.strip() != "":
            prov = dict(row.provenance_json) if type(row.provenance_json) is dict else {}
            prov["deactivationReason"] = body.reason.strip()
            row.provenance_json = prov
            flag_modified(row, "provenance_json")
        session.flush()
        after = permission_service.serialize(principal, _customer_dict(row), {})
        return {
            **after,
            "applied": True,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "Customer.revert_deactivate",
                "payload": {
                    "previousStatus": prev_status,
                    "permission": "customer:write",
                },
            },
        }

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="customer:write",
            risk_tier=RiskTier.MEDIUM,
            action="Customer.deactivate",
            entity="Customer",
            entity_id=row.id,
            payload=payload_data,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 3. 联系人 (Contacts, 字段权限脱敏)
# ---------------------------------------------------------------------------


def list_contacts(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    customer_id: str | None,
) -> dict[str, Any]:
    """分页查询 CRM 联系人列表(联系方式按字段权限脱敏)."""
    permission_service.require(principal, "contact:read")
    statement = select(CrmContact)
    if customer_id is not None and customer_id.strip() != "":
        parsed_cid = _parse_filter_uuid(customer_id, "customerId 格式无效")
        statement = statement.where(CrmContact.customer_id == parsed_cid)
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        statement = statement.outerjoin(
            CrmCustomer, CrmContact.customer_id == CrmCustomer.id
        ).where(
            or_(
                CrmContact.name.ilike(pattern),
                CrmContact.title.ilike(pattern),
                CrmCustomer.name.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _CONTACT_SORT_COLUMNS,
        [CrmContact.created_at.desc(), CrmContact.id.asc()],
    )
    rows, total = _paginate(session, statement, ordering, page=page, page_size=page_size)
    names = _customer_names_map(session, [row.customer_id for row in rows])
    field_perms = _contact_field_permissions(session)
    items = [
        _contact_dict(
            row,
            account_name=names.get(row.customer_id),
            principal=principal,
            permission_service=permission_service,
            field_perms=field_perms,
        )
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def get_contact(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    contact_id_raw: str,
) -> dict[str, Any]:
    """查询单个联系人详情(联系方式按字段权限脱敏)."""
    permission_service.require(principal, "contact:read")
    contact_id = _parse_uuid(contact_id_raw, message="联系人不存在")
    row = session.get(CrmContact, contact_id)
    if row is None:
        raise not_found(message="联系人不存在")
    cust = session.get(CrmCustomer, row.customer_id)
    account_name = None if cust is None else cust.name
    field_perms = _contact_field_permissions(session)
    return _contact_dict(
        row,
        account_name=account_name,
        principal=principal,
        permission_service=permission_service,
        field_perms=field_perms,
    )


# ---------------------------------------------------------------------------
# 4. 线索 (Leads)
# ---------------------------------------------------------------------------


def list_leads(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    stage: str | None,
) -> dict[str, Any]:
    """分页查询销售线索列表."""
    permission_service.require(principal, "lead:read")
    statement = select(CrmLead)
    if stage is not None and stage.strip() != "":
        statement = statement.where(CrmLead.stage == stage.strip())
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            or_(
                CrmLead.name.ilike(pattern),
                CrmLead.company.ilike(pattern),
                CrmLead.email.ilike(pattern),
                CrmLead.source.ilike(pattern),
                CrmLead.stage.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _LEAD_SORT_COLUMNS,
        [CrmLead.created_at.desc(), CrmLead.id.asc()],
    )
    rows, total = _paginate(session, statement, ordering, page=page, page_size=page_size)
    items = [permission_service.serialize(principal, _lead_dict(row), {}) for row in rows]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def create_lead(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: LeadCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建销售线索(中风险, 支持 24h Lead.cancel_draft 撤销)."""
    permission_service.require(principal, "lead:create")
    actor_uid = _require_actor_uid(principal)
    if body.owner_user_id is not None:
        _validate_active_user(session, body.owner_user_id, label="负责人")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Lead.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    lead_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        row = CrmLead(
            id=lead_id,
            name=body.name,
            company=body.company.strip(),
            email=body.email.strip(),
            phone=body.phone.strip(),
            source=body.source,
            owner_user_id=body.owner_user_id,
            stage="new",
            customer_id=None,
            contact_id=None,
            opportunity_id=None,
            version=1,
            created_by=actor_uid,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "Lead.create", extra=None),
        )
        session.add(row)
        session.flush()
        after = permission_service.serialize(principal, _lead_dict(row), {})
        return {
            **after,
            "applied": True,
            **action_audit(before={"exists": False, "id": str(lead_id)}, after=after),
            "undo": {
                "action": "Lead.cancel_draft",
                "payload": {"permission": "lead:create"},
            },
        }

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="lead:create",
            risk_tier=RiskTier.MEDIUM,
            action="Lead.create",
            entity="Lead",
            entity_id=lead_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_lead(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    lead_id_raw: str,
) -> dict[str, Any]:
    """查询单个线索详情."""
    permission_service.require(principal, "lead:read")
    lead_id = _parse_uuid(lead_id_raw, message="线索不存在")
    row = session.get(CrmLead, lead_id)
    if row is None:
        raise not_found(message="线索不存在")
    return permission_service.serialize(principal, _lead_dict(row), {})


def set_lead_stage(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    lead_id_raw: str,
    body: LeadStageBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """修改线索阶段(看板拖拽, 低风险)."""
    permission_service.require(principal, "lead:write")
    _require_actor_uid(principal)
    lead_id = _parse_uuid(lead_id_raw, message="线索不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Lead.set_stage",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    row = session.scalar(lock_for_update(session, select(CrmLead).where(CrmLead.id == lead_id)))
    if row is None:
        raise not_found(message="线索不存在")
    if row.stage == "converted" or row.stage not in _LEAD_EDITABLE_STAGES:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"线索当前阶段 {row.stage} 不允许变更阶段",
            status_code=409,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Lead",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    def business_action() -> dict[str, Any]:
        before = _lead_dict(row)
        row.stage = body.stage
        row.version = int(row.version) + 1
        row.updated_at = _utc_now()
        session.flush()
        after = permission_service.serialize(principal, _lead_dict(row), {})
        return {
            **after,
            "applied": True,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="lead:write",
            risk_tier=RiskTier.LOW,
            action="Lead.set_stage",
            entity="Lead",
            entity_id=row.id,
            payload=payload_data,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def _resolve_convert_amount(body: LeadConvertBody) -> tuple[Decimal, str]:
    if body.expected_amount is not None:
        return (
            Decimal(body.expected_amount.amount_minor) / _MINOR_DIVISOR,
            body.expected_amount.currency.upper(),
        )
    currency = body.currency if body.currency is not None else "USD"
    if body.expected_amount_minor is not None:
        return Decimal(body.expected_amount_minor) / _MINOR_DIVISOR, currency
    return Decimal("0"), currency


def convert_lead(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    lead_id_raw: str,
    body: LeadConvertBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """线索转为客户、联系人与商机(中风险, 支持 24h Lead.revert_convert 撤销)."""
    permission_service.require(principal, "lead:create")
    actor_uid = _require_actor_uid(principal)
    lead_id = _parse_uuid(lead_id_raw, message="线索不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Lead.convert",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    row = session.scalar(lock_for_update(session, select(CrmLead).where(CrmLead.id == lead_id)))
    if row is None:
        raise not_found(message="线索不存在")
    if row.stage not in _LEAD_CONVERTIBLE_STAGES:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"线索当前阶段 {row.stage} 不允许转化",
            status_code=409,
        )

    if body.store_id is not None:
        _require_store_allowed(permission_service, principal, "Opportunity", body.store_id)
        if session.get(Store, body.store_id) is None:
            raise not_found(message="店铺不存在")

    existing_cust: CrmCustomer | None
    if body.customer_id is not None:
        existing_cust = session.get(CrmCustomer, body.customer_id)
        if existing_cust is None:
            raise not_found(message="目标客户不存在")
        if existing_cust.status == "inactive":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION, "已停用客户不可绑定转化商机", status_code=409
            )
    else:
        existing_cust = None

    existing_contact: CrmContact | None
    if body.contact_id is not None:
        if existing_cust is None:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "指定 contactId 时必须同时指定 customerId",
                status_code=422,
            )
        existing_contact = session.get(CrmContact, body.contact_id)
        if existing_contact is None:
            raise not_found(message="目标联系人不存在")
        if existing_contact.customer_id != existing_cust.id:
            raise APIError(
                ErrorCode.VALIDATION_ERROR,
                "联系人不属于指定客户",
                status_code=422,
            )
    else:
        existing_contact = None

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Lead",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )
    amount_dec, currency = _resolve_convert_amount(body)
    field_perms = _contact_field_permissions(session)

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        prev_stage = row.stage
        before = _lead_dict(row)

        created_customer_id: str | None
        if existing_cust is not None:
            cust = existing_cust
            created_customer_id = None
        else:
            fallback_name = row.company.strip() if row.company.strip() != "" else row.name
            cust_name = body.customer_name if body.customer_name is not None else fallback_name
            cust = CrmCustomer(
                id=uuid4(),
                name=cust_name,
                kind="enterprise",
                country="US",
                currency=currency,
                owner_user_id=row.owner_user_id,
                website="",
                email=row.email,
                phone=row.phone,
                note=f"由线索 {row.name} 转化",
                tags_json=["线索转化"],
                status="active",
                version=1,
                created_by=actor_uid,
                created_at=now,
                updated_at=now,
                provenance_json=_provenance(
                    principal, "Lead.convert", extra={"leadId": str(row.id)}
                ),
            )
            session.add(cust)
            session.flush()
            created_customer_id = str(cust.id)

        created_contact_id: str | None
        if existing_contact is not None:
            contact = existing_contact
            created_contact_id = None
        else:
            contact = CrmContact(
                id=uuid4(),
                customer_id=cust.id,
                name=row.name,
                title="主要联系人",
                phone=row.phone,
                email=row.email,
                is_primary=True,
                version=1,
                created_by=actor_uid,
                created_at=now,
                updated_at=now,
                provenance_json=_provenance(
                    principal, "Lead.convert", extra={"leadId": str(row.id)}
                ),
            )
            session.add(contact)
            session.flush()
            created_contact_id = str(contact.id)

        opp_name = (
            body.opportunity_name if body.opportunity_name is not None else f"{cust.name} 合作商机"
        )
        opp = CrmOpportunity(
            id=uuid4(),
            customer_id=cust.id,
            lead_id=row.id,
            store_id=body.store_id,
            name=opp_name,
            expected_amount=amount_dec,
            currency=currency,
            internal_sku=body.internal_sku.strip() if body.internal_sku is not None else None,
            qty=body.qty,
            stage="open",
            lose_reason=None,
            sales_order_id=None,
            owner_user_id=row.owner_user_id,
            version=1,
            created_by=actor_uid,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "Lead.convert", extra={"leadId": str(row.id)}),
        )
        session.add(opp)
        session.flush()

        row.stage = "converted"
        row.customer_id = cust.id
        row.contact_id = contact.id
        row.opportunity_id = opp.id
        row.version = int(row.version) + 1
        row.updated_at = now
        session.flush()

        lead_out = permission_service.serialize(principal, _lead_dict(row), {})
        cust_out = permission_service.serialize(principal, _customer_dict(cust), {})
        contact_out = _contact_dict(
            contact,
            account_name=cust.name,
            principal=principal,
            permission_service=permission_service,
            field_perms=field_perms,
        )
        opp_out = _opportunity_dict(opp, account_name=cust.name, related_orders=None)
        return {
            **lead_out,
            "applied": True,
            "lead": lead_out,
            "account": cust_out,
            "customer": cust_out,
            "contact": contact_out,
            "opportunity": opp_out,
            "customerId": str(cust.id),
            "contactId": str(contact.id),
            "opportunityId": str(opp.id),
            **action_audit(before=before, after=lead_out),
            "undo": {
                "action": "Lead.revert_convert",
                "payload": {
                    "opportunityId": str(opp.id),
                    "createdCustomerId": created_customer_id,
                    "createdContactId": None,
                    "linkedContactId": created_contact_id,
                    "previousStage": prev_stage,
                    "permission": "lead:create",
                },
            },
        }

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="lead:create",
            risk_tier=RiskTier.MEDIUM,
            action="Lead.convert",
            entity="Lead",
            entity_id=row.id,
            payload=payload_data,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 5. 商机 (Opportunities)
# ---------------------------------------------------------------------------


def list_opportunities(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    stage: str | None,
    store_id: str | None,
) -> dict[str, Any]:
    """分页查询商机列表(按店铺范围隔离)."""
    permission_service.require(principal, "lead:read")
    s_scope = permission_service.store_scope(principal, "Opportunity")
    statement = _apply_nullable_store_scope(
        select(CrmOpportunity), CrmOpportunity.store_id, s_scope
    )
    if store_id is not None and store_id.strip() != "":
        parsed_sid = _parse_filter_uuid(store_id, "storeId 格式无效")
        if not store_contains(s_scope, parsed_sid):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        statement = statement.where(CrmOpportunity.store_id == parsed_sid)
    if stage is not None and stage.strip() != "":
        statement = statement.where(CrmOpportunity.stage == stage.strip())
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            or_(
                CrmOpportunity.name.ilike(pattern),
                CrmOpportunity.stage.ilike(pattern),
                CrmOpportunity.internal_sku.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _OPP_SORT_COLUMNS,
        [CrmOpportunity.created_at.desc(), CrmOpportunity.id.asc()],
    )
    rows, total = _paginate(session, statement, ordering, page=page, page_size=page_size)
    names = _customer_names_map(session, [row.customer_id for row in rows])
    items = [
        _opportunity_dict(
            row,
            account_name=names.get(row.customer_id),
            related_orders=None,
        )
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def get_opportunity(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    opportunity_id_raw: str,
) -> dict[str, Any]:
    """查询单个商机详情(含关联销售订单并校验店铺数据范围)."""
    permission_service.require(principal, "lead:read")
    s_scope = permission_service.store_scope(principal, "Opportunity")
    opp_id = _parse_uuid(opportunity_id_raw, message="商机不存在")
    row = session.get(CrmOpportunity, opp_id)
    if row is None:
        raise not_found(message="商机不存在")
    if row.store_id is not None and not store_contains(s_scope, row.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    cust = session.get(CrmCustomer, row.customer_id)
    account_name = None if cust is None else cust.name
    orders = list(
        session.scalars(
            select(SalesOrder).where(
                or_(
                    SalesOrder.opportunity_id == row.id,
                    SalesOrder.id == row.sales_order_id,
                )
                if row.sales_order_id is not None
                else SalesOrder.opportunity_id == row.id
            )
        )
    )
    return _opportunity_dict(row, account_name=account_name, related_orders=orders)


def win_opportunity(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    opportunity_id_raw: str,
    body: OpportunityWinBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """商机赢单并生成 SalesOrder 草稿(中风险, 支持 24h Opportunity.revert_win 撤销)."""
    permission_service.require(principal, "customer:write")
    _require_actor_uid(principal)
    opp_id = _parse_uuid(opportunity_id_raw, message="商机不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Opportunity.win",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    row = session.scalar(
        lock_for_update(session, select(CrmOpportunity).where(CrmOpportunity.id == opp_id))
    )
    if row is None:
        raise not_found(message="商机不存在")

    opp_scope = permission_service.store_scope(principal, "Opportunity")
    if row.store_id is not None and not store_contains(opp_scope, row.store_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    target_store_id: UUID | None
    if body.store_id is not None:
        if row.store_id is not None and body.store_id != row.store_id:
            raise APIError(ErrorCode.VALIDATION_ERROR, "商机已绑定店铺不可变更", status_code=422)
        if not store_contains(opp_scope, body.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        target_store_id = body.store_id
    else:
        target_store_id = row.store_id

    if target_store_id is None:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "赢单生成销售订单必须指定有效 storeId",
            status_code=422,
        )
    _require_store_allowed(permission_service, principal, "SalesOrder", target_store_id)
    if session.get(Store, target_store_id) is None:
        raise not_found(message="店铺不存在")

    if row.stage != "open" or row.sales_order_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"商机当前阶段 {row.stage} 不允许赢单",
            status_code=409,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Opportunity",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )

    target_sku = body.internal_sku if body.internal_sku is not None else row.internal_sku
    if target_sku is None or target_sku.strip() == "":
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "赢单生成销售订单必须指定有效 internalSku",
            status_code=422,
        )
    normalized_sku = target_sku.strip()
    sku_row = session.scalar(
        select(Sku)
        .where(
            Sku.internal_sku == normalized_sku,
            Sku.active.is_(True),
            or_(Sku.store_id == target_store_id, Sku.store_id.is_(None)),
        )
        .order_by(Sku.store_id.desc())
        .limit(1)
    )
    if sku_row is None:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            f"SKU {normalized_sku} 不存在或未在该店铺启用",
            status_code=422,
        )

    target_qty = body.qty if body.qty is not None else int(row.qty)
    if target_qty < 1:
        raise APIError(ErrorCode.VALIDATION_ERROR, "数量 qty 必须大于等于 1", status_code=422)

    if body.amount is not None:
        target_amount = Decimal(body.amount.amount_minor) / _MINOR_DIVISOR
        target_currency = body.amount.currency.upper()
    else:
        target_amount = row.expected_amount
        target_currency = row.currency.upper()

    if target_amount <= Decimal("0"):
        raise APIError(ErrorCode.VALIDATION_ERROR, "赢单金额必须大于 0", status_code=422)

    cust = session.get(CrmCustomer, row.customer_id)
    if cust is None:
        raise not_found(message="关联客户不存在")
    if cust.status == "inactive":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "关联客户已停用", status_code=409)

    line_title = sku_row.title if sku_row.title is not None and sku_row.title != "" else row.name
    unit_price = (target_amount / Decimal(target_qty)).quantize(
        _UNIT_PRICE_QUANTUM, rounding=ROUND_HALF_UP
    )

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        prev_stage = row.stage
        before = _opportunity_dict(row, account_name=cust.name, related_orders=None)

        order_id = uuid4()
        order = SalesOrder(
            id=order_id,
            store_id=target_store_id,
            order_no=f"CRM-OPP-{now.strftime('%Y%m%d')}-{order_id.hex[:8].upper()}",
            ordered_at=now,
            status="draft",
            fulfillment="Merchant",
            warehouse_id=body.warehouse_id,
            tracking_no=None,
            shipped_at=None,
            refund_amount_minor=Decimal("0.0000"),
            currency=target_currency,
            customer_id=cust.id,
            opportunity_id=row.id,
            shipment_id=None,
            buyer_name=cust.name,
            buyer_email=cust.email if cust.email != "" else None,
            provenance_json=_provenance(
                principal, "Opportunity.win", extra={"opportunityId": str(row.id)}
            ),
            version=1,
            created_at=now,
            updated_at=now,
        )
        line = SalesOrderLine(
            id=uuid4(),
            order_id=order_id,
            line_no=1,
            internal_sku=normalized_sku,
            title=line_title,
            qty=target_qty,
            unit_price_amount=unit_price,
            currency=target_currency,
        )
        session.add(order)
        session.add(line)
        session.flush()

        row.store_id = target_store_id
        row.internal_sku = normalized_sku
        row.qty = target_qty
        row.expected_amount = target_amount
        row.currency = target_currency
        row.stage = "won"
        row.sales_order_id = order_id
        row.version = int(row.version) + 1
        row.updated_at = now
        session.flush()

        after = _opportunity_dict(row, account_name=cust.name, related_orders=[order])
        return {
            **after,
            "applied": True,
            "salesOrderId": str(order_id),
            "salesOrder": {
                "id": str(order_id),
                "orderNo": order.order_no,
                "status": order.status,
                "storeId": str(order.store_id),
                "currency": order.currency,
            },
            **action_audit(before=before, after=after),
            "undo": {
                "action": "Opportunity.revert_win",
                "payload": {
                    "salesOrderId": str(order_id),
                    "previousStage": prev_stage,
                    "permission": "customer:write",
                },
            },
        }

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="customer:write",
            risk_tier=RiskTier.MEDIUM,
            action="Opportunity.win",
            entity="Opportunity",
            entity_id=row.id,
            payload=payload_data,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def lose_opportunity(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    opportunity_id_raw: str,
    body: OpportunityLoseBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """商机输单并记录 lossReason(中风险, 支持 24h Opportunity.revert_lose 撤销)."""
    permission_service.require(principal, "customer:write")
    _require_actor_uid(principal)
    opp_id = _parse_uuid(opportunity_id_raw, message="商机不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Opportunity.lose",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    row = session.scalar(
        lock_for_update(session, select(CrmOpportunity).where(CrmOpportunity.id == opp_id))
    )
    if row is None:
        raise not_found(message="商机不存在")
    if row.store_id is not None:
        _require_store_allowed(permission_service, principal, "Opportunity", row.store_id)
    if row.stage != "open":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"商机当前阶段 {row.stage} 不允许输单",
            status_code=409,
        )

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Opportunity",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )
    cust = session.get(CrmCustomer, row.customer_id)
    account_name = None if cust is None else cust.name
    reason_text = body.resolved_reason()

    def business_action() -> dict[str, Any]:
        prev_stage = row.stage
        before = _opportunity_dict(row, account_name=account_name, related_orders=None)
        row.stage = "lost"
        row.lose_reason = reason_text
        row.version = int(row.version) + 1
        row.updated_at = _utc_now()
        session.flush()
        after = _opportunity_dict(row, account_name=account_name, related_orders=None)
        return {
            **after,
            "applied": True,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "Opportunity.revert_lose",
                "payload": {
                    "previousStage": prev_stage,
                    "permission": "customer:write",
                },
            },
        }

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="customer:write",
            risk_tier=RiskTier.MEDIUM,
            action="Opportunity.lose",
            entity="Opportunity",
            entity_id=row.id,
            payload=payload_data,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 6. 跟进日历 (Activities)
# ---------------------------------------------------------------------------


def list_activities(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    customer_id: str | None,
    lead_id: str | None,
    opportunity_id: str | None,
) -> dict[str, Any]:
    """分页查询跟进提醒与日程记录."""
    permission_service.require(principal, "contact:read")
    statement = select(CrmActivity)
    if customer_id is not None and customer_id.strip() != "":
        statement = statement.where(
            CrmActivity.customer_id == _parse_filter_uuid(customer_id, "customerId 格式无效")
        )
    if lead_id is not None and lead_id.strip() != "":
        statement = statement.where(
            CrmActivity.lead_id == _parse_filter_uuid(lead_id, "leadId 格式无效")
        )
    if opportunity_id is not None and opportunity_id.strip() != "":
        statement = statement.where(
            CrmActivity.opportunity_id
            == _parse_filter_uuid(opportunity_id, "opportunityId 格式无效")
        )
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            or_(
                CrmActivity.subject.ilike(pattern),
                CrmActivity.kind.ilike(pattern),
                CrmActivity.status.ilike(pattern),
                CrmActivity.note.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _ACTIVITY_SORT_COLUMNS,
        [CrmActivity.scheduled_at.desc(), CrmActivity.id.asc()],
    )
    rows, total = _paginate(session, statement, ordering, page=page, page_size=page_size)
    items = [_activity_dict(row) for row in rows]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def create_activity(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: ActivityCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建跟进提醒(低风险 L3 白名单)."""
    permission_service.require(principal, "customer:write")
    actor_uid = _require_actor_uid(principal)

    if body.customer_id is not None and session.get(CrmCustomer, body.customer_id) is None:
        raise not_found(message="关联客户不存在")
    if body.lead_id is not None and session.get(CrmLead, body.lead_id) is None:
        raise not_found(message="关联线索不存在")
    if body.opportunity_id is not None:
        opp = session.get(CrmOpportunity, body.opportunity_id)
        if opp is None:
            raise not_found(message="关联商机不存在")
        if opp.store_id is not None:
            _require_store_allowed(permission_service, principal, "Opportunity", opp.store_id)
    if body.owner_user_id is not None:
        _validate_active_user(session, body.owner_user_id, label="负责人")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Activity.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    act_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        scheduled = _normalize_utc(body.scheduled_at) if body.scheduled_at is not None else now
        row = CrmActivity(
            id=act_id,
            customer_id=body.customer_id,
            lead_id=body.lead_id,
            opportunity_id=body.opportunity_id,
            kind=body.kind,
            subject=body.subject,
            scheduled_at=scheduled,
            owner_user_id=body.owner_user_id if body.owner_user_id is not None else actor_uid,
            status=body.status,
            note=body.note.strip(),
            version=1,
            created_by=actor_uid,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "Activity.create", extra=None),
        )
        session.add(row)
        session.flush()
        serialized = _activity_dict(row)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="Activity",
            action="Activity.create",
            diff={"before": None, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="activity.created",
                entity_type="Activity",
                entity_id=str(act_id),
                action_id="Activity.create",
                payload_json={"result": serialized, "riskTier": RiskTier.LOW.value},
                created_at=now,
            )
        )
        session.flush()
        return {**serialized, "applied": True, "auditLogId": str(audit.id)}

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="customer:write",
            risk_tier=RiskTier.LOW,
            action="Activity.create",
            entity="Activity",
            entity_id=None,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


# ---------------------------------------------------------------------------
# 7. 售后工单与对外回复审批 (Tickets & Replies)
# ---------------------------------------------------------------------------


def list_tickets(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    status: str | None,
    priority: str | None,
    category: str | None,
) -> dict[str, Any]:
    """分页查询售后工单列表(关联订单按店铺范围过滤)."""
    permission_service.require(principal, "ticket:read")
    sales_scope = permission_service.store_scope(principal, "SalesOrder")
    statement = select(CrmTicket)
    if not isinstance(sales_scope, AllStores):
        if not sales_scope:
            statement = statement.where(CrmTicket.sales_order_id.is_(None))
        else:
            statement = statement.outerjoin(
                SalesOrder, CrmTicket.sales_order_id == SalesOrder.id
            ).where(or_(CrmTicket.sales_order_id.is_(None), SalesOrder.store_id.in_(sales_scope)))
    if status is not None and status.strip() != "":
        statement = statement.where(CrmTicket.status == status.strip())
    if priority is not None and priority.strip() != "":
        statement = statement.where(CrmTicket.priority == priority.strip())
    if category is not None and category.strip() != "":
        statement = statement.where(CrmTicket.category == category.strip())
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            or_(
                CrmTicket.subject.ilike(pattern),
                CrmTicket.category.ilike(pattern),
                CrmTicket.priority.ilike(pattern),
                CrmTicket.status.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _TICKET_SORT_COLUMNS,
        [CrmTicket.created_at.desc(), CrmTicket.id.asc()],
    )
    rows, total = _paginate(session, statement, ordering, page=page, page_size=page_size)
    cust_ids = [row.customer_id for row in rows if row.customer_id is not None]
    order_ids = [row.sales_order_id for row in rows if row.sales_order_id is not None]
    names = _customer_names_map(session, cust_ids)
    order_nos = _order_nos_map(session, order_ids)
    items = [
        _ticket_dict(
            row,
            account_name=None if row.customer_id is None else names.get(row.customer_id),
            order_no=None if row.sales_order_id is None else order_nos.get(row.sales_order_id),
        )
        for row in rows
    ]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


def create_ticket(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: TicketCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建内部售后工单(低风险 L3)."""
    permission_service.require(principal, "ticket:create")
    actor_uid = _require_actor_uid(principal)

    cust_name: str | None
    if body.customer_id is not None:
        cust = session.get(CrmCustomer, body.customer_id)
        if cust is None:
            raise not_found(message="关联客户不存在")
        cust_name = cust.name
    else:
        cust_name = None

    resolved_order: SalesOrder | None
    if body.sales_order_id is not None:
        resolved_order = session.get(SalesOrder, body.sales_order_id)
        if resolved_order is None:
            raise not_found(message="关联销售订单不存在")
    elif body.order_no is not None and body.order_no.strip() != "":
        resolved_order = session.scalar(
            select(SalesOrder).where(SalesOrder.order_no == body.order_no.strip()).limit(1)
        )
        if resolved_order is None:
            raise not_found(message="关联销售订单不存在")
    else:
        resolved_order = None

    if resolved_order is not None:
        _require_store_allowed(permission_service, principal, "SalesOrder", resolved_order.store_id)

    if body.assignee_user_id is not None:
        _validate_active_user(session, body.assignee_user_id, label="处理人")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Ticket.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    ticket_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        row = CrmTicket(
            id=ticket_id,
            customer_id=body.customer_id,
            sales_order_id=None if resolved_order is None else resolved_order.id,
            subject=body.subject,
            category=body.category,
            priority=body.priority,
            status="open",
            replies_json=[],
            assignee_user_id=body.assignee_user_id,
            version=1,
            created_by=actor_uid,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "Ticket.create", extra=None),
        )
        session.add(row)
        session.flush()
        serialized = _ticket_dict(
            row,
            account_name=cust_name,
            order_no=None if resolved_order is None else resolved_order.order_no,
        )
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="Ticket",
            action="Ticket.create",
            diff={"before": None, "after": serialized},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="ticket.created",
                entity_type="Ticket",
                entity_id=str(ticket_id),
                action_id="Ticket.create",
                payload_json={"result": serialized, "riskTier": RiskTier.LOW.value},
                created_at=now,
            )
        )
        session.flush()
        return {**serialized, "applied": True, "auditLogId": str(audit.id)}

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="ticket:create",
            risk_tier=RiskTier.LOW,
            action="Ticket.create",
            entity="Ticket",
            entity_id=None,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def get_ticket(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    ticket_id_raw: str,
) -> dict[str, Any]:
    """查询单个售后工单详情."""
    permission_service.require(principal, "ticket:read")
    ticket_id = _parse_uuid(ticket_id_raw, message="工单不存在")
    row = session.get(CrmTicket, ticket_id)
    if row is None:
        raise not_found(message="工单不存在")
    _require_ticket_order_scope(session, permission_service, principal, row.sales_order_id)
    cust = session.get(CrmCustomer, row.customer_id) if row.customer_id is not None else None
    order = session.get(SalesOrder, row.sales_order_id) if row.sales_order_id is not None else None
    return _ticket_dict(
        row,
        account_name=None if cust is None else cust.name,
        order_no=None if order is None else order.order_no,
    )


def set_ticket_status(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    ticket_id_raw: str,
    body: TicketStatusBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """更新工单状态、分类、优先级或指派人(低风险)."""
    permission_service.require(principal, "ticket:write")
    _require_actor_uid(principal)
    ticket_id = _parse_uuid(ticket_id_raw, message="工单不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Ticket.set_status",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    row = session.scalar(
        lock_for_update(session, select(CrmTicket).where(CrmTicket.id == ticket_id))
    )
    if row is None:
        raise not_found(message="工单不存在")
    _require_ticket_order_scope(session, permission_service, principal, row.sales_order_id)

    if body.expected_version is not None and body.expected_version != int(row.version):
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": body.expected_version, "actualVersion": int(row.version)},
        )
    if body.status is not None:
        if body.status not in _TICKET_STATUSES:
            raise APIError(ErrorCode.VALIDATION_ERROR, "不支持的工单状态", status_code=422)
        if row.status == "closed" and body.status != "closed":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION, "已关闭工单不允许再变更状态", status_code=409
            )
    if body.assignee_user_id is not None:
        _validate_active_user(session, body.assignee_user_id, label="处理人")

    cust = session.get(CrmCustomer, row.customer_id) if row.customer_id is not None else None
    order = session.get(SalesOrder, row.sales_order_id) if row.sales_order_id is not None else None
    account_name = None if cust is None else cust.name
    order_no = None if order is None else order.order_no

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        before = _ticket_dict(row, account_name=account_name, order_no=order_no)
        if body.status is not None:
            row.status = body.status
        if body.category is not None:
            row.category = body.category
        if body.priority is not None:
            row.priority = body.priority
        if "assignee_user_id" in body.model_fields_set:
            row.assignee_user_id = body.assignee_user_id
        row.version = int(row.version) + 1
        row.updated_at = now
        session.flush()
        after = _ticket_dict(row, account_name=account_name, order_no=order_no)
        audit = DefaultAuditRecorder(session).record(
            principal=principal,
            entity="Ticket",
            action="Ticket.set_status",
            diff={"before": before, "after": after},
            request_id=request_id,
            tool_call_id=tool_call_id,
        )
        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="ticket.set_status.done",
                entity_type="Ticket",
                entity_id=str(row.id),
                action_id="Ticket.set_status",
                payload_json={"result": after, "riskTier": RiskTier.LOW.value},
                created_at=now,
            )
        )
        session.flush()
        return {**after, "applied": True, "auditLogId": str(audit.id)}

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="ticket:write",
            risk_tier=RiskTier.LOW,
            action="Ticket.set_status",
            entity="Ticket",
            entity_id=None,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def ticket_version(session: Session, entity_id: str) -> int:
    """供高风险审批绑定与乐观锁校验的当前工单版本号读取."""
    row = session.get(CrmTicket, UUID(entity_id))
    if row is None:
        raise not_found(message="工单不存在")
    return int(row.version)


def _execute_ticket_reply(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    ticket_id: UUID,
    *,
    reply_text: str,
    channel: str,
    next_status: str | None,
    expected_version: int,
) -> dict[str, Any]:
    permission_service.require(principal, "ticket:write")
    row = session.scalar(
        lock_for_update(session, select(CrmTicket).where(CrmTicket.id == ticket_id))
    )
    if row is None:
        raise not_found(message="工单不存在")
    _require_ticket_order_scope(session, permission_service, principal, row.sales_order_id)
    if int(row.version) != expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": expected_version, "actualVersion": int(row.version)},
        )
    if row.status == "closed":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "已关闭工单不可再对外回复", status_code=409)

    cust = session.get(CrmCustomer, row.customer_id) if row.customer_id is not None else None
    order = session.get(SalesOrder, row.sales_order_id) if row.sales_order_id is not None else None
    account_name = None if cust is None else cust.name
    order_no = None if order is None else order.order_no

    now = _utc_now()
    before = _ticket_dict(row, account_name=account_name, order_no=order_no)
    replies = list(row.replies_json) if type(row.replies_json) is list else []
    entry = {
        "id": str(uuid4()),
        "channel": channel,
        "content": reply_text,
        "authorUserId": (
            None if principal.effective_user_id is None else str(principal.effective_user_id)
        ),
        "actorType": "agent" if principal.is_agent else "human",
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
        "repliedAt": _iso_utc(now),
    }
    replies.append(entry)
    row.replies_json = replies
    flag_modified(row, "replies_json")

    if next_status is not None:
        row.status = next_status
    elif row.status == "open":
        row.status = "in_progress"
    row.version = int(row.version) + 1
    row.updated_at = now
    session.flush()

    after = _ticket_dict(row, account_name=account_name, order_no=order_no)
    return {
        **after,
        "reply": entry,
        "applied": True,
        **action_audit(before=before, after=after),
    }


def submit_ticket_reply(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    ticket_id_raw: str,
    body: TicketReplyBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """发起工单对外回复(L2 高风险, Agent 或配置审批规则时生成待审单, 批准后写入 replies_json)."""
    permission_service.require(principal, "ticket:write")
    _require_actor_uid(principal)
    ticket_id = _parse_uuid(ticket_id_raw, message="工单不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key is not None:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Ticket.replies",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    row = session.scalar(
        lock_for_update(session, select(CrmTicket).where(CrmTicket.id == ticket_id))
    )
    if row is None:
        raise not_found(message="工单不存在")
    _require_ticket_order_scope(session, permission_service, principal, row.sales_order_id)
    if row.status == "closed":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "已关闭工单不可再对外回复", status_code=409)

    dispatcher_expected_version = _check_optimistic_lock(
        session,
        entity="Ticket",
        entity_id=row.id,
        row_version=row.version,
        expected_version=body.expected_version,
    )
    bound_version = int(row.version)
    reply_text = body.resolved_content()
    channel = body.channel.strip()
    next_status = body.next_status

    return cast(
        dict[str, Any],
        _build_dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="ticket:write",
            risk_tier=RiskTier.HIGH,
            action="Ticket.replies",
            entity="Ticket",
            entity_id=row.id,
            payload=payload_data,
            expected_version=dispatcher_expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_ticket_reply(
                session,
                principal,
                permission_service,
                row.id,
                reply_text=reply_text,
                channel=channel,
                next_status=next_status,
                expected_version=bound_version,
            ),
        ),
    )


def apply_ticket_reply(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """审批通过后由执行器回调完成工单对外回复写入."""
    raw_payload = effect["payload"]
    body = TicketReplyBody.model_validate(raw_payload)
    return _execute_ticket_reply(
        session,
        principal,
        permission_service,
        UUID(str(effect["entityId"])),
        reply_text=body.resolved_content(),
        channel=body.channel.strip(),
        next_status=body.next_status,
        expected_version=int(effect["boundVersion"]),
    )


register_effect("Ticket.replies", apply_ticket_reply, ticket_version)


# ---------------------------------------------------------------------------
# 8. 客户评价 (CustomerReviews)
# ---------------------------------------------------------------------------


def list_reviews(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    store_id: str | None,
    rating: int | None,
    internal_sku: str | None,
) -> dict[str, Any]:
    """分页查询平台商品客户评价(按店铺数据范围隔离)."""
    permission_service.require(principal, "ticket:read")
    s_scope = permission_service.store_scope(principal, "CustomerReview")
    statement = apply_store_scope(select(CrmCustomerReview), CrmCustomerReview.store_id, s_scope)
    if store_id is not None and store_id.strip() != "":
        parsed_sid = _parse_filter_uuid(store_id, "storeId 格式无效")
        if not store_contains(s_scope, parsed_sid):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        statement = statement.where(CrmCustomerReview.store_id == parsed_sid)
    if rating is not None:
        statement = statement.where(CrmCustomerReview.rating == rating)
    if internal_sku is not None and internal_sku.strip() != "":
        statement = statement.where(CrmCustomerReview.internal_sku == internal_sku.strip())
    if q is not None and q.strip() != "":
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            or_(
                CrmCustomerReview.author.ilike(pattern),
                CrmCustomerReview.title.ilike(pattern),
                CrmCustomerReview.content.ilike(pattern),
                CrmCustomerReview.internal_sku.ilike(pattern),
                CrmCustomerReview.source.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _REVIEW_SORT_COLUMNS,
        [CrmCustomerReview.reviewed_at.desc(), CrmCustomerReview.id.asc()],
    )
    rows, total = _paginate(session, statement, ordering, page=page, page_size=page_size)
    items = [_review_dict(row) for row in rows]
    return {"items": items, "page": page, "pageSize": page_size, "total": total}


__all__ = [
    "ActivityCreateBody",
    "CustomerCreateBody",
    "CustomerDeactivateBody",
    "LeadConvertBody",
    "LeadCreateBody",
    "LeadStageBody",
    "OpportunityLoseBody",
    "OpportunityWinBody",
    "TicketCreateBody",
    "TicketReplyBody",
    "TicketStatusBody",
    "apply_ticket_reply",
    "convert_lead",
    "create_activity",
    "create_customer",
    "create_lead",
    "create_ticket",
    "deactivate_customer",
    "get_contact",
    "get_crm_dashboard",
    "get_customer",
    "get_lead",
    "get_opportunity",
    "get_ticket",
    "list_activities",
    "list_contacts",
    "list_customers",
    "list_leads",
    "list_opportunities",
    "list_reviews",
    "list_tickets",
    "lose_opportunity",
    "set_lead_stage",
    "set_ticket_status",
    "submit_ticket_reply",
    "ticket_version",
    "win_opportunity",
]
