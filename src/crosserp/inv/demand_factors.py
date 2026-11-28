"""需求因子领域服务与请求校验模型。"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import String, and_, exists, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import DemandFactor, EntityVersion, Sku, Store, Warehouse
from crosserp.iam.scope import (
    AllStores,
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_store_scope,
    store_contains,
    warehouse_contains,
)
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_SCOPE_PATTERN = re.compile(r"^(sku|warehouse|store):(.+)$")
_P2_DECIMAL_PATTERN = re.compile(r"^-?[0-9]+(?:\.[0-9]{1,8})?$")
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SORT_COLUMNS: dict[str, Any] = {
    "id": DemandFactor.id,
    "scope": DemandFactor.scope,
    "multiplier": DemandFactor.multiplier,
    "validFrom": DemandFactor.valid_from,
    "validTo": DemandFactor.valid_to,
    "status": DemandFactor.status,
    "version": DemandFactor.version,
    "createdAt": DemandFactor.created_at,
    "updatedAt": DemandFactor.updated_at,
}


class DemandFactorCreateInput(CamelModel):
    """提议需求因子请求模型 (对应 OpenAPI DemandFactorCreateInput)."""

    scope: StrictStr = Field(min_length=1, max_length=80)
    multiplier: StrictStr = Field(min_length=1, max_length=32)
    valid_from: date = Field(alias="validFrom")
    valid_to: date = Field(alias="validTo")

    @field_validator("scope")
    @classmethod
    def validate_scope(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("scope 格式无效, 不得包含首尾空白")
        match = _SCOPE_PATTERN.fullmatch(value)
        if match is None:
            raise ValueError("scope 必须匹配 sku:、warehouse: 或 store: 加目标标识")
        target = match.group(2)
        if not target.strip() or target != target.strip() or len(target) > 64:
            raise ValueError("scope 目标标识无效")
        return value

    @field_validator("multiplier")
    @classmethod
    def validate_multiplier(cls, value: str) -> str:
        if not _P2_DECIMAL_PATTERN.fullmatch(value):
            raise ValueError("multiplier 必须是最多 8 位小数的十进制字符串")
        parsed = Decimal(value)
        if not parsed.is_finite() or parsed <= 0:
            raise ValueError("multiplier 必须大于 0")
        return value

    @field_validator("valid_from", "valid_to", mode="before")
    @classmethod
    def validate_calendar_date(cls, value: Any) -> Any:
        if isinstance(value, (bool, int, float, datetime)):
            raise ValueError("日期必须是有效的日历日")
        if type(value) is str and not _DATE_PATTERN.fullmatch(value):
            raise ValueError("日期必须是 YYYY-MM-DD 格式的日历日")
        return value


class DemandFactorApproveInput(CamelModel):
    """批准需求因子请求模型 (对应 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_demand_scopes(
    principal: Principal, permission_service: PermissionService
) -> tuple[StoreScope, WarehouseScope]:
    """统一读取店铺与仓库范围, 命中未实现维度立即抛出 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    s_scope = permission_service.store_scope(principal, "DemandFactor")
    w_scope = permission_service.warehouse_scope(principal, "DemandFactor")
    return s_scope, w_scope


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


def demand_factor_dict(row: DemandFactor) -> dict[str, Any]:
    """序列化需求因子记录为 camelCase 字典, approvedBy/approvedAt 非空时返回."""
    record: dict[str, Any] = {
        "id": str(row.id),
        "version": int(row.version),
        "scope": row.scope,
        "multiplier": row.multiplier,
        "validFrom": row.valid_from.isoformat(),
        "validTo": row.valid_to.isoformat(),
        "status": row.status,
        "proposedBy": str(row.proposed_by),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }
    if row.approved_by is not None:
        record["approvedBy"] = str(row.approved_by)
    if row.approved_at is not None:
        record["approvedAt"] = row.approved_at.astimezone(UTC).isoformat()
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
            EntityVersion.entity_type == "DemandFactor",
            EntityVersion.entity_id == str(entity_id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="DemandFactor",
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
                action_id="DemandFactor.create",
                before_json=None,
                after_json=after_json,
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (DemandFactor.created_at.desc(), DemandFactor.id.desc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        DemandFactor.id.desc() if descending else DemandFactor.id.asc(),
    )


def require_demand_factor_scope(
    session: Session,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
    row: DemandFactor,
    *,
    for_read: bool,
) -> None:
    """校验需求因子在调用人店铺/仓库范围内的可见或可写权限."""
    if row.scope_kind == "warehouse":
        target_uuid = _parse_uuid(row.scope_target, message="需求因子不存在")
        if warehouse_contains(w_scope, target_uuid):
            return
        if for_read:
            raise not_found(message="需求因子不存在")
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)

    if row.scope_kind == "store":
        target_uuid = _parse_uuid(row.scope_target, message="需求因子不存在")
        if store_contains(s_scope, target_uuid):
            return
        if for_read:
            raise not_found(message="需求因子不存在")
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    if row.scope_kind == "sku":
        if isinstance(s_scope, AllStores):
            return
        sku_store_ids = list(
            session.scalars(select(Sku.store_id).where(Sku.internal_sku == row.scope_target))
        )
        if any(
            store_id is not None and store_contains(s_scope, store_id) for store_id in sku_store_ids
        ):
            return
        if for_read:
            raise not_found(message="需求因子不存在")
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    raise APIError(ErrorCode.VALIDATION_FAILED, "需求因子 scope 类型无效", status_code=422)


def _resolve_and_check_create_scope(
    session: Session,
    *,
    raw_scope: str,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> tuple[str, str, str]:
    match = _SCOPE_PATTERN.fullmatch(raw_scope)
    if match is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "scope 格式无效", status_code=422)
    scope_kind = match.group(1)
    target = match.group(2)

    if scope_kind == "warehouse":
        wh_id = _parse_uuid(target, message="仓库不存在")
        warehouse = session.get(Warehouse, wh_id)
        if warehouse is None:
            raise not_found(message="仓库不存在")
        if wh_id == TRANSIT_WAREHOUSE_ID or warehouse.kind == "transit":
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "不得为在途仓创建需求因子",
                details={"rule": "KIND_TRANSIT_FORBIDDEN"},
                status_code=422,
            )
        if not warehouse_contains(w_scope, warehouse.id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
        canonical_target = str(warehouse.id)
        return f"warehouse:{canonical_target}", "warehouse", canonical_target

    if scope_kind == "store":
        store_id = _parse_uuid(target, message="店铺不存在")
        store = session.get(Store, store_id)
        if store is None:
            raise not_found(message="店铺不存在")
        if not store_contains(s_scope, store.id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
        canonical_target = str(store.id)
        return f"store:{canonical_target}", "store", canonical_target

    sku_rows = list(
        session.scalars(select(Sku).where(Sku.internal_sku == target).order_by(Sku.id.asc()))
    )
    if not sku_rows:
        try:
            sku_uuid = UUID(target)
        except ValueError:
            sku_uuid = None
        if sku_uuid is not None:
            sku_by_id = session.get(Sku, sku_uuid)
            if sku_by_id is not None:
                sku_rows = [sku_by_id]
    if not sku_rows:
        raise not_found(message="SKU 不存在")

    if isinstance(s_scope, AllStores):
        pass
    elif len(s_scope) == 0 or not any(
        sku_row.store_id is not None and store_contains(s_scope, sku_row.store_id)
        for sku_row in sku_rows
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)

    canonical_target = sku_rows[0].internal_sku
    if len(canonical_target) > 64:
        raise APIError(
            ErrorCode.VALIDATION_FAILED, "internalSku 长度超出 64 字符限制", status_code=422
        )
    return f"sku:{canonical_target}", "sku", canonical_target


def list_demand_factors(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """按调用人店铺与仓库范围分页查询需求因子列表."""
    permission_service.require(principal, "material_request:read")
    s_scope, w_scope = _check_demand_scopes(principal, permission_service)
    ordering = _resolve_ordering(sort)

    empty_store = not isinstance(s_scope, AllStores) and len(s_scope) == 0
    empty_warehouse = not isinstance(w_scope, AllWarehouses) and len(w_scope) == 0
    if empty_store and empty_warehouse:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}

    scope_clauses: list[Any] = []
    if isinstance(w_scope, AllWarehouses):
        scope_clauses.append(DemandFactor.scope_kind == "warehouse")
    elif len(w_scope) > 0:
        wh_targets = [str(wh_id) for wh_id in w_scope]
        scope_clauses.append(
            and_(
                DemandFactor.scope_kind == "warehouse",
                DemandFactor.scope_target.in_(wh_targets),
            )
        )

    if isinstance(s_scope, AllStores):
        scope_clauses.append(DemandFactor.scope_kind == "store")
        scope_clauses.append(DemandFactor.scope_kind == "sku")
    elif len(s_scope) > 0:
        store_targets = [str(store_id) for store_id in s_scope]
        scope_clauses.append(
            and_(
                DemandFactor.scope_kind == "store",
                DemandFactor.scope_target.in_(store_targets),
            )
        )
        scoped_sku_exists = exists(
            apply_store_scope(
                select(Sku.id).where(Sku.internal_sku == DemandFactor.scope_target),
                Sku.store_id,
                s_scope,
            )
        )
        scope_clauses.append(and_(DemandFactor.scope_kind == "sku", scoped_sku_exists))

    if not scope_clauses:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}

    statement = select(DemandFactor).where(
        or_(*scope_clauses) if len(scope_clauses) > 1 else scope_clauses[0]
    )
    if q:
        needle = f"%{q.strip().casefold()}%"
        statement = statement.where(
            or_(
                func.lower(DemandFactor.scope).like(needle),
                func.lower(DemandFactor.scope_kind).like(needle),
                func.lower(DemandFactor.scope_target).like(needle),
                func.lower(DemandFactor.status).like(needle),
                func.lower(DemandFactor.multiplier).like(needle),
                func.lower(sa_cast(DemandFactor.__table__.c.id, String(36))).like(needle),
            )
        )

    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [demand_factor_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_demand_factor(
    session: Session,
    principal: Principal,
    payload: DemandFactorCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """提议需求因子 (medium 风险, 初始状态 draft, 支持 24h 撤销删除)."""
    permission_service.require(principal, "material_request:write")
    s_scope, w_scope = _check_demand_scopes(principal, permission_service)

    canonical_scope, scope_kind, canonical_target = _resolve_and_check_create_scope(
        session,
        raw_scope=payload.scope,
        s_scope=s_scope,
        w_scope=w_scope,
    )
    if payload.valid_to < payload.valid_from:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "需求因子结束日期不能早于开始日期",
            status_code=422,
        )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="DemandFactor.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    actor_user_id = principal.effective_user_id
    if actor_user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

    factor_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = DemandFactor(
            id=factor_id,
            scope=canonical_scope,
            scope_kind=scope_kind,
            scope_target=canonical_target,
            multiplier=payload.multiplier,
            valid_from=payload.valid_from,
            valid_to=payload.valid_to,
            status="draft",
            proposed_by=actor_user_id,
            approved_by=None,
            approved_at=None,
            provenance_json=_provenance(principal, "DemandFactor.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        detail = demand_factor_dict(row)
        return {
            **detail,
            **action_audit(before={}, after=detail),
            "undo": {
                "action": "DemandFactor.cancel_draft",
                "payload": {"permission": "material_request:write"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="material_request:write",
            risk_tier=RiskTier.MEDIUM,
            action="DemandFactor.create",
            entity="DemandFactor",
            entity_id=factor_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def approve_demand_factor(
    session: Session,
    principal: Principal,
    factor_id_raw: str,
    payload: DemandFactorApproveInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """批准需求因子 (critical 风险, 仅真人可执行且禁止提议人自批)."""
    permission_service.require(principal, "material_request:approve")
    s_scope, w_scope = _check_demand_scopes(principal, permission_service)

    factor_id = _parse_uuid(factor_id_raw, message="需求因子不存在")
    stmt = select(DemandFactor).where(DemandFactor.id == factor_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="需求因子不存在")
    require_demand_factor_scope(session, s_scope, w_scope, row, for_read=False)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="DemandFactor.approve",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    _ensure_baseline_entity_version(
        session,
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        after_json=demand_factor_dict(row),
    )

    if not principal.is_agent:
        if row.status != "draft":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅草稿状态的需求因子可批准",
                status_code=409,
            )
        if payload.expected_version is not None and row.version != payload.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
            )
        if row.proposed_by == principal.effective_user_id:
            raise APIError(
                ErrorCode.SELF_APPROVAL_FORBIDDEN,
                "提议人不能批准自己的需求因子",
                status_code=403,
            )

    def business_action() -> dict[str, Any]:
        lock_stmt = select(DemandFactor).where(DemandFactor.id == factor_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            lock_stmt = lock_stmt.with_for_update()
        locked = session.scalar(lock_stmt)
        if locked is None:
            raise not_found(message="需求因子不存在")
        if locked.status != "draft":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅草稿状态的需求因子可批准",
                status_code=409,
            )
        if payload.expected_version is not None and locked.version != payload.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": payload.expected_version,
                    "actualVersion": locked.version,
                },
            )
        approver_id = principal.effective_user_id
        if approver_id is None:
            raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
        if locked.proposed_by == approver_id:
            raise APIError(
                ErrorCode.SELF_APPROVAL_FORBIDDEN,
                "提议人不能批准自己的需求因子",
                status_code=403,
            )

        before = demand_factor_dict(locked)
        now = datetime.now(UTC)
        locked.status = "approved"
        locked.approved_by = approver_id
        locked.approved_at = now
        locked.version += 1
        locked.updated_at = now
        session.flush()
        after = demand_factor_dict(locked)
        return {**after, **action_audit(before=before, after=after)}

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="material_request:approve",
            risk_tier=RiskTier.CRITICAL,
            action="DemandFactor.approve",
            entity="DemandFactor",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


__all__ = [
    "DemandFactorApproveInput",
    "DemandFactorCreateInput",
    "approve_demand_factor",
    "create_demand_factor",
    "demand_factor_dict",
    "list_demand_factors",
    "require_demand_factor_scope",
]
