"""行政管理领域服务：行政合同、固定资产全周期、折旧凭证草稿、公告与办公用品领用。"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import ConfigDict, Field, StrictInt, StrictStr, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.agent.guard import get_ai_mode
from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel, Money
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.dialects import lock_for_update, uuid_text_match
from crosserp.db.schema import (
    AccountingPeriod,
    Approval,
    HrEmployee,
    OfficeAnnouncement,
    OfficeAsset,
    OfficeContract,
    OfficeDepreciationRun,
    OfficeSupply,
    OfficeSupplyRequest,
)
from crosserp.ledger.write_service import create_balanced_voucher_draft
from crosserp.platform.approval_effect import register_effect
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.vouchers.model import VoucherLineDraft

_SHANGHAI_TZ = timezone(timedelta(hours=8))
_MINOR_SCALE = Decimal(10000)
_MINOR_QUANTUM = Decimal("0.0001")
_APPROVED_STATES = frozenset({"approved", "auto_effective", "initiator_confirmed"})

_CONTRACT_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"draft", "active", "expired"}),
    "active": frozenset({"active", "expired"}),
    "expired": frozenset({"expired"}),
}


class OfficeContractCreateBody(CamelModel):
    """新建行政合同请求体。"""

    model_config = ConfigDict(
        alias_generator=CamelModel.model_config["alias_generator"],
        populate_by_name=True,
        extra="forbid",
    )

    contract_no: StrictStr | None = Field(default=None, alias="contractNo", max_length=64)
    title: StrictStr = Field(min_length=1, max_length=255)
    counterparty: StrictStr = Field(min_length=1, max_length=128)
    effective_from: date | None = Field(default=None, alias="effectiveFrom")
    expires_at: date = Field(alias="expiresAt")
    contract_amount: Money | None = Field(default=None, alias="contractAmount")
    owner_employee_id: UUID | None = Field(default=None, alias="ownerEmployeeId")
    note: StrictStr = Field(default="", max_length=512)

    @field_validator("title", "counterparty")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("字段不能为空")
        return stripped


class OfficeContractUpdateBody(CamelModel):
    """更新行政合同请求体。"""

    contract_no: StrictStr | None = Field(default=None, alias="contractNo", max_length=64)
    title: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    counterparty: StrictStr | None = Field(default=None, min_length=1, max_length=128)
    effective_from: date | None = Field(default=None, alias="effectiveFrom")
    expires_at: date | None = Field(default=None, alias="expiresAt")
    contract_amount: Money | None = Field(default=None, alias="contractAmount")
    owner_employee_id: UUID | None = Field(default=None, alias="ownerEmployeeId")
    status: Literal["draft", "active", "expired"] | None = Field(default=None)
    note: StrictStr | None = Field(default=None, max_length=512)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("title", "counterparty")
    @classmethod
    def _non_blank_optional(cls, value: str | None) -> str | None:
        if value is not None:
            stripped = value.strip()
            if not stripped:
                raise ValueError("字段不能为空")
            return stripped
        return None


class AssetCreateBody(CamelModel):
    """新增固定资产请求体（高风险 L2 审批后生效）。"""

    asset_code: StrictStr = Field(alias="assetCode", min_length=1, max_length=64)
    name: StrictStr = Field(min_length=1, max_length=128)
    category: StrictStr = Field(default="equipment", min_length=1, max_length=64)
    purchase_amount: Money = Field(alias="purchaseAmount")
    salvage_amount: Money | None = Field(default=None, alias="salvageAmount")
    useful_life_months: StrictInt = Field(default=36, alias="usefulLifeMonths", ge=1, le=600)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("asset_code", "name", "category")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("字段不能为空")
        return stripped

    @field_validator("purchase_amount")
    @classmethod
    def _validate_purchase(cls, value: Money) -> Money:
        if value.amount_minor <= 0:
            raise ValueError("购置原值必须大于 0")
        if value.currency != value.currency.upper():
            raise ValueError("币种必须是 3 位大写 ISO 代码")
        return value


class AssetCheckoutBody(CamelModel):
    """资产领用请求体（中风险 24h 可撤销）。"""

    holder_employee_id: UUID = Field(alias="holderEmployeeId")
    note: StrictStr = Field(default="", max_length=512)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class AssetReturnBody(CamelModel):
    """资产归还请求体（中风险 24h 可撤销）。"""

    note: StrictStr = Field(default="", max_length=512)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class AssetDisposeBody(CamelModel):
    """资产处置请求体（高风险 L2 审批后生成处置凭证草稿）。"""

    period: StrictStr | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    disposal_amount: Money | None = Field(default=None, alias="disposalAmount")
    reason: StrictStr = Field(default="", max_length=512)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class DepreciationRunCreateBody(CamelModel):
    """月度折旧计提运行请求体（高风险 L2 审批后生成折旧凭证草稿）。"""

    period: StrictStr = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    currency: StrictStr = Field(default="CNY", min_length=3, max_length=3)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)

    @field_validator("currency")
    @classmethod
    def _upper_ccy(cls, value: str) -> str:
        stripped = value.strip().upper()
        if len(stripped) != 3 or not stripped.isalpha():
            raise ValueError("币种必须是 3 位大写字母")
        return stripped


class AnnouncementCreateBody(CamelModel):
    """新建公告草稿请求体（中风险 24h 可撤销）。"""

    title: StrictStr = Field(min_length=1, max_length=255)
    content: StrictStr = Field(default="")
    audience: StrictStr = Field(default="all", min_length=1, max_length=64)

    @field_validator("title", "audience")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("字段不能为空")
        return stripped


class AnnouncementPublishBody(CamelModel):
    """发布公告请求体（critical 仅真人）。"""

    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


class SupplyRequestCreateBody(CamelModel):
    """办公用品领用申请请求体（中风险 24h 可撤销）。"""

    supply_id: UUID = Field(alias="supplyId")
    requested_qty: StrictInt = Field(alias="requestedQty", ge=1)
    reason: StrictStr = Field(default="", max_length=512)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    db_mode = get_ai_mode(session)
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    if db_mode != "normal" and dispatcher.ai_mode == "normal":
        dispatcher.ai_mode = db_mode
        dispatcher.ai_enabled = False
    return dispatcher


def _parse_uuid(raw: str, *, message: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _owner_id(principal: Principal) -> UUID:
    uid = principal.effective_user_id
    if uid is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录", status_code=401)
    return uid


def _money_dict(amount: Decimal, currency: str) -> dict[str, Any]:
    return {"amountMinor": to_amount_minor(amount), "currency": currency}


def _decimal_from_minor(amount_minor: int) -> Decimal:
    return Decimal(amount_minor) / _MINOR_SCALE


def _provenance(
    principal: Principal, action_id: str, extra: dict[str, Any] | None
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }
    if extra is not None:
        base.update(extra)
    return base


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    *,
    default_order: tuple[Any, ...],
    tie_breaker: Any,
) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return default_order
    descending = sort.startswith("-")
    field_name = sort[1:] if descending else sort
    if field_name not in columns:
        raise APIError(
            ErrorCode.VALIDATION_ERROR, f"sort 字段不支持: {field_name}", status_code=422
        )
    col = columns[field_name]
    if descending:
        return (col.desc(), tie_breaker.desc())
    return (col.asc(), tie_breaker.asc())


def _check_period_open(session: Session, period: str) -> None:
    row = session.scalar(select(AccountingPeriod).where(AccountingPeriod.period == period))
    if row is not None and row.status == "closed":
        raise APIError(
            ErrorCode.PERIOD_CLOSED,
            f"会计期间 {period} 已结账",
            details={"period": period},
            status_code=409,
        )


def _contract_dict(row: OfficeContract) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "contractNo": row.contract_no,
        "title": row.title,
        "counterparty": row.counterparty,
        "effectiveFrom": None if row.effective_from is None else row.effective_from.isoformat(),
        "expiresAt": row.expires_at.isoformat(),
        "contractAmount": _money_dict(row.contract_amount, row.currency),
        "currency": row.currency,
        "ownerEmployeeId": (None if row.owner_employee_id is None else str(row.owner_employee_id)),
        "status": row.status,
        "note": row.note,
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _asset_dict(row: OfficeAsset) -> dict[str, Any]:
    net_book_value = max(Decimal("0"), row.purchase_amount - row.accumulated_depreciation_amount)
    return {
        "id": str(row.id),
        "assetCode": row.asset_code,
        "name": row.name,
        "category": row.category,
        "currency": row.currency,
        "purchaseAmount": _money_dict(row.purchase_amount, row.currency),
        "salvageAmount": _money_dict(row.salvage_amount, row.currency),
        "accumulatedDepreciationAmount": _money_dict(
            row.accumulated_depreciation_amount, row.currency
        ),
        "monthlyDepreciationAmount": _money_dict(row.monthly_depreciation_amount, row.currency),
        "netBookValue": _money_dict(net_book_value, row.currency),
        "usefulLifeMonths": int(row.useful_life_months),
        "status": row.status,
        "holderEmployeeId": (
            None if row.holder_employee_id is None else str(row.holder_employee_id)
        ),
        "checkedOutAt": None
        if row.checked_out_at is None
        else row.checked_out_at.astimezone(UTC).isoformat(),
        "disposeVoucherId": (
            None if row.dispose_voucher_id is None else str(row.dispose_voucher_id)
        ),
        "approvalId": None if row.approval_id is None else str(row.approval_id),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _depreciation_run_dict(row: OfficeDepreciationRun) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "period": row.period,
        "currency": row.currency,
        "assetCount": int(row.asset_count),
        "depreciationAmount": _money_dict(row.depreciation_amount, row.currency),
        "voucherId": None if row.voucher_id is None else str(row.voucher_id),
        "status": row.status,
        "details": list(row.details_json),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _announcement_dict(row: OfficeAnnouncement) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "title": row.title,
        "content": row.content,
        "audience": row.audience,
        "status": row.status,
        "publishedBy": None if row.published_by is None else str(row.published_by),
        "publishedAt": (
            None if row.published_at is None else row.published_at.astimezone(UTC).isoformat()
        ),
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _supply_dict(row: OfficeSupply) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "code": row.code,
        "name": row.name,
        "unit": row.unit,
        "onHandQty": int(row.on_hand_qty),
        "safetyQty": int(row.safety_qty),
        "version": int(row.version),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _supply_request_dict(row: OfficeSupplyRequest, supply: OfficeSupply) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "supplyId": str(row.supply_id),
        "supplyCode": supply.code,
        "supplyName": supply.name,
        "remainingOnHandQty": int(supply.on_hand_qty),
        "requesterUserId": str(row.requester_user_id),
        "requestedQty": int(row.requested_qty),
        "reason": row.reason,
        "status": row.status,
        "version": int(row.version),
        "createdBy": None if row.created_by is None else str(row.created_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


# ---------------------------------------------------------------------------
# 1. 行政合同 (OfficeContract)
# ---------------------------------------------------------------------------

_CONTRACT_SORT = {
    "createdAt": OfficeContract.created_at,
    "expiresAt": OfficeContract.expires_at,
    "contractAmount": OfficeContract.contract_amount,
    "status": OfficeContract.status,
    "title": OfficeContract.title,
}


def list_contracts(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询行政合同列表。"""
    permission_service.require(principal, "contract:read")
    stmt = select(OfficeContract)
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(OfficeContract.id, q),
                OfficeContract.contract_no.ilike(pattern),
                OfficeContract.title.ilike(pattern),
                OfficeContract.counterparty.ilike(pattern),
                OfficeContract.status.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _CONTRACT_SORT,
        default_order=(OfficeContract.expires_at.asc(), OfficeContract.id.asc()),
        tie_breaker=OfficeContract.id,
    )
    total_val = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_val is None else int(total_val)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [_contract_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_contract(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: OfficeContractCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建行政合同草稿（中风险，支持 24h OfficeContract.cancel_draft 撤销）。"""
    permission_service.require(principal, "contract:create")
    owner_id = _owner_id(principal)
    if body.effective_from is not None and body.expires_at < body.effective_from:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "合同到期日不能早于生效日",
            status_code=422,
        )
    if (
        body.owner_employee_id is not None
        and session.get(HrEmployee, body.owner_employee_id) is None
    ):
        raise not_found(message="合同负责员工不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="OfficeContract.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    contract_id = uuid4()
    currency = "CNY" if body.contract_amount is None else body.contract_amount.currency
    amount = (
        Decimal("0.0000")
        if body.contract_amount is None
        else _decimal_from_minor(body.contract_amount.amount_minor)
    )

    def work() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = OfficeContract(
            id=contract_id,
            contract_no=body.contract_no,
            title=body.title,
            counterparty=body.counterparty,
            effective_from=body.effective_from,
            expires_at=body.expires_at,
            currency=currency,
            contract_amount=amount,
            owner_employee_id=body.owner_employee_id,
            status="draft",
            note=body.note,
            version=1,
            created_by=owner_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "OfficeContract.create", None),
        )
        session.add(row)
        session.flush()
        after = _contract_dict(row)
        return {
            **after,
            **action_audit(before={"exists": False, "id": str(row.id)}, after=after),
            "undo": {
                "action": "OfficeContract.cancel_draft",
                "payload": {"permission": "contract:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="contract:create",
            risk_tier=RiskTier.MEDIUM,
            action="OfficeContract.create",
            entity="OfficeContract",
            entity_id=contract_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=work,
        ),
    )


def update_contract(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    contract_id_raw: str,
    body: OfficeContractUpdateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """修改行政合同字段或激活状态（中风险，支持 24h OfficeContract.revert_update 撤销）。"""
    permission_service.require(principal, "contract:write")
    contract_id = _parse_uuid(contract_id_raw, message="行政合同不存在")
    row = session.get(OfficeContract, contract_id)
    if row is None:
        raise not_found(message="行政合同不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="OfficeContract.update",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if body.status is not None and body.status not in _CONTRACT_TRANSITIONS[row.status]:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"合同当前状态 {row.status} 不允许变更到 {body.status}",
            status_code=409,
        )
    if (
        body.owner_employee_id is not None
        and session.get(HrEmployee, body.owner_employee_id) is None
    ):
        raise not_found(message="合同负责员工不存在")

    new_eff = (
        body.effective_from if "effective_from" in body.model_fields_set else row.effective_from
    )
    new_exp = body.expires_at if body.expires_at is not None else row.expires_at
    if new_eff is not None and new_exp < new_eff:
        raise APIError(ErrorCode.VALIDATION_ERROR, "合同到期日不能早于生效日", status_code=422)

    def work() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(OfficeContract).where(OfficeContract.id == contract_id))
        )
        if locked is None:
            raise not_found(message="行政合同不存在")
        before_snapshot: dict[str, Any] = {
            "id": str(locked.id),
            "title": locked.title,
            "counterparty": locked.counterparty,
            "effectiveFrom": (
                None if locked.effective_from is None else locked.effective_from.isoformat()
            ),
            "expiresAt": locked.expires_at.isoformat(),
            "contractAmountMinor": to_amount_minor(locked.contract_amount),
            "status": locked.status,
            "note": locked.note,
        }
        fields_set = body.model_fields_set
        if "contract_no" in fields_set:
            locked.contract_no = body.contract_no
        if body.title is not None:
            locked.title = body.title
        if body.counterparty is not None:
            locked.counterparty = body.counterparty
        if "effective_from" in fields_set:
            locked.effective_from = body.effective_from
        if body.expires_at is not None:
            locked.expires_at = body.expires_at
        if body.contract_amount is not None:
            locked.contract_amount = _decimal_from_minor(body.contract_amount.amount_minor)
            locked.currency = body.contract_amount.currency
        if "owner_employee_id" in fields_set:
            locked.owner_employee_id = body.owner_employee_id
        if body.status is not None:
            locked.status = body.status
        if body.note is not None:
            locked.note = body.note
        locked.version = int(locked.version) + 1
        locked.updated_at = datetime.now(UTC)
        locked.provenance_json = _provenance(principal, "OfficeContract.update", None)
        session.flush()
        after = _contract_dict(locked)
        return {
            **after,
            **action_audit(before=before_snapshot, after=after),
            "undo": {
                "action": "OfficeContract.revert_update",
                "payload": {
                    "permission": "contract:write",
                    "before": before_snapshot,
                },
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="contract:write",
            risk_tier=RiskTier.MEDIUM,
            action="OfficeContract.update",
            entity="OfficeContract",
            entity_id=row.id,
            payload=payload_data,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=work,
        ),
    )


# ---------------------------------------------------------------------------
# 2. 固定资产全周期与折旧 (OfficeAsset / OfficeDepreciationRun)
# ---------------------------------------------------------------------------

_ASSET_SORT = {
    "assetCode": OfficeAsset.asset_code,
    "name": OfficeAsset.name,
    "purchaseAmount": OfficeAsset.purchase_amount,
    "status": OfficeAsset.status,
    "createdAt": OfficeAsset.created_at,
}


def list_assets(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询固定资产列表。"""
    permission_service.require(principal, "asset:read")
    stmt = select(OfficeAsset)
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(OfficeAsset.id, q),
                OfficeAsset.asset_code.ilike(pattern),
                OfficeAsset.name.ilike(pattern),
                OfficeAsset.category.ilike(pattern),
                OfficeAsset.status.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _ASSET_SORT,
        default_order=(OfficeAsset.created_at.desc(), OfficeAsset.id.asc()),
        tie_breaker=OfficeAsset.id,
    )
    total_val = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_val is None else int(total_val)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [_asset_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_asset(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    asset_id_raw: str,
) -> dict[str, Any]:
    """查询固定资产详情。"""
    permission_service.require(principal, "asset:read")
    asset_id = _parse_uuid(asset_id_raw, message="固定资产不存在")
    row = session.get(OfficeAsset, asset_id)
    if row is None:
        raise not_found(message="固定资产不存在")
    return _asset_dict(row)


def _execute_asset_create(
    session: Session,
    principal: Principal,
    *,
    asset_id: UUID,
    body: AssetCreateBody,
) -> dict[str, Any]:
    if session.get(OfficeAsset, asset_id) is not None:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "固定资产已存在",
            details={"entityId": str(asset_id)},
            status_code=409,
        )
    dup_code = session.scalar(
        select(OfficeAsset.id).where(OfficeAsset.asset_code == body.asset_code)
    )
    if dup_code is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"资产编码 {body.asset_code} 已存在",
            details={"assetCode": body.asset_code},
            status_code=409,
        )
    purchase_dec = _decimal_from_minor(body.purchase_amount.amount_minor)
    currency = body.purchase_amount.currency
    if body.salvage_amount is not None:
        if body.salvage_amount.currency != currency:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, "残值币种必须与购置原值一致", status_code=422
            )
        if body.salvage_amount.amount_minor < 0:
            raise APIError(ErrorCode.VALIDATION_ERROR, "预计净残值不能为负数", status_code=422)
        if body.salvage_amount.amount_minor > body.purchase_amount.amount_minor:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, "预计净残值不能大于购置原值", status_code=422
            )
        salvage_dec = _decimal_from_minor(body.salvage_amount.amount_minor)
    else:
        salvage_dec = Decimal("0.0000")

    depreciable = purchase_dec - salvage_dec
    monthly_dep = (depreciable / Decimal(body.useful_life_months)).quantize(
        _MINOR_QUANTUM, rounding=ROUND_HALF_UP
    )
    approval_row = session.scalar(
        select(Approval)
        .where(
            Approval.target_type == "Asset",
            Approval.target_id == str(asset_id),
            Approval.state.in_(_APPROVED_STATES),
        )
        .order_by(Approval.requested_at.desc(), Approval.id.desc())
        .limit(1)
    )
    now = datetime.now(UTC)
    row = OfficeAsset(
        id=asset_id,
        asset_code=body.asset_code,
        name=body.name,
        category=body.category,
        currency=currency,
        purchase_amount=purchase_dec,
        salvage_amount=salvage_dec,
        accumulated_depreciation_amount=Decimal("0.0000"),
        monthly_depreciation_amount=monthly_dep,
        useful_life_months=body.useful_life_months,
        status="idle",
        holder_employee_id=None,
        checked_out_at=None,
        dispose_voucher_id=None,
        approval_id=None if approval_row is None else approval_row.id,
        version=1,
        created_by=_owner_id(principal),
        created_at=now,
        updated_at=now,
        provenance_json=_provenance(principal, "Asset.create", None),
    )
    session.add(row)
    session.flush()
    after = _asset_dict(row)
    return {**after, **action_audit(before=None, after=after)}


def create_asset(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: AssetCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新增固定资产（高风险 L2 审批生效后入账建卡）。"""
    permission_service.require(principal, "asset:create")
    _owner_id(principal)

    if body.salvage_amount is not None:
        if body.salvage_amount.currency != body.purchase_amount.currency:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, "残值币种必须与购置原值一致", status_code=422
            )
        if body.salvage_amount.amount_minor < 0:
            raise APIError(ErrorCode.VALIDATION_ERROR, "预计净残值不能为负数", status_code=422)
        if body.salvage_amount.amount_minor > body.purchase_amount.amount_minor:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, "预计净残值不能大于购置原值", status_code=422
            )

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Asset.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    dup_code = session.scalar(
        select(OfficeAsset.id).where(OfficeAsset.asset_code == body.asset_code)
    )
    if dup_code is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"资产编码 {body.asset_code} 已存在",
            details={"assetCode": body.asset_code},
            status_code=409,
        )

    asset_id = uuid4()
    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="asset:create",
            risk_tier=RiskTier.HIGH,
            action="Asset.create",
            entity="Asset",
            entity_id=asset_id,
            payload=payload_data,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_asset_create(
                session,
                principal,
                asset_id=asset_id,
                body=body,
            ),
        ),
    )


def asset_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定时的固定资产版本号读取（新建未落表返回 0）。"""
    row = session.get(OfficeAsset, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def apply_asset_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Asset.create。"""
    permission_service.require(principal, "asset:create")
    body = AssetCreateBody.model_validate(effect["payload"])
    return _execute_asset_create(
        session,
        principal,
        asset_id=UUID(str(effect["entityId"])),
        body=body,
    )


def checkout_asset(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    asset_id_raw: str,
    body: AssetCheckoutBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """固定资产领用（idle -> assigned，中风险支持 24h Asset.revert_checkout 撤销）。"""
    permission_service.require(principal, "asset:write")
    asset_id = _parse_uuid(asset_id_raw, message="固定资产不存在")
    row = session.get(OfficeAsset, asset_id)
    if row is None:
        raise not_found(message="固定资产不存在")
    if session.get(HrEmployee, body.holder_employee_id) is None:
        raise not_found(message="领用员工不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Asset.checkout",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "idle":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"资产当前状态 {row.status} 不允许领用",
            status_code=409,
        )

    def work() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(OfficeAsset).where(OfficeAsset.id == asset_id))
        )
        if locked is None:
            raise not_found(message="固定资产不存在")
        if locked.status != "idle":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"资产当前状态 {locked.status} 不允许领用",
                status_code=409,
            )
        prev_status = locked.status
        now = datetime.now(UTC)
        before = {
            "id": str(locked.id),
            "status": prev_status,
            "holderEmployeeId": None,
        }
        locked.status = "assigned"
        locked.holder_employee_id = body.holder_employee_id
        locked.checked_out_at = now
        locked.version = int(locked.version) + 1
        locked.updated_at = now
        locked.provenance_json = _provenance(
            principal, "Asset.checkout", {"note": body.note} if body.note else None
        )
        session.flush()
        after = _asset_dict(locked)
        return {
            **after,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "Asset.revert_checkout",
                "payload": {
                    "permission": "asset:write",
                    "previousStatus": prev_status,
                },
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="asset:write",
            risk_tier=RiskTier.MEDIUM,
            action="Asset.checkout",
            entity="Asset",
            entity_id=row.id,
            payload=payload_data,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=work,
        ),
    )


def return_asset(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    asset_id_raw: str,
    body: AssetReturnBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """固定资产归还（assigned -> idle，防重复归还，中风险支持 24h Asset.revert_return 撤销）。"""
    permission_service.require(principal, "asset:write")
    asset_id = _parse_uuid(asset_id_raw, message="固定资产不存在")
    row = session.get(OfficeAsset, asset_id)
    if row is None:
        raise not_found(message="固定资产不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Asset.return",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "assigned" or row.holder_employee_id is None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"资产当前状态 {row.status} 不允许归还（防重复归还）",
            status_code=409,
        )

    def work() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(session, select(OfficeAsset).where(OfficeAsset.id == asset_id))
        )
        if locked is None:
            raise not_found(message="固定资产不存在")
        if locked.status != "assigned" or locked.holder_employee_id is None:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"资产当前状态 {locked.status} 不允许归还（防重复归还）",
                status_code=409,
            )
        prev_holder_id = locked.holder_employee_id
        prev_checked_out_at = locked.checked_out_at
        before = {
            "id": str(locked.id),
            "status": locked.status,
            "holderEmployeeId": str(prev_holder_id),
        }
        locked.status = "idle"
        locked.holder_employee_id = None
        locked.checked_out_at = None
        locked.version = int(locked.version) + 1
        locked.updated_at = datetime.now(UTC)
        locked.provenance_json = _provenance(
            principal, "Asset.return", {"note": body.note} if body.note else None
        )
        session.flush()
        after = _asset_dict(locked)
        return {
            **after,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "Asset.revert_return",
                "payload": {
                    "permission": "asset:write",
                    "previousHolderEmployeeId": str(prev_holder_id),
                    "previousCheckedOutAt": (
                        None if prev_checked_out_at is None else prev_checked_out_at.isoformat()
                    ),
                },
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="asset:write",
            risk_tier=RiskTier.MEDIUM,
            action="Asset.return",
            entity="Asset",
            entity_id=row.id,
            payload=payload_data,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=work,
        ),
    )


def _compute_depreciation_plan(
    session: Session,
    *,
    currency: str,
) -> tuple[list[tuple[OfficeAsset, Decimal]], Decimal]:
    assets = list(
        session.scalars(
            select(OfficeAsset)
            .where(OfficeAsset.status != "disposed", OfficeAsset.currency == currency)
            .order_by(OfficeAsset.asset_code.asc(), OfficeAsset.id.asc())
        )
    )
    items: list[tuple[OfficeAsset, Decimal]] = []
    total_dep = Decimal("0.0000")
    for asset in assets:
        depreciable = max(Decimal("0.0000"), asset.purchase_amount - asset.salvage_amount)
        remaining = depreciable - asset.accumulated_depreciation_amount
        if remaining <= Decimal("0"):
            continue
        if asset.monthly_depreciation_amount > Decimal("0"):
            base_month = asset.monthly_depreciation_amount
        else:
            base_month = (depreciable / Decimal(asset.useful_life_months)).quantize(
                _MINOR_QUANTUM, rounding=ROUND_HALF_UP
            )
        dep_amount = min(remaining, base_month).quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)
        if dep_amount <= Decimal("0"):
            continue
        items.append((asset, dep_amount))
        total_dep += dep_amount
    return items, total_dep


def _execute_depreciation_run_create(
    session: Session,
    principal: Principal,
    *,
    run_id: UUID,
    body: DepreciationRunCreateBody,
) -> dict[str, Any]:
    if session.get(OfficeDepreciationRun, run_id) is not None:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "折旧运行已存在",
            details={"entityId": str(run_id)},
            status_code=409,
        )
    _check_period_open(session, body.period)
    dup = session.scalar(
        select(OfficeDepreciationRun.id).where(
            OfficeDepreciationRun.period == body.period,
            OfficeDepreciationRun.currency == body.currency,
        )
    )
    if dup is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"期间 {body.period} ({body.currency}) 已计提折旧",
            details={"period": body.period, "currency": body.currency},
            status_code=409,
        )

    items, total_dep = _compute_depreciation_plan(session, currency=body.currency)
    if not items or total_dep <= Decimal("0"):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"期间 {body.period} ({body.currency}) 无可计提折旧的资产",
            details={"rule": "DEPRECIATION_NO_ASSETS", "period": body.period},
            status_code=422,
        )

    now = datetime.now(UTC)
    details_rows: list[dict[str, Any]] = []
    for asset, dep_amount in items:
        asset.accumulated_depreciation_amount = (
            asset.accumulated_depreciation_amount + dep_amount
        ).quantize(_MINOR_QUANTUM, rounding=ROUND_HALF_UP)
        asset.version = int(asset.version) + 1
        asset.updated_at = now
        details_rows.append(
            {
                "assetId": str(asset.id),
                "assetCode": asset.asset_code,
                "name": asset.name,
                "depreciationAmount": _money_dict(dep_amount, body.currency),
                "accumulatedDepreciationAmount": _money_dict(
                    asset.accumulated_depreciation_amount, body.currency
                ),
            }
        )

    voucher_lines = (
        VoucherLineDraft(
            line_no=1,
            account_key="admin_depreciation",
            account_code="6602.01",
            account_name="管理费用-折旧费",
            debit=total_dep,
            credit=Decimal("0"),
            summary=f"{body.period} 固定资产月度折旧 {run_id}"[:200],
            source_ref=str(run_id),
        ),
        VoucherLineDraft(
            line_no=2,
            account_key="accumulated_depreciation",
            account_code="1602",
            account_name="累计折旧",
            debit=Decimal("0"),
            credit=total_dep,
            summary=f"{body.period} 固定资产累计折旧 {run_id}"[:200],
            source_ref=str(run_id),
        ),
    )
    voucher = create_balanced_voucher_draft(
        session,
        store_id=None,
        period=body.period,
        source_type="depreciation_run",
        source_id=str(run_id),
        currency=body.currency,
        origin="agent" if principal.is_agent else "human",
        created_by=str(_owner_id(principal)),
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=voucher_lines,
        allow_closed_period=False,
        provenance_json=_provenance(
            principal,
            "DepreciationRun.create",
            {"period": body.period, "assetCount": len(items)},
        ),
    )

    row = OfficeDepreciationRun(
        id=run_id,
        period=body.period,
        currency=body.currency,
        asset_count=len(items),
        depreciation_amount=total_dep,
        voucher_id=voucher.id,
        status="drafted",
        details_json=details_rows,
        version=1,
        created_by=_owner_id(principal),
        created_at=now,
        updated_at=now,
        provenance_json=_provenance(principal, "DepreciationRun.create", None),
    )
    session.add(row)
    session.flush()
    after = _depreciation_run_dict(row)
    return {**after, **action_audit(before=None, after=after)}


def create_depreciation_run(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: DepreciationRunCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """月度折旧计提运行（高风险 L2 审批后累计折旧并生成借贷平衡折旧凭证草稿）。"""
    permission_service.require(principal, "journal_entry:create")
    _owner_id(principal)

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="DepreciationRun.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    _check_period_open(session, body.period)
    dup = session.scalar(
        select(OfficeDepreciationRun.id).where(
            OfficeDepreciationRun.period == body.period,
            OfficeDepreciationRun.currency == body.currency,
        )
    )
    if dup is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"期间 {body.period} ({body.currency}) 已计提折旧",
            details={"period": body.period, "currency": body.currency},
            status_code=409,
        )

    items, total_dep = _compute_depreciation_plan(session, currency=body.currency)
    if not items or total_dep <= Decimal("0"):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            f"期间 {body.period} ({body.currency}) 无可计提折旧的资产",
            details={"rule": "DEPRECIATION_NO_ASSETS", "period": body.period},
            status_code=422,
        )

    run_id = uuid4()
    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="journal_entry:create",
            risk_tier=RiskTier.HIGH,
            action="DepreciationRun.create",
            entity="DepreciationRun",
            entity_id=run_id,
            payload=payload_data,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_depreciation_run_create(
                session,
                principal,
                run_id=run_id,
                body=body,
            ),
        ),
    )


def depreciation_run_version(session: Session, entity_id: str) -> int:
    """高风险审批绑定时的折旧运行版本号读取（新建未落表返回 0）。"""
    row = session.get(OfficeDepreciationRun, UUID(entity_id))
    if row is None:
        return 0
    return int(row.version)


def apply_depreciation_run_create(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 DepreciationRun.create。"""
    permission_service.require(principal, "journal_entry:create")
    body = DepreciationRunCreateBody.model_validate(effect["payload"])
    return _execute_depreciation_run_create(
        session,
        principal,
        run_id=UUID(str(effect["entityId"])),
        body=body,
    )


def _execute_asset_dispose(
    session: Session,
    principal: Principal,
    *,
    asset_id: UUID,
    body: AssetDisposeBody,
) -> dict[str, Any]:
    locked = session.scalar(
        lock_for_update(session, select(OfficeAsset).where(OfficeAsset.id == asset_id))
    )
    if locked is None:
        raise not_found(message="固定资产不存在")
    if locked.status != "idle":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"仅空闲未领用资产可处置，当前状态为 {locked.status}",
            status_code=409,
        )
    now = datetime.now(UTC)
    period = now.astimezone(_SHANGHAI_TZ).strftime("%Y-%m") if body.period is None else body.period
    _check_period_open(session, period)

    disposal_dec = Decimal("0.0000")
    if body.disposal_amount is not None:
        if body.disposal_amount.currency != locked.currency:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, "处置金额币种必须与资产一致", status_code=422
            )
        if body.disposal_amount.amount_minor < 0:
            raise APIError(ErrorCode.VALIDATION_ERROR, "处置金额不能为负数", status_code=422)
        disposal_dec = _decimal_from_minor(body.disposal_amount.amount_minor)

    accum_dec = locked.accumulated_depreciation_amount
    net_book_dec = max(Decimal("0.0000"), locked.purchase_amount - accum_dec)
    credit_asset_dec = accum_dec + net_book_dec
    lines: list[VoucherLineDraft] = []
    line_no = 1
    if accum_dec > Decimal("0"):
        lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key="accumulated_depreciation",
                account_code="1602",
                account_name="累计折旧",
                debit=accum_dec,
                credit=Decimal("0"),
                summary=f"资产处置冲减折旧 {locked.asset_code}"[:200],
                source_ref=str(locked.id),
            )
        )
        line_no += 1
    if net_book_dec > Decimal("0"):
        lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key="asset_disposal",
                account_code="1606",
                account_name="固定资产清理",
                debit=net_book_dec,
                credit=Decimal("0"),
                summary=f"资产处置转入清理 {locked.asset_code}"[:200],
                source_ref=str(locked.id),
            )
        )
        line_no += 1
    lines.append(
        VoucherLineDraft(
            line_no=line_no,
            account_key="fixed_asset",
            account_code="1601",
            account_name="固定资产",
            debit=Decimal("0"),
            credit=credit_asset_dec,
            summary=f"资产处置核销原值 {locked.asset_code}"[:200],
            source_ref=str(locked.id),
        )
    )
    line_no += 1
    if disposal_dec > Decimal("0"):
        lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key="bank_deposit",
                account_code="1002",
                account_name="银行存款",
                debit=disposal_dec,
                credit=Decimal("0"),
                summary=f"资产处置收款 {locked.asset_code}"[:200],
                source_ref=str(locked.id),
            )
        )
        line_no += 1
        lines.append(
            VoucherLineDraft(
                line_no=line_no,
                account_key="asset_disposal",
                account_code="1606",
                account_name="固定资产清理",
                debit=Decimal("0"),
                credit=disposal_dec,
                summary=f"资产处置收入冲抵清理 {locked.asset_code}"[:200],
                source_ref=str(locked.id),
            )
        )

    voucher = create_balanced_voucher_draft(
        session,
        store_id=None,
        period=period,
        source_type="asset_dispose",
        source_id=str(locked.id),
        currency=locked.currency,
        origin="agent" if principal.is_agent else "human",
        created_by=str(_owner_id(principal)),
        on_behalf_of=principal.on_behalf_of,
        reverses_voucher_id=None,
        adjusts_voucher_id=None,
        lines=lines,
        allow_closed_period=False,
        provenance_json=_provenance(
            principal,
            "Asset.dispose",
            {"assetCode": locked.asset_code, "reason": body.reason},
        ),
    )

    before = _asset_dict(locked)
    locked.status = "disposed"
    locked.dispose_voucher_id = voucher.id
    locked.version = int(locked.version) + 1
    locked.updated_at = now
    locked.provenance_json = _provenance(
        principal,
        "Asset.dispose",
        {"disposeVoucherId": str(voucher.id), "reason": body.reason},
    )
    session.flush()
    after = _asset_dict(locked)
    return {**after, **action_audit(before=before, after=after)}


def dispose_asset(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    asset_id_raw: str,
    body: AssetDisposeBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """固定资产处置（高风险 L2 审批生效后置 disposed 并生成平衡处置凭证草稿）。"""
    permission_service.require(principal, "asset:submit")
    _owner_id(principal)
    asset_id = _parse_uuid(asset_id_raw, message="固定资产不存在")
    row = session.get(OfficeAsset, asset_id)
    if row is None:
        raise not_found(message="固定资产不存在")

    if body.disposal_amount is not None:
        if body.disposal_amount.currency != row.currency:
            raise APIError(
                ErrorCode.VALIDATION_ERROR, "处置金额币种必须与资产一致", status_code=422
            )
        if body.disposal_amount.amount_minor < 0:
            raise APIError(ErrorCode.VALIDATION_ERROR, "处置金额不能为负数", status_code=422)

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Asset.dispose",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "idle":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"仅空闲未领用资产可处置，当前状态为 {row.status}",
            status_code=409,
        )
    period = (
        datetime.now(UTC).astimezone(_SHANGHAI_TZ).strftime("%Y-%m")
        if body.period is None
        else body.period
    )
    _check_period_open(session, period)

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="asset:submit",
            risk_tier=RiskTier.HIGH,
            action="Asset.dispose",
            entity="Asset",
            entity_id=row.id,
            payload=payload_data,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=lambda: _execute_asset_dispose(
                session,
                principal,
                asset_id=row.id,
                body=body,
            ),
        ),
    )


def apply_asset_dispose(
    session: Session,
    principal: Principal,
    permission_service: PermissionService,
    effect: dict[str, Any],
) -> dict[str, Any]:
    """高风险审批通过后执行 Asset.dispose。"""
    permission_service.require(principal, "asset:submit")
    body = AssetDisposeBody.model_validate(effect["payload"])
    return _execute_asset_dispose(
        session,
        principal,
        asset_id=UUID(str(effect["entityId"])),
        body=body,
    )


# ---------------------------------------------------------------------------
# 3. 公告 (OfficeAnnouncement)
# ---------------------------------------------------------------------------

_ANNOUNCEMENT_SORT = {
    "createdAt": OfficeAnnouncement.created_at,
    "publishedAt": OfficeAnnouncement.published_at,
    "title": OfficeAnnouncement.title,
    "status": OfficeAnnouncement.status,
}


def list_announcements(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询行政公告列表。"""
    permission_service.require(principal, "notification:read")
    stmt = select(OfficeAnnouncement)
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(OfficeAnnouncement.id, q),
                OfficeAnnouncement.title.ilike(pattern),
                OfficeAnnouncement.content.ilike(pattern),
                OfficeAnnouncement.audience.ilike(pattern),
                OfficeAnnouncement.status.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _ANNOUNCEMENT_SORT,
        default_order=(OfficeAnnouncement.created_at.desc(), OfficeAnnouncement.id.asc()),
        tie_breaker=OfficeAnnouncement.id,
    )
    total_val = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_val is None else int(total_val)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [_announcement_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_announcement(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: AnnouncementCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建公告草稿（中风险，支持 24h Announcement.cancel_draft 撤销）。"""
    permission_service.require(principal, "notification:write")
    owner_id = _owner_id(principal)

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Announcement.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    announcement_id = uuid4()

    def work() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = OfficeAnnouncement(
            id=announcement_id,
            title=body.title,
            content=body.content,
            audience=body.audience,
            status="draft",
            published_by=None,
            published_at=None,
            version=1,
            created_by=owner_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "Announcement.create", None),
        )
        session.add(row)
        session.flush()
        after = _announcement_dict(row)
        return {
            **after,
            **action_audit(before={"exists": False, "id": str(row.id)}, after=after),
            "undo": {
                "action": "Announcement.cancel_draft",
                "payload": {"permission": "notification:write"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:write",
            risk_tier=RiskTier.MEDIUM,
            action="Announcement.create",
            entity="Announcement",
            entity_id=announcement_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=work,
        ),
    )


def publish_announcement(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    announcement_id_raw: str,
    body: AnnouncementPublishBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """发布公告（critical 仅真人）。"""
    permission_service.require(principal, "notification:write")
    if principal.is_agent:
        raise APIError(ErrorCode.AI_AUTONOMY_CAPPED, "智能体不能执行高危动作", status_code=403)
    actor_id = _owner_id(principal)
    announcement_id = _parse_uuid(announcement_id_raw, message="公告不存在")
    row = session.get(OfficeAnnouncement, announcement_id)
    if row is None:
        raise not_found(message="公告不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Announcement.publish",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            f"仅草稿公告可发布，当前状态为 {row.status}",
            status_code=409,
        )

    def work() -> dict[str, Any]:
        locked = session.scalar(
            lock_for_update(
                session, select(OfficeAnnouncement).where(OfficeAnnouncement.id == announcement_id)
            )
        )
        if locked is None:
            raise not_found(message="公告不存在")
        if locked.status != "draft":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                f"仅草稿公告可发布，当前状态为 {locked.status}",
                status_code=409,
            )
        before = _announcement_dict(locked)
        now = datetime.now(UTC)
        locked.status = "published"
        locked.published_by = actor_id
        locked.published_at = now
        locked.version = int(locked.version) + 1
        locked.updated_at = now
        locked.provenance_json = _provenance(principal, "Announcement.publish", None)
        session.flush()
        after = _announcement_dict(locked)
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="notification:write",
            risk_tier=RiskTier.CRITICAL,
            action="Announcement.publish",
            entity="Announcement",
            entity_id=row.id,
            payload=payload_data,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=work,
        ),
    )


# ---------------------------------------------------------------------------
# 4. 办公用品与领用申请 (OfficeSupply / OfficeSupplyRequest)
# ---------------------------------------------------------------------------

_SUPPLY_SORT = {
    "code": OfficeSupply.code,
    "name": OfficeSupply.name,
    "onHandQty": OfficeSupply.on_hand_qty,
    "createdAt": OfficeSupply.created_at,
}


def list_supplies(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
) -> dict[str, Any]:
    """分页查询办公用品库存列表。"""
    permission_service.require(principal, "office_supply:read")
    stmt = select(OfficeSupply)
    if q:
        pattern = f"%{q}%"
        stmt = stmt.where(
            or_(
                uuid_text_match(OfficeSupply.id, q),
                OfficeSupply.code.ilike(pattern),
                OfficeSupply.name.ilike(pattern),
                OfficeSupply.unit.ilike(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _SUPPLY_SORT,
        default_order=(OfficeSupply.code.asc(), OfficeSupply.id.asc()),
        tie_breaker=OfficeSupply.id,
    )
    total_val = session.scalar(select(func.count()).select_from(stmt.subquery()))
    total = 0 if total_val is None else int(total_val)
    rows = list(
        session.scalars(stmt.order_by(*ordering).offset((page - 1) * page_size).limit(page_size))
    )
    return {
        "items": [_supply_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_supply_request(
    session: Session,
    *,
    principal: Principal,
    permission_service: PermissionService,
    body: SupplyRequestCreateBody,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提交办公用品领用申请并扣减库存(不允许负库存, 支持 24h cancel_draft 归还库存)."""
    permission_service.require(principal, "office_supply:create")
    owner_id = _owner_id(principal)
    supply = session.get(OfficeSupply, body.supply_id)
    if supply is None:
        raise not_found(message="办公用品不存在")

    payload_data = body.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="SupplyRequest.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if int(supply.on_hand_qty) < body.requested_qty:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            (
                f"办公用品 {supply.name} 库存不足: "
                f"当前 {supply.on_hand_qty} < 申请 {body.requested_qty}"
            ),
            details={
                "rule": "SUPPLY_INSUFFICIENT_STOCK",
                "onHandQty": int(supply.on_hand_qty),
                "requestedQty": body.requested_qty,
            },
            status_code=409,
        )

    req_id = uuid4()

    def work() -> dict[str, Any]:
        locked_supply = session.scalar(
            lock_for_update(session, select(OfficeSupply).where(OfficeSupply.id == body.supply_id))
        )
        if locked_supply is None:
            raise not_found(message="办公用品不存在")
        if int(locked_supply.on_hand_qty) < body.requested_qty:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                (
                    f"办公用品 {locked_supply.name} 库存不足: "
                    f"当前 {locked_supply.on_hand_qty} < 申请 {body.requested_qty}"
                ),
                details={
                    "rule": "SUPPLY_INSUFFICIENT_STOCK",
                    "onHandQty": int(locked_supply.on_hand_qty),
                    "requestedQty": body.requested_qty,
                },
                status_code=409,
            )
        now = datetime.now(UTC)
        locked_supply.on_hand_qty = int(locked_supply.on_hand_qty) - body.requested_qty
        locked_supply.version = int(locked_supply.version) + 1
        locked_supply.updated_at = now

        req_row = OfficeSupplyRequest(
            id=req_id,
            supply_id=locked_supply.id,
            requester_user_id=owner_id,
            requested_qty=body.requested_qty,
            reason=body.reason,
            status="pending",
            version=1,
            created_by=owner_id,
            created_at=now,
            updated_at=now,
            provenance_json=_provenance(principal, "SupplyRequest.create", None),
        )
        session.add(req_row)
        session.flush()
        after = _supply_request_dict(req_row, locked_supply)
        return {
            **after,
            **action_audit(
                before={"exists": False, "id": str(req_row.id), "supplyId": str(locked_supply.id)},
                after=after,
            ),
            "undo": {
                "action": "SupplyRequest.cancel_draft",
                "payload": {"permission": "office_supply:create"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="office_supply:create",
            risk_tier=RiskTier.MEDIUM,
            action="SupplyRequest.create",
            entity="SupplyRequest",
            entity_id=req_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=work,
        ),
    )


register_effect("Asset.create", apply_asset_create, asset_version)
register_effect("DepreciationRun.create", apply_depreciation_run_create, depreciation_run_version)
register_effect("Asset.dispose", apply_asset_dispose, asset_version)
