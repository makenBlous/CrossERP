"""承运商与运价卡主数据领域服务与请求模型。"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import ActionExecution, Carrier, EntityVersion, RateCard
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import (
    caller_scope,
    current_http_scope,
    find_action_replay,
    scope_hash,
)
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

CARRIER_STATUSES = frozenset({"active", "inactive"})
RATE_CARD_CHARGE_BASES = frozenset({"chargeable_weight", "actual_weight", "volume", "qty"})
_UNIT_PRICE_PATTERN = re.compile(r"^\d+(?:\.\d{1,8})?$")


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional_non_empty(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_non_empty(value, field_name)


class CarrierCreateInput(CamelModel):
    """新建承运商请求模型 (对应 OpenAPI CarrierCreateInput)."""

    name: StrictStr = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _strip_non_empty(value, "name")


class CarrierUpdateInput(CamelModel):
    """修改承运商请求模型 (对应 OpenAPI CarrierUpdateInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    name: StrictStr = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _strip_non_empty(value, "name")


class CarrierStatusVersionItem(CamelModel):
    """批量改状态的逐条乐观锁版本条目。"""

    id: StrictStr = Field(min_length=1, max_length=64)
    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)


class CarrierStatusInput(CamelModel):
    """批量启用或停用承运商请求模型 (对应 OpenAPI CarrierStatusInput)."""

    ids: list[StrictStr] = Field(min_length=1, max_length=200)
    status: Literal["active", "inactive"]
    versions: list[CarrierStatusVersionItem] = Field(min_length=1, max_length=200)


class RateBandInput(CamelModel):
    """运价卡价格带输入模型 (对应 OpenAPI RateCardCreateInput.bands[])."""

    min_inclusive: StrictInt = Field(alias="minInclusive", ge=0)
    max_exclusive: StrictInt | None = Field(default=None, alias="maxExclusive", ge=0)
    unit_price: StrictStr = Field(alias="unitPrice")


class RateCardCreateInput(CamelModel):
    """新建运价卡请求模型 (对应 OpenAPI RateCardCreateInput)."""

    carrier_id: StrictStr = Field(alias="carrierId", min_length=1, max_length=64)
    charge_basis: Literal["chargeable_weight", "actual_weight", "volume", "qty"] = Field(
        alias="chargeBasis"
    )
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")
    zone: StrictStr = Field(min_length=1, max_length=64)
    bands: list[RateBandInput] = Field(min_length=1)

    @field_validator("zone")
    @classmethod
    def validate_zone(cls, value: str) -> str:
        return _strip_non_empty(value, "zone")


class RateCardUpdateInput(CamelModel):
    """修改运价卡请求模型 (对应 OpenAPI RateCardUpdateInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    charge_basis: Literal["chargeable_weight", "actual_weight", "volume", "qty"] | None = Field(
        default=None, alias="chargeBasis"
    )
    currency: StrictStr | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    zone: StrictStr | None = Field(default=None, min_length=1, max_length=64)
    bands: list[RateBandInput] | None = Field(default=None, min_length=1)

    @field_validator("zone")
    @classmethod
    def validate_zone(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "zone")


_CARRIER_SORT_COLUMNS: dict[str, Any] = {
    "id": Carrier.id,
    "name": Carrier.name,
    "status": Carrier.status,
    "createdAt": Carrier.created_at,
    "updatedAt": Carrier.updated_at,
}

_RATE_CARD_SORT_COLUMNS: dict[str, Any] = {
    "id": RateCard.id,
    "carrierId": RateCard.carrier_id,
    "chargeBasis": RateCard.charge_basis,
    "currency": RateCard.currency,
    "zone": RateCard.zone,
    "createdAt": RateCard.created_at,
    "updatedAt": RateCard.updated_at,
}


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_config_scopes(
    principal: Principal, permission_service: PermissionService, entity: str
) -> None:
    """触发店铺与仓库维度检查, 确保任一未实现维度立即返回 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    permission_service.store_scope(principal, entity)
    permission_service.warehouse_scope(principal, entity)


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _parse_carrier_id(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="承运商不存在") from exc


def _parse_rate_card_id(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="运价卡不存在") from exc


def _validate_bands(bands: list[RateBandInput]) -> None:
    """校验价格带区间严格递增、无重叠且单价为正十进制字符串 (最多 8 位小数)."""
    for index, band in enumerate(bands):
        if not _UNIT_PRICE_PATTERN.fullmatch(band.unit_price):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "unitPrice 必须是最多 8 位小数的正十进制字符串",
                details={"field": "bands", "index": index},
                status_code=422,
            )
        if Decimal(band.unit_price) <= 0:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "unitPrice 必须大于 0",
                details={"field": "bands", "index": index},
                status_code=422,
            )

        is_last = index == len(bands) - 1
        if not is_last:
            if band.max_exclusive is None:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "非末尾价格带必须提供 maxExclusive",
                    details={"field": "bands", "index": index},
                    status_code=422,
                )
            if band.min_inclusive >= band.max_exclusive:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "价格带必须满足 minInclusive < maxExclusive",
                    details={"field": "bands", "index": index},
                    status_code=422,
                )
            next_band = bands[index + 1]
            if band.max_exclusive > next_band.min_inclusive:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "相邻价格带不得重叠且必须按 minInclusive 升序排列",
                    details={"field": "bands", "index": index},
                    status_code=422,
                )
        elif band.max_exclusive is not None and band.max_exclusive <= band.min_inclusive:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "价格带必须满足 minInclusive < maxExclusive",
                details={"field": "bands", "index": index},
                status_code=422,
            )


def _serialize_bands(bands: list[RateBandInput]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for band in bands:
        item: dict[str, Any] = {
            "minInclusive": band.min_inclusive,
            "unitPrice": band.unit_price,
        }
        if band.max_exclusive is not None:
            item["maxExclusive"] = band.max_exclusive
        serialized.append(item)
    return serialized


def _resolve_ordering(
    sort: str | None,
    columns: dict[str, Any],
    default_ordering: tuple[Any, ...],
    tie_breaker: Any,
) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return default_ordering
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in columns:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = columns[key]
    return (
        column.desc() if descending else column.asc(),
        tie_breaker.desc() if descending else tie_breaker.asc(),
    )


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


def carrier_dict(row: Carrier) -> dict[str, Any]:
    """序列化承运商实体为 camelCase 字典。"""
    return {
        "id": str(row.id),
        "name": row.name,
        "status": row.status,
        "version": row.version,
        "provenance": dict(row.provenance_json),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def rate_card_dict(row: RateCard) -> dict[str, Any]:
    """序列化运价卡实体为 camelCase 字典。"""
    return {
        "id": str(row.id),
        "carrierId": str(row.carrier_id),
        "chargeBasis": row.charge_basis,
        "currency": row.currency,
        "zone": row.zone,
        "bands": [dict(item) for item in row.bands_json],
        "version": row.version,
        "provenance": dict(row.provenance_json),
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def list_carriers(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询承运商列表。"""
    permission_service.require(principal, "shipment:read")
    _check_config_scopes(principal, permission_service, "Carrier")
    statement = select(Carrier)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(or_(Carrier.name.like(pattern), Carrier.status.like(pattern)))
    ordering = _resolve_ordering(
        sort,
        _CARRIER_SORT_COLUMNS,
        (Carrier.name.asc(), Carrier.id.asc()),
        Carrier.id,
    )
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [carrier_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_carrier(
    session: Session,
    principal: Principal,
    payload: CarrierCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建承运商 (medium 风险, 24h 可逆停用)."""
    permission_service.require(principal, "shipment:create")
    _check_config_scopes(principal, permission_service, "Carrier")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Carrier.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    carrier_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = Carrier(
            id=carrier_id,
            name=payload.name,
            status="active",
            provenance_json=_provenance(principal, "Carrier.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        after = carrier_dict(row)
        return {
            **after,
            **action_audit(before={}, after=after),
            "undo": {
                "action": "Carrier.status",
                "payload": {"status": "inactive"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:create",
            risk_tier=RiskTier.MEDIUM,
            action="Carrier.create",
            entity="Carrier",
            entity_id=carrier_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def update_carrier(
    session: Session,
    principal: Principal,
    carrier_id_raw: str,
    payload: CarrierUpdateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """按乐观锁版本修改承运商名称。"""
    permission_service.require(principal, "shipment:write")
    _check_config_scopes(principal, permission_service, "Carrier")

    carrier_id = _parse_carrier_id(carrier_id_raw)
    stmt = select(Carrier).where(Carrier.id == carrier_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="承运商不存在")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Carrier.update",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
        )
    _ensure_baseline_entity_version(
        session,
        entity_type="Carrier",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="Carrier.create",
        after_json=carrier_dict(row),
    )

    def business_action() -> dict[str, Any]:
        before = carrier_dict(row)
        row.name = payload.name
        row.version += 1
        row.updated_at = datetime.now(UTC)
        session.flush()
        after = carrier_dict(row)
        return {
            **after,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:write",
            risk_tier=RiskTier.MEDIUM,
            action="Carrier.update",
            entity="Carrier",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def batch_status_carriers(
    session: Session,
    principal: Principal,
    payload: CarrierStatusInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """在同一事务内批量启用/停用承运商。任一检验或版本冲突整批回滚。"""
    permission_service.require(principal, "shipment:write")
    _check_config_scopes(principal, permission_service, "Carrier")

    if payload.status not in CARRIER_STATUSES:
        raise APIError(ErrorCode.VALIDATION_FAILED, "承运商状态无效", status_code=422)

    id_set = set(payload.ids)
    version_id_set = {item.id for item in payload.versions}
    if (
        len(id_set) != len(payload.ids)
        or len(version_id_set) != len(payload.versions)
        or id_set != version_id_set
    ):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "ids 与 versions 必须一一对应且不能重复",
            status_code=422,
        )

    parsed_ids = [_parse_carrier_id(raw_id) for raw_id in payload.ids]
    expected_versions = {
        _parse_carrier_id(item.id): item.expected_version for item in payload.versions
    }

    stmt = select(Carrier).where(Carrier.id.in_(parsed_ids))
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    rows = list(session.scalars(stmt))
    rows_by_id = {row.id: row for row in rows}
    for carrier_id in parsed_ids:
        if carrier_id not in rows_by_id:
            raise not_found(message="承运商不存在")

    batch_payload = payload.model_dump(by_alias=True, mode="json")
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=batch_payload,
            action="Carrier.status",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    for carrier_id in parsed_ids:
        row = rows_by_id[carrier_id]
        expected_version = expected_versions[carrier_id]
        if row.version != expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={"expectedVersion": expected_version, "actualVersion": row.version},
            )
        _ensure_baseline_entity_version(
            session,
            entity_type="Carrier",
            entity_id=row.id,
            version=row.version,
            changed_at=row.created_at,
            action_id="Carrier.create",
            after_json=carrier_dict(row),
        )

    dispatcher = _dispatcher(session, permission_service)
    items: list[dict[str, Any]] = []
    for index, carrier_id in enumerate(parsed_ids):
        row = rows_by_id[carrier_id]
        expected_version = expected_versions[carrier_id]

        def business_action(
            target_row: Carrier = row,
            target_status: str = payload.status,
        ) -> dict[str, Any]:
            before = carrier_dict(target_row)
            target_row.status = target_status
            target_row.version += 1
            target_row.updated_at = datetime.now(UTC)
            session.flush()
            after = carrier_dict(target_row)
            return {
                **after,
                **action_audit(before=before, after=after),
            }

        item_key = idempotency_key if index == 0 else None
        item = cast(
            dict[str, Any],
            dispatcher.dispatch(
                principal=principal,
                permission="shipment:write",
                risk_tier=RiskTier.MEDIUM,
                action="Carrier.status",
                entity="Carrier",
                entity_id=row.id,
                payload=batch_payload,
                expected_version=expected_version,
                idempotency_key=item_key,
                request_id=request_id,
                tool_call_id=tool_call_id,
                business_action=business_action,
            ),
        )
        items.append(item)

    result = {
        "id": str(items[0]["id"]),
        "status": payload.status,
        "version": items[0]["version"],
        "updated": len(items),
        "items": items,
    }
    if idempotency_key:
        identity = caller_scope(principal)
        http = current_http_scope("Carrier.status")
        execution = session.scalar(
            select(ActionExecution).where(
                ActionExecution.idempotency_scope_hash
                == scope_hash(
                    caller_identity=identity.caller_identity,
                    method=http.method,
                    route_template=http.route_template,
                    key=idempotency_key,
                )
            )
        )
        if execution is not None:
            execution.result_json = result
            session.flush()
    return result


def list_rate_cards(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询运价卡列表。"""
    permission_service.require(principal, "shipment:read")
    _check_config_scopes(principal, permission_service, "RateCard")
    statement = select(RateCard)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                RateCard.zone.like(pattern),
                RateCard.charge_basis.like(pattern),
                RateCard.currency.like(pattern),
            )
        )
    ordering = _resolve_ordering(
        sort,
        _RATE_CARD_SORT_COLUMNS,
        (RateCard.created_at.desc(), RateCard.id.desc()),
        RateCard.id,
    )
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [rate_card_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_rate_card(
    session: Session,
    principal: Principal,
    payload: RateCardCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建运价卡 (medium 风险, 24h 可撤销删除)."""
    permission_service.require(principal, "shipment:create")
    _check_config_scopes(principal, permission_service, "RateCard")

    _validate_bands(payload.bands)
    carrier_id = _parse_carrier_id(payload.carrier_id)
    carrier = session.get(Carrier, carrier_id)
    if carrier is None:
        raise not_found(message="承运商不存在")

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="RateCard.create",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    rate_card_id = uuid4()
    serialized_bands = _serialize_bands(payload.bands)

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = RateCard(
            id=rate_card_id,
            carrier_id=carrier.id,
            charge_basis=payload.charge_basis,
            currency=payload.currency,
            zone=payload.zone,
            bands_json=serialized_bands,
            provenance_json=_provenance(principal, "RateCard.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        after = rate_card_dict(row)
        return {
            **after,
            **action_audit(before={"carrierId": str(row.carrier_id)}, after=after),
            "undo": {
                "action": "RateCard.delete_created",
                "payload": {"permission": "shipment:write"},
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:create",
            risk_tier=RiskTier.MEDIUM,
            action="RateCard.create",
            entity="RateCard",
            entity_id=rate_card_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def update_rate_card(
    session: Session,
    principal: Principal,
    rate_card_id_raw: str,
    payload: RateCardUpdateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """按乐观锁版本修改运价卡 (至少修改一个字段, 不支持空更新)."""
    permission_service.require(principal, "shipment:write")
    _check_config_scopes(principal, permission_service, "RateCard")

    rate_card_id = _parse_rate_card_id(rate_card_id_raw)
    stmt = select(RateCard).where(RateCard.id == rate_card_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="运价卡不存在")

    for field_name, label in (
        ("charge_basis", "chargeBasis"),
        ("currency", "currency"),
        ("zone", "zone"),
        ("bands", "bands"),
    ):
        if field_name in payload.model_fields_set and getattr(payload, field_name) is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                f"{label} 不能为空",
                details={"field": label},
                status_code=422,
            )

    if (
        payload.charge_basis is None
        and payload.currency is None
        and payload.zone is None
        and payload.bands is None
    ):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "至少提供一个修改字段",
            details={"rule": "EMPTY_UPDATE"},
            status_code=422,
        )

    if payload.bands is not None:
        _validate_bands(payload.bands)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="RateCard.update",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    if row.version != payload.expected_version:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "实体版本已变化",
            details={"expectedVersion": payload.expected_version, "actualVersion": row.version},
        )
    _ensure_baseline_entity_version(
        session,
        entity_type="RateCard",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="RateCard.create",
        after_json=rate_card_dict(row),
    )

    def business_action() -> dict[str, Any]:
        before = rate_card_dict(row)
        if payload.charge_basis is not None:
            row.charge_basis = payload.charge_basis
        if payload.currency is not None:
            row.currency = payload.currency
        if payload.zone is not None:
            row.zone = payload.zone
        if payload.bands is not None:
            row.bands_json = _serialize_bands(payload.bands)
            flag_modified(row, "bands_json")
        row.version += 1
        row.updated_at = datetime.now(UTC)
        session.flush()
        after = rate_card_dict(row)
        return {
            **after,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="shipment:write",
            risk_tier=RiskTier.MEDIUM,
            action="RateCard.update",
            entity="RateCard",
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
    "CARRIER_STATUSES",
    "RATE_CARD_CHARGE_BASES",
    "CarrierCreateInput",
    "CarrierStatusInput",
    "CarrierStatusVersionItem",
    "CarrierUpdateInput",
    "RateBandInput",
    "RateCardCreateInput",
    "RateCardUpdateInput",
    "batch_status_carriers",
    "carrier_dict",
    "create_carrier",
    "create_rate_card",
    "list_carriers",
    "list_rate_cards",
    "rate_card_dict",
    "update_carrier",
    "update_rate_card",
]
