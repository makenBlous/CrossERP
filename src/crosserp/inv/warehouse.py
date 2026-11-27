"""仓库主数据领域服务与请求模型。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import ActionExecution, Warehouse
from crosserp.iam.scope import AllWarehouses, apply_warehouse_scope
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

# 系统唯一在途仓固定 UUID, 由迁移 0044 播种并在后续库存/调拨/头程流程中引用.
TRANSIT_WAREHOUSE_ID = UUID("00000000-0000-4000-8000-000000000001")
WRITABLE_WAREHOUSE_KINDS = frozenset({"domestic", "overseas", "FBA"})
WAREHOUSE_STATUSES = frozenset({"active", "inactive"})


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional_non_empty(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_non_empty(value, field_name)


class WarehouseCreateRequest(CamelModel):
    """新建仓库请求模型 (对应 OpenAPI WarehouseCreateInput)."""

    name: StrictStr = Field(min_length=1, max_length=255)
    kind: StrictStr = Field(min_length=1, max_length=32)
    country: StrictStr = Field(min_length=1, max_length=64)
    owner: StrictStr | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _strip_non_empty(value, "name")

    @field_validator("country")
    @classmethod
    def validate_country(cls, value: str) -> str:
        return _strip_non_empty(value, "country")

    @field_validator("owner")
    @classmethod
    def validate_owner(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "owner")


class WarehouseUpdateRequest(CamelModel):
    """修改仓库请求模型 (对应 OpenAPI WarehouseUpdateInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    name: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    kind: StrictStr | None = Field(default=None, min_length=1, max_length=32)
    country: StrictStr | None = Field(default=None, min_length=1, max_length=64)
    owner: StrictStr | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "name")

    @field_validator("country")
    @classmethod
    def validate_country(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "country")

    @field_validator("owner")
    @classmethod
    def validate_owner(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "owner")


class WarehouseStatusVersionItem(CamelModel):
    """批量改状态的逐条乐观锁版本条目."""

    id: StrictStr = Field(min_length=1, max_length=64)
    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)


class WarehouseStatusRequest(CamelModel):
    """批量启用或停用仓库请求模型 (对应 OpenAPI WarehouseStatusInput)."""

    ids: list[StrictStr] = Field(min_length=1, max_length=200)
    status: Literal["active", "inactive"]
    versions: list[WarehouseStatusVersionItem] = Field(min_length=1, max_length=200)


_SORT_COLUMNS: dict[str, Any] = {
    "id": Warehouse.id,
    "name": Warehouse.name,
    "kind": Warehouse.kind,
    "country": Warehouse.country,
    "status": Warehouse.status,
    "createdAt": Warehouse.created_at,
    "updatedAt": Warehouse.updated_at,
}


def warehouse_dict(row: Warehouse) -> dict[str, Any]:
    """序列化仓库实体为 camelCase 字典."""
    return {
        "id": str(row.id),
        "name": row.name,
        "kind": row.kind,
        "country": row.country,
        "owner": row.owner,
        "status": row.status,
        "version": row.version,
        "createdBy": str(row.created_by) if row.created_by else None,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _validate_writable_kind(kind: str) -> None:
    if kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "不得创建或修改系统在途仓",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    if kind not in WRITABLE_WAREHOUSE_KINDS:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "仓库类型必须是 domestic、overseas 或 FBA",
            details={"kind": kind},
            status_code=422,
        )


def _reject_transit_row(row: Warehouse) -> None:
    if row.id == TRANSIT_WAREHOUSE_ID or row.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "不得修改系统在途仓",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )


def _parse_warehouse_id(raw_id: str) -> UUID:
    try:
        return UUID(raw_id)
    except ValueError as exc:
        raise not_found(message="仓库不存在") from exc


def list_warehouses(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询当前调用人仓库数据范围内的仓库列表."""
    permission_service.require(principal, "warehouse:read")
    scope = permission_service.warehouse_scope(principal, "Warehouse")
    statement = apply_warehouse_scope(select(Warehouse), Warehouse.id, scope)
    if q:
        pattern = f"%{q}%"
        statement = statement.where(
            or_(
                Warehouse.name.like(pattern),
                Warehouse.country.like(pattern),
                Warehouse.owner.like(pattern),
            )
        )
    if sort is None:
        ordering: tuple[Any, ...] = (Warehouse.name.asc(), Warehouse.id.asc())
    else:
        descending = sort.startswith("-")
        sort_key = sort[1:] if descending else sort
        if sort_key not in _SORT_COLUMNS:
            raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
        column = _SORT_COLUMNS[sort_key]
        ordering = (
            column.desc() if descending else column.asc(),
            Warehouse.id.desc() if descending else Warehouse.id.asc(),
        )
    total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
    total = 0 if total_scalar is None else int(total_scalar)
    rows = list(
        session.scalars(
            statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
        )
    )
    return {
        "items": [warehouse_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def create_warehouse(
    session: Session,
    principal: Principal,
    payload: WarehouseCreateRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建实体仓库. 禁止创建 transit 仓; 空仓库范围拒绝; 部分范围不自动授予新仓."""
    permission_service.require(principal, "warehouse:create")
    _validate_writable_kind(payload.kind)
    scope = permission_service.warehouse_scope(principal, "Warehouse")
    if isinstance(scope, AllWarehouses):
        pass
    elif len(scope) == 0:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")

    warehouse_id = uuid4()
    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        row = Warehouse(
            id=warehouse_id,
            name=payload.name,
            kind=payload.kind,
            country=payload.country,
            owner=payload.owner,
            status="active",
            version=1,
            created_by=principal.effective_user_id,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        after = warehouse_dict(row)
        return {
            **after,
            **action_audit(before={}, after=after),
            "undo": {
                "action": "Warehouse.status",
                "payload": {
                    "ids": [str(row.id)],
                    "status": "inactive",
                    "expectedVersion": 1,
                },
            },
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="warehouse:create",
            risk_tier=RiskTier.MEDIUM,
            action="Warehouse.create",
            entity="Warehouse",
            entity_id=warehouse_id,
            payload=payload_data,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def update_warehouse(
    session: Session,
    principal: Principal,
    warehouse_id_raw: str,
    payload: WarehouseUpdateRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """修改仓库信息. 禁止空更新、禁止修改在途仓或把类型改为在途."""
    permission_service.require(principal, "warehouse:write")
    warehouse_id = _parse_warehouse_id(warehouse_id_raw)
    row = session.scalar(select(Warehouse).where(Warehouse.id == warehouse_id).with_for_update())
    if row is None:
        raise not_found(message="仓库不存在")
    _reject_transit_row(row)

    scope = permission_service.warehouse_scope(principal, "Warehouse")
    if isinstance(scope, AllWarehouses):
        pass
    elif row.id not in scope:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")

    if (
        payload.name is None
        and payload.kind is None
        and payload.country is None
        and payload.owner is None
    ):
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "至少提供一个修改字段",
            details={"rule": "EMPTY_UPDATE"},
            status_code=422,
        )
    if "name" in payload.model_fields_set and payload.name is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "仓库名称不能为空", status_code=422)
    if "country" in payload.model_fields_set and payload.country is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "国家或地区代码不能为空", status_code=422)
    if "kind" in payload.model_fields_set:
        if payload.kind is None:
            raise APIError(ErrorCode.VALIDATION_FAILED, "仓库类型不能为空", status_code=422)
        _validate_writable_kind(payload.kind)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)

    def business_action() -> dict[str, Any]:
        before = warehouse_dict(row)
        if payload.name is not None:
            row.name = payload.name
        if payload.kind is not None:
            row.kind = payload.kind
        if payload.country is not None:
            row.country = payload.country
        if "owner" in payload.model_fields_set:
            row.owner = payload.owner
        row.version += 1
        row.updated_at = datetime.now(UTC)
        session.flush()
        after = warehouse_dict(row)
        return {
            **after,
            **action_audit(before=before, after=after),
        }

    return cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="warehouse:write",
            risk_tier=RiskTier.MEDIUM,
            action="Warehouse.update",
            entity="Warehouse",
            entity_id=row.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )


def batch_status_warehouses(
    session: Session,
    principal: Principal,
    payload: WarehouseStatusRequest,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """在同一事务内批量启用/停用仓库. 任一检验或版本冲突整批回滚."""
    permission_service.require(principal, "warehouse:write")
    if payload.status not in WAREHOUSE_STATUSES:
        raise APIError(ErrorCode.VALIDATION_FAILED, "仓库状态无效", status_code=422)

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

    parsed_ids = [_parse_warehouse_id(raw_id) for raw_id in payload.ids]
    expected_versions = {
        _parse_warehouse_id(item.id): item.expected_version for item in payload.versions
    }

    rows = list(
        session.scalars(select(Warehouse).where(Warehouse.id.in_(parsed_ids)).with_for_update())
    )
    rows_by_id = {row.id: row for row in rows}
    for wh_id in parsed_ids:
        if wh_id not in rows_by_id:
            raise not_found(message="仓库不存在")
    for wh_id in parsed_ids:
        _reject_transit_row(rows_by_id[wh_id])

    scope = permission_service.warehouse_scope(principal, "Warehouse")
    if isinstance(scope, AllWarehouses):
        pass
    else:
        for wh_id in parsed_ids:
            if wh_id not in scope:
                raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")

    batch_payload = payload.model_dump(by_alias=True, mode="json")
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=batch_payload,
            action="Warehouse.status",
        )
        if replay is not None:
            return cast(dict[str, Any], replay)

    dispatcher = _dispatcher(session, permission_service)
    items: list[dict[str, Any]] = []
    for index, wh_id in enumerate(parsed_ids):
        row = rows_by_id[wh_id]
        expected_version = expected_versions[wh_id]

        def business_action(
            target_row: Warehouse = row,
            target_status: str = payload.status,
        ) -> dict[str, Any]:
            before = warehouse_dict(target_row)
            target_row.status = target_status
            target_row.version += 1
            target_row.updated_at = datetime.now(UTC)
            session.flush()
            after = warehouse_dict(target_row)
            return {
                **after,
                **action_audit(before=before, after=after),
            }

        item_key = idempotency_key if index == 0 else None
        item = cast(
            dict[str, Any],
            dispatcher.dispatch(
                principal=principal,
                permission="warehouse:write",
                risk_tier=RiskTier.MEDIUM,
                action="Warehouse.status",
                entity="Warehouse",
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
        http = current_http_scope("Warehouse.status")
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


__all__ = [
    "TRANSIT_WAREHOUSE_ID",
    "WAREHOUSE_STATUSES",
    "WRITABLE_WAREHOUSE_KINDS",
    "WarehouseCreateRequest",
    "WarehouseStatusRequest",
    "WarehouseStatusVersionItem",
    "WarehouseUpdateRequest",
    "batch_status_warehouses",
    "create_warehouse",
    "list_warehouses",
    "update_warehouse",
    "warehouse_dict",
]
