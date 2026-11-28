"""自定义报表定义、受范围过滤运行与敏感导出服务."""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictInt, StrictStr, field_validator
from sqlalchemy import String, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    AuditAlert,
    EntityVersion,
    FileObject,
    PurchaseOrder,
    PurchaseReceipt,
    Report,
    ReportRun,
    SalesOrder,
    Shipment,
    StockBalance,
    StockMovement,
    Supplier,
    Warehouse,
)
from crosserp.iam.scope import (
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    apply_store_scope,
    apply_warehouse_scope,
)
from crosserp.platform.audit import DefaultAuditRecorder
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.file_storage import FileStorage
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

_INT_LITERAL_RE = re.compile(r"^[+-]?\d+$")

COST_SENSITIVE_FIELDS: frozenset[str] = frozenset(
    {
        "balanceValue",
        "movingAverageUnitCost",
        "valueDelta",
    }
)


class FieldKind(StrEnum):
    """报表白名单字段类型枚举."""

    STRING = "string"
    UUID = "uuid"
    INT = "int"
    MONEY_MINOR = "money_minor"
    DECIMAL_STR = "decimal_str"
    DATETIME = "datetime"
    DATE = "date"


@dataclass(frozen=True, slots=True)
class ReportFieldSpec:
    """报表白名单字段元数据."""

    name: str
    kind: FieldKind
    nullable: bool
    cost_sensitive: bool = False


_NUMERIC_FIELD_KINDS: frozenset[FieldKind] = frozenset(
    {FieldKind.INT, FieldKind.MONEY_MINOR, FieldKind.DECIMAL_STR}
)

_ORDERED_FILTER_KINDS: frozenset[FieldKind] = frozenset(
    {
        FieldKind.STRING,
        FieldKind.INT,
        FieldKind.MONEY_MINOR,
        FieldKind.DECIMAL_STR,
        FieldKind.DATETIME,
        FieldKind.DATE,
    }
)


def _spec_map(specs: tuple[ReportFieldSpec, ...]) -> dict[str, ReportFieldSpec]:
    return {spec.name: spec for spec in specs}


ENTITY_FIELD_WHITELIST: dict[str, dict[str, ReportFieldSpec]] = {
    "SalesOrder": _spec_map(
        (
            ReportFieldSpec("id", FieldKind.UUID, False),
            ReportFieldSpec("storeId", FieldKind.UUID, False),
            ReportFieldSpec("orderNo", FieldKind.STRING, False),
            ReportFieldSpec("orderedAt", FieldKind.DATETIME, False),
            ReportFieldSpec("status", FieldKind.STRING, False),
            ReportFieldSpec("fulfillment", FieldKind.STRING, False),
            ReportFieldSpec("warehouseId", FieldKind.UUID, True),
            ReportFieldSpec("trackingNo", FieldKind.STRING, True),
            ReportFieldSpec("shippedAt", FieldKind.DATETIME, True),
            ReportFieldSpec("refund", FieldKind.MONEY_MINOR, False),
            ReportFieldSpec("customerId", FieldKind.UUID, True),
            ReportFieldSpec("opportunityId", FieldKind.UUID, True),
            ReportFieldSpec("shipmentId", FieldKind.UUID, True),
        )
    ),
    "InventoryPosition": _spec_map(
        (
            ReportFieldSpec("warehouseId", FieldKind.UUID, False),
            ReportFieldSpec("warehouseKind", FieldKind.STRING, False),
            ReportFieldSpec("internalSku", FieldKind.STRING, False),
            ReportFieldSpec("batchId", FieldKind.STRING, False),
            ReportFieldSpec("balanceQty", FieldKind.INT, False),
            ReportFieldSpec("balanceValue", FieldKind.MONEY_MINOR, False, cost_sensitive=True),
            ReportFieldSpec(
                "movingAverageUnitCost", FieldKind.DECIMAL_STR, False, cost_sensitive=True
            ),
        )
    ),
    "StockMovement": _spec_map(
        (
            ReportFieldSpec("id", FieldKind.UUID, False),
            ReportFieldSpec("postedAt", FieldKind.DATETIME, False),
            ReportFieldSpec("warehouseId", FieldKind.UUID, False),
            ReportFieldSpec("internalSku", FieldKind.STRING, False),
            ReportFieldSpec("batchId", FieldKind.UUID, True),
            ReportFieldSpec("qtyDelta", FieldKind.INT, False),
            ReportFieldSpec("valueDelta", FieldKind.MONEY_MINOR, False, cost_sensitive=True),
            ReportFieldSpec("balanceQty", FieldKind.INT, False),
            ReportFieldSpec("balanceValue", FieldKind.MONEY_MINOR, False, cost_sensitive=True),
            ReportFieldSpec(
                "movingAverageUnitCost", FieldKind.DECIMAL_STR, False, cost_sensitive=True
            ),
            ReportFieldSpec("refType", FieldKind.STRING, False),
            ReportFieldSpec("refId", FieldKind.UUID, False),
        )
    ),
    "PurchaseOrder": _spec_map(
        (
            ReportFieldSpec("id", FieldKind.UUID, False),
            ReportFieldSpec("version", FieldKind.INT, False),
            ReportFieldSpec("supplierId", FieldKind.UUID, False),
            ReportFieldSpec("currency", FieldKind.STRING, False),
            ReportFieldSpec("rate", FieldKind.DECIMAL_STR, True),
            ReportFieldSpec("status", FieldKind.STRING, False),
            ReportFieldSpec("total", FieldKind.MONEY_MINOR, False),
            ReportFieldSpec("baseTotal", FieldKind.MONEY_MINOR, False),
            ReportFieldSpec("updatedAt", FieldKind.DATETIME, False),
        )
    ),
    "Shipment": _spec_map(
        (
            ReportFieldSpec("id", FieldKind.UUID, False),
            ReportFieldSpec("version", FieldKind.INT, False),
            ReportFieldSpec("status", FieldKind.STRING, False),
            ReportFieldSpec("carrierId", FieldKind.UUID, False),
            ReportFieldSpec("originWarehouseId", FieldKind.UUID, False),
            ReportFieldSpec("destinationWarehouseId", FieldKind.UUID, False),
            ReportFieldSpec("eta", FieldKind.DATE, True),
            ReportFieldSpec("updatedAt", FieldKind.DATETIME, False),
        )
    ),
    "Supplier": _spec_map(
        (
            ReportFieldSpec("id", FieldKind.UUID, False),
            ReportFieldSpec("version", FieldKind.INT, False),
            ReportFieldSpec("name", FieldKind.STRING, False),
            ReportFieldSpec("currency", FieldKind.STRING, False),
            ReportFieldSpec("status", FieldKind.STRING, False),
            ReportFieldSpec("updatedAt", FieldKind.DATETIME, False),
        )
    ),
    "PurchaseReceipt": _spec_map(
        (
            ReportFieldSpec("id", FieldKind.UUID, False),
            ReportFieldSpec("version", FieldKind.INT, False),
            ReportFieldSpec("poId", FieldKind.UUID, False),
            ReportFieldSpec("supplierId", FieldKind.UUID, False),
            ReportFieldSpec("warehouseId", FieldKind.UUID, False),
            ReportFieldSpec("status", FieldKind.STRING, False),
            ReportFieldSpec("occurredAt", FieldKind.DATETIME, False),
            ReportFieldSpec("currency", FieldKind.STRING, False),
            ReportFieldSpec("total", FieldKind.MONEY_MINOR, False),
            ReportFieldSpec("baseTotal", FieldKind.MONEY_MINOR, False),
            ReportFieldSpec("updatedAt", FieldKind.DATETIME, False),
        )
    ),
}

_REPORT_SORT_COLUMNS: dict[str, Any] = {
    "id": Report.id,
    "name": Report.name,
    "sourceEntity": Report.source_entity,
    "version": Report.version,
    "createdAt": Report.created_at,
    "updatedAt": Report.updated_at,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


def _strip_optional_non_empty(value: str | None, field_name: str) -> str | None:
    return None if value is None else _strip_non_empty(value, field_name)


class ReportColumnInput(CamelModel):
    """报表输出列定义."""

    field: StrictStr = Field(min_length=1, max_length=64)
    aggregate: Literal["none", "sum", "count"] | None = Field(default=None)

    @field_validator("field")
    @classmethod
    def validate_field(cls, value: str) -> str:
        return _strip_non_empty(value, "field")


class ReportFilterInput(CamelModel):
    """报表过滤条件."""

    field: StrictStr = Field(min_length=1, max_length=64)
    op: Literal["eq", "in", "gte", "lte"]
    value: StrictStr = Field(min_length=1, max_length=500)

    @field_validator("field")
    @classmethod
    def validate_field(cls, value: str) -> str:
        return _strip_non_empty(value, "field")

    @field_validator("value")
    @classmethod
    def validate_value(cls, value: str) -> str:
        return _strip_non_empty(value, "value")


class ReportCreateInput(CamelModel):
    """新建自定义报表定义请求模型 (对应 OpenAPI ReportCreateInput)."""

    name: StrictStr = Field(min_length=1, max_length=255)
    source_entity: Literal[
        "SalesOrder",
        "InventoryPosition",
        "StockMovement",
        "PurchaseOrder",
        "Shipment",
        "Supplier",
        "PurchaseReceipt",
    ] = Field(alias="sourceEntity")
    columns: list[ReportColumnInput] = Field(min_length=1, max_length=32)
    filters: list[ReportFilterInput] = Field(default_factory=list, max_length=32)
    group_by: StrictStr | None = Field(default=None, alias="groupBy", min_length=1, max_length=64)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return _strip_non_empty(value, "name")

    @field_validator("group_by")
    @classmethod
    def validate_group_by(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value, "groupBy")


class ReportRunInput(CamelModel):
    """运行报表请求模型 (兼容 OpenAPI ActionInput)."""

    comment: StrictStr | None = Field(default=None)
    reason: StrictStr | None = Field(default=None, max_length=2000)
    expected_version: StrictInt | None = Field(default=None, alias="expectedVersion", ge=0)


@dataclass(frozen=True, slots=True)
class _NormalizedColumn:
    field: str
    aggregate: Literal["none", "sum", "count"]


@dataclass(frozen=True, slots=True)
class _ParsedFilter:
    field: str
    op: Literal["eq", "in", "gte", "lte"]
    parsed_value: Any
    kind: FieldKind


@dataclass(frozen=True, slots=True)
class _ValidatedDefinition:
    source_entity: str
    columns: tuple[_NormalizedColumn, ...]
    filters: tuple[_ParsedFilter, ...]
    group_by: str | None
    sensitive_fields: tuple[str, ...]

    @property
    def contains_sensitive(self) -> bool:
        return len(self.sensitive_fields) > 0


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_report_scopes(
    principal: Principal, permission_service: PermissionService
) -> tuple[StoreScope, WarehouseScope]:
    """解析店铺+仓库双维范围, 拦截未实现维度为 403 SCOPE_DIMENSION_UNIMPLEMENTED."""
    s_scope = permission_service.store_scope(principal, "Report")
    w_scope = permission_service.warehouse_scope(principal, "Report")
    return s_scope, w_scope


def _require_effective_user_id(principal: Principal) -> UUID:
    user_id = principal.effective_user_id
    if user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")
    return user_id


def _parse_uuid(raw: str, *, message: str) -> UUID:
    try:
        return UUID(raw)
    except ValueError as exc:
        raise not_found(message=message) from exc


def _provenance(principal: Principal, action_id: str) -> dict[str, Any]:
    return {
        "actionId": action_id,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": None if principal.user_id is None else str(principal.user_id),
        "onBehalfOf": None if principal.on_behalf_of is None else str(principal.on_behalf_of),
    }


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (Report.updated_at.desc(), Report.id.desc())
    descending = sort.startswith("-")
    sort_key = sort[1:] if descending else sort
    if sort_key not in _REPORT_SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _REPORT_SORT_COLUMNS[sort_key]
    return (
        column.desc() if descending else column.asc(),
        Report.id.desc() if descending else Report.id.asc(),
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
    if version <= 0:
        return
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


def _attach_action_meta(
    session: Session,
    *,
    entity_type: str,
    entity_id: UUID,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == entity_type,
            EntityVersion.entity_id == str(entity_id),
            EntityVersion.version == version_num,
        )
    )
    enriched = dict(dispatched)
    enriched["approvalId"] = None
    enriched["jobId"] = None
    if audit_log_uuid is not None:
        enriched["auditLogId"] = str(audit_log_uuid)
    return enriched


def _format_decimal_str(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _require_whitelisted_field(
    source_entity: str,
    field: str,
    whitelist: dict[str, ReportFieldSpec],
) -> ReportFieldSpec:
    if field not in whitelist:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "报表字段不在来源实体允许范围内",
            details={
                "rule": "REPORT_FIELD_NOT_ALLOWED",
                "sourceEntity": source_entity,
                "field": field,
            },
            status_code=422,
        )
    return whitelist[field]


def _parse_single_filter_value(spec: ReportFieldSpec, raw_value: str) -> Any:
    text = raw_value.strip()
    if text == "":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "过滤条件值不能为空",
            details={"field": spec.name},
            status_code=422,
        )
    if spec.kind is FieldKind.STRING:
        return text
    if spec.kind is FieldKind.UUID:
        try:
            return str(UUID(text))
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "过滤条件 UUID 格式非法",
                details={"field": spec.name},
                status_code=422,
            ) from exc
    if spec.kind in {FieldKind.INT, FieldKind.MONEY_MINOR}:
        if _INT_LITERAL_RE.fullmatch(text) is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "过滤条件整数格式非法",
                details={"field": spec.name},
                status_code=422,
            )
        return int(text)
    if spec.kind is FieldKind.DECIMAL_STR:
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "过滤条件十进制数值格式非法",
                details={"field": spec.name},
                status_code=422,
            ) from exc
        if not dec.is_finite():
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "过滤条件十进制数值必须有限",
                details={"field": spec.name},
                status_code=422,
            )
        return dec
    if spec.kind is FieldKind.DATETIME:
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "过滤条件时间格式非法",
                details={"field": spec.name},
                status_code=422,
            ) from exc
        if dt.tzinfo is None:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "过滤条件时间必须包含时区",
                details={"field": spec.name},
                status_code=422,
            )
        return dt.astimezone(UTC)
    if spec.kind is FieldKind.DATE:
        try:
            return date.fromisoformat(text)
        except ValueError as exc:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "过滤条件日期格式非法",
                details={"field": spec.name},
                status_code=422,
            ) from exc
    raise APIError(ErrorCode.VALIDATION_FAILED, "不支持的过滤字段类型", status_code=422)


def _parse_filter_spec(spec: ReportFieldSpec, flt: ReportFilterInput) -> _ParsedFilter:
    if flt.op in {"gte", "lte"} and spec.kind not in _ORDERED_FILTER_KINDS:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "该字段不支持范围比较操作符",
            details={"field": spec.name, "op": flt.op},
            status_code=422,
        )
    if flt.op == "in":
        parts = [item.strip() for item in flt.value.split(",") if item.strip() != ""]
        if not parts:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "in 过滤条件值不能为空",
                details={"field": spec.name},
                status_code=422,
            )
        parsed: Any = frozenset(_parse_single_filter_value(spec, item) for item in parts)
    else:
        parsed = _parse_single_filter_value(spec, flt.value)
    return _ParsedFilter(
        field=spec.name,
        op=flt.op,
        parsed_value=parsed,
        kind=spec.kind,
    )


def _validate_report_definition(
    *,
    source_entity: str,
    columns: Sequence[ReportColumnInput],
    filters: Sequence[ReportFilterInput],
    group_by: str | None,
) -> _ValidatedDefinition:
    if source_entity not in ENTITY_FIELD_WHITELIST:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "不支持的报表来源实体",
            details={"sourceEntity": source_entity},
            status_code=422,
        )
    whitelist = ENTITY_FIELD_WHITELIST[source_entity]

    normalized_columns: list[_NormalizedColumn] = []
    sensitive_found: set[str] = set()
    column_fields_seen: set[str] = set()
    group_col_pair_seen: set[tuple[str, str]] = set()

    for col in columns:
        spec = _require_whitelisted_field(source_entity, col.field, whitelist)
        if spec.cost_sensitive:
            sensitive_found.add(spec.name)
        agg: Literal["none", "sum", "count"] = "none" if col.aggregate is None else col.aggregate
        if agg == "sum" and spec.kind not in _NUMERIC_FIELD_KINDS:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "仅数值或金额字段支持 sum 聚合",
                details={"field": spec.name, "aggregate": agg},
                status_code=422,
            )
        if group_by is None:
            if col.field in column_fields_seen:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "未分组报表不允许重复输出同一列",
                    details={"field": col.field},
                    status_code=422,
                )
            column_fields_seen.add(col.field)
        else:
            pair = (col.field, agg)
            if pair in group_col_pair_seen:
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "分组报表存在重复的列与聚合组合",
                    details={"field": col.field, "aggregate": agg},
                    status_code=422,
                )
            group_col_pair_seen.add(pair)
        normalized_columns.append(_NormalizedColumn(field=spec.name, aggregate=agg))

    if group_by is not None:
        gb_spec = _require_whitelisted_field(source_entity, group_by, whitelist)
        if gb_spec.cost_sensitive:
            sensitive_found.add(gb_spec.name)
        if not any(item.field == group_by for item in normalized_columns):
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "groupBy 字段必须包含在 columns 中",
                details={"groupBy": group_by},
                status_code=422,
            )
        for norm in normalized_columns:
            if norm.field == group_by and norm.aggregate != "none":
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "groupBy 字段所在列不能配置聚合函数",
                    details={"field": norm.field, "aggregate": norm.aggregate},
                    status_code=422,
                )
            if norm.field != group_by and norm.aggregate == "none":
                raise APIError(
                    ErrorCode.VALIDATION_FAILED,
                    "分组报表的非分组列必须指定 sum 或 count 聚合",
                    details={"field": norm.field},
                    status_code=422,
                )
    else:
        has_agg = any(item.aggregate != "none" for item in normalized_columns)
        has_non_agg = any(item.aggregate == "none" for item in normalized_columns)
        if has_agg and has_non_agg:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "未指定 groupBy 时不能混用明细列与聚合列",
                status_code=422,
            )

    parsed_filters: list[_ParsedFilter] = []
    for flt in filters:
        f_spec = _require_whitelisted_field(source_entity, flt.field, whitelist)
        if f_spec.cost_sensitive:
            sensitive_found.add(f_spec.name)
        parsed_filters.append(_parse_filter_spec(f_spec, flt))

    return _ValidatedDefinition(
        source_entity=source_entity,
        columns=tuple(normalized_columns),
        filters=tuple(parsed_filters),
        group_by=group_by,
        sensitive_fields=tuple(sorted(sensitive_found)),
    )


def _require_cost_permission_if_sensitive(
    principal: Principal,
    permission_service: PermissionService,
    sensitive_fields: Sequence[str],
) -> None:
    if sensitive_fields and "sku.cost:read" not in permission_service.current_permissions(
        principal
    ):
        raise APIError(
            ErrorCode.FIELD_FORBIDDEN,
            "缺少 sku.cost:read 权限, 无法访问成本敏感报表字段",
            details={"fields": list(sensitive_fields)},
            status_code=403,
        )


def _report_sensitive_fields(row: Report) -> tuple[str, ...]:
    found: set[str] = set()
    for col in row.columns_json:
        field_name = str(col["field"])
        if field_name in COST_SENSITIVE_FIELDS:
            found.add(field_name)
    for flt in row.filters_json:
        field_name = str(flt["field"])
        if field_name in COST_SENSITIVE_FIELDS:
            found.add(field_name)
    if row.group_by is not None and row.group_by in COST_SENSITIVE_FIELDS:
        found.add(row.group_by)
    return tuple(sorted(found))


def report_detail_dict(row: Report) -> dict[str, Any]:
    """序列化报表定义为严格符合 OpenAPI ReportDetail 的字典."""
    return {
        "id": str(row.id),
        "version": int(row.version),
        "name": row.name,
        "sourceEntity": row.source_entity,
        "columns": [str(col["field"]) for col in row.columns_json],
        "updatedAt": row.updated_at.astimezone(UTC).isoformat(),
    }


def _load_definition_from_row(row: Report) -> _ValidatedDefinition:
    cols = [ReportColumnInput.model_validate(item) for item in row.columns_json]
    flts = [ReportFilterInput.model_validate(item) for item in row.filters_json]
    return _validate_report_definition(
        source_entity=row.source_entity,
        columns=cols,
        filters=flts,
        group_by=row.group_by,
    )


def _project_sales_order(row: SalesOrder) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "storeId": str(row.store_id),
        "orderNo": row.order_no,
        "orderedAt": row.ordered_at.astimezone(UTC),
        "status": row.status,
        "fulfillment": row.fulfillment,
        "warehouseId": None if row.warehouse_id is None else str(row.warehouse_id),
        "trackingNo": row.tracking_no,
        "shippedAt": None if row.shipped_at is None else row.shipped_at.astimezone(UTC),
        "refund": to_amount_minor(row.refund_amount_minor),
        "customerId": None if row.customer_id is None else str(row.customer_id),
        "opportunityId": None if row.opportunity_id is None else str(row.opportunity_id),
        "shipmentId": None if row.shipment_id is None else str(row.shipment_id),
    }


def _project_inventory_position(balance: StockBalance, warehouse_kind: str) -> dict[str, Any]:
    return {
        "warehouseId": str(balance.warehouse_id),
        "warehouseKind": warehouse_kind,
        "internalSku": balance.internal_sku,
        "batchId": str(balance.batch_id) if balance.batch_id is not None else "unbatched",
        "balanceQty": int(balance.on_hand),
        "balanceValue": to_amount_minor(balance.balance_amount_minor),
        "movingAverageUnitCost": Decimal(balance.moving_avg_unit_cost),
    }


def _project_stock_movement(row: StockMovement) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "postedAt": row.posted_at.astimezone(UTC),
        "warehouseId": str(row.warehouse_id),
        "internalSku": row.internal_sku,
        "batchId": None if row.batch_id is None else str(row.batch_id),
        "qtyDelta": int(row.qty_delta),
        "valueDelta": to_amount_minor(row.value_delta_minor),
        "balanceQty": int(row.balance_qty),
        "balanceValue": to_amount_minor(row.balance_value_minor),
        "movingAverageUnitCost": Decimal(row.moving_avg_unit_cost),
        "refType": row.source_type,
        "refId": str(row.source_id),
    }


def _project_purchase_order(row: PurchaseOrder) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "version": int(row.version),
        "supplierId": str(row.supplier_id),
        "currency": row.currency,
        "rate": None if row.fx_rate is None else Decimal(row.fx_rate),
        "status": row.status,
        "total": to_amount_minor(row.total_amount),
        "baseTotal": to_amount_minor(row.base_total_amount),
        "updatedAt": row.updated_at.astimezone(UTC),
    }


def _project_shipment(row: Shipment) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "version": int(row.version),
        "status": row.status,
        "carrierId": str(row.carrier_id),
        "originWarehouseId": str(row.origin_warehouse_id),
        "destinationWarehouseId": str(row.destination_warehouse_id),
        "eta": row.eta,
        "updatedAt": row.updated_at.astimezone(UTC),
    }


def _project_supplier(row: Supplier) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "version": int(row.version),
        "name": row.name,
        "currency": row.currency,
        "status": row.status,
        "updatedAt": row.updated_at.astimezone(UTC),
    }


def _project_purchase_receipt(row: PurchaseReceipt) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "version": int(row.version),
        "poId": str(row.po_id),
        "supplierId": str(row.supplier_id),
        "warehouseId": str(row.warehouse_id),
        "status": row.status,
        "occurredAt": row.occurred_at.astimezone(UTC),
        "currency": row.currency,
        "total": to_amount_minor(row.total_amount),
        "baseTotal": to_amount_minor(row.base_total_amount),
        "updatedAt": row.updated_at.astimezone(UTC),
    }


def _query_scoped_source_rows(
    session: Session,
    *,
    source_entity: str,
    s_scope: StoreScope,
    w_scope: WarehouseScope,
) -> list[dict[str, Any]]:
    """严格按数据范围先过滤底层源实体, 再投影出白名单字段值."""
    if source_entity == "SalesOrder":
        stmt = apply_store_scope(select(SalesOrder), SalesOrder.store_id, s_scope)
        if isinstance(w_scope, AllWarehouses):
            pass
        elif not w_scope:
            stmt = stmt.where(SalesOrder.warehouse_id.is_(None))
        else:
            stmt = stmt.where(
                or_(SalesOrder.warehouse_id.is_(None), SalesOrder.warehouse_id.in_(w_scope))
            )
        rows = session.scalars(stmt.order_by(SalesOrder.ordered_at.asc(), SalesOrder.id.asc()))
        return [_project_sales_order(row) for row in rows]

    if source_entity == "InventoryPosition":
        stmt = select(StockBalance, Warehouse.kind).join(
            Warehouse, Warehouse.id == StockBalance.warehouse_id
        )
        stmt = apply_warehouse_scope(stmt, StockBalance.warehouse_id, w_scope)
        rows_ip = session.execute(
            stmt.order_by(
                StockBalance.warehouse_id.asc(),
                StockBalance.internal_sku.asc(),
                StockBalance.batch_key.asc(),
                StockBalance.id.asc(),
            )
        ).all()
        return [_project_inventory_position(balance, kind) for balance, kind in rows_ip]

    if source_entity == "StockMovement":
        stmt = apply_warehouse_scope(select(StockMovement), StockMovement.warehouse_id, w_scope)
        rows_sm = session.scalars(
            stmt.order_by(StockMovement.posted_at.asc(), StockMovement.id.asc())
        )
        return [_project_stock_movement(row) for row in rows_sm]

    if source_entity == "PurchaseOrder":
        stmt = select(PurchaseOrder)
        if isinstance(w_scope, AllWarehouses):
            pass
        elif len(w_scope) == 0:
            return []
        else:
            stmt = stmt.where(
                or_(
                    PurchaseOrder.warehouse_id.is_(None),
                    PurchaseOrder.warehouse_id.in_(w_scope),
                )
            )
        rows_po = session.scalars(
            stmt.order_by(PurchaseOrder.created_at.asc(), PurchaseOrder.id.asc())
        )
        return [_project_purchase_order(row) for row in rows_po]

    if source_entity == "Shipment":
        stmt = apply_warehouse_scope(select(Shipment), Shipment.origin_warehouse_id, w_scope)
        stmt = apply_warehouse_scope(stmt, Shipment.destination_warehouse_id, w_scope)
        rows_sh = session.scalars(stmt.order_by(Shipment.created_at.asc(), Shipment.id.asc()))
        return [_project_shipment(row) for row in rows_sh]

    if source_entity == "Supplier":
        rows_sup = session.scalars(
            select(Supplier).order_by(Supplier.name.asc(), Supplier.id.asc())
        )
        return [_project_supplier(row) for row in rows_sup]

    if source_entity == "PurchaseReceipt":
        stmt = apply_warehouse_scope(select(PurchaseReceipt), PurchaseReceipt.warehouse_id, w_scope)
        rows_pr = session.scalars(
            stmt.order_by(PurchaseReceipt.occurred_at.asc(), PurchaseReceipt.id.asc())
        )
        return [_project_purchase_receipt(row) for row in rows_pr]

    raise APIError(ErrorCode.VALIDATION_FAILED, "不支持的报表来源实体", status_code=422)


def _matches_filter(row: dict[str, Any], flt: _ParsedFilter) -> bool:
    cell = row[flt.field]
    if cell is None:
        return False
    if flt.op == "eq":
        return bool(cell == flt.parsed_value)
    if flt.op == "in":
        return cell in flt.parsed_value
    if flt.op == "gte":
        return bool(cell >= flt.parsed_value)
    if flt.op == "lte":
        return bool(cell <= flt.parsed_value)
    return False


def _format_cell_csv(value: Any, kind: FieldKind) -> str:
    if value is None:
        return ""
    if kind is FieldKind.DATETIME:
        return cast(datetime, value).astimezone(UTC).isoformat()
    if kind is FieldKind.DATE:
        return cast(date, value).isoformat()
    if kind is FieldKind.DECIMAL_STR:
        return _format_decimal_str(cast(Decimal, value))
    return str(value)


def _format_aggregated_csv(value: Any, col: _NormalizedColumn, kind: FieldKind) -> str:
    if col.aggregate == "count":
        return str(int(value))
    if col.aggregate == "sum":
        if kind is FieldKind.DECIMAL_STR:
            return _format_decimal_str(cast(Decimal, value))
        return str(int(value))
    return _format_cell_csv(value, kind)


def _compute_csv_rows(
    scoped_rows: list[dict[str, Any]],
    definition: _ValidatedDefinition,
) -> tuple[list[str], list[list[str]]]:
    whitelist = ENTITY_FIELD_WHITELIST[definition.source_entity]
    filtered = [
        row for row in scoped_rows if all(_matches_filter(row, flt) for flt in definition.filters)
    ]

    field_counts = Counter(col.field for col in definition.columns)
    headers: list[str] = []
    for col in definition.columns:
        if field_counts[col.field] > 1 and col.aggregate != "none":
            headers.append(f"{col.field}_{col.aggregate}")
        else:
            headers.append(col.field)

    has_aggregate = any(col.aggregate != "none" for col in definition.columns)
    if definition.group_by is None and not has_aggregate:
        out_rows = [
            [
                _format_cell_csv(row[col.field], whitelist[col.field].kind)
                for col in definition.columns
            ]
            for row in filtered
        ]
        return headers, out_rows

    if not filtered:
        return headers, []

    buckets: dict[Any, list[dict[str, Any]]] = {}
    if definition.group_by is None:
        buckets["__all__"] = filtered
    else:
        gb_field = definition.group_by
        for row in filtered:
            key = row[gb_field]
            if key not in buckets:
                buckets[key] = []
            buckets[key].append(row)

    agg_rows: list[list[str]] = []
    for bucket_rows in buckets.values():
        rendered: list[str] = []
        for col in definition.columns:
            spec = whitelist[col.field]
            if col.aggregate == "none":
                rendered.append(_format_cell_csv(bucket_rows[0][col.field], spec.kind))
            elif col.aggregate == "count":
                non_null_count = sum(1 for item in bucket_rows if item[col.field] is not None)
                rendered.append(_format_aggregated_csv(non_null_count, col, spec.kind))
            elif col.aggregate == "sum":
                if spec.kind is FieldKind.DECIMAL_STR:
                    dec_total = Decimal("0")
                    for item in bucket_rows:
                        cell_val = item[col.field]
                        if cell_val is not None:
                            dec_total += cast(Decimal, cell_val)
                    rendered.append(_format_aggregated_csv(dec_total, col, spec.kind))
                else:
                    int_total = 0
                    for item in bucket_rows:
                        cell_val = item[col.field]
                        if cell_val is not None:
                            int_total += int(cell_val)
                    rendered.append(_format_aggregated_csv(int_total, col, spec.kind))
        agg_rows.append(rendered)
    return headers, agg_rows


def _render_csv_bytes(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def list_reports(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """分页查询自定义报表定义目录 (严格返回 OpenAPI ReportDetail)."""
    permission_service.require(principal, "report:read")
    _check_report_scopes(principal, permission_service)
    ordering = _resolve_ordering(sort)

    statement = select(Report)
    if q:
        needle = f"%{q.strip().casefold()}%"
        statement = statement.where(
            or_(
                func.lower(Report.name).like(needle),
                func.lower(Report.source_entity).like(needle),
                func.lower(sa_cast(Report.__table__.c.id, String(36))).like(needle),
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
        "items": [report_detail_dict(row) for row in rows],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_report(
    session: Session,
    principal: Principal,
    report_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单条自定义报表定义详情 (严格匹配 OpenAPI ReportDetail)."""
    permission_service.require(principal, "report:read")
    _check_report_scopes(principal, permission_service)
    report_id = _parse_uuid(report_id_raw, message="报表不存在")
    row = session.get(Report, report_id)
    if row is None:
        raise not_found(message="报表不存在")
    return report_detail_dict(row)


def create_report(
    session: Session,
    principal: Principal,
    payload: ReportCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """新建自定义报表定义 (medium 风险, 注册 24h Report.cancel_draft)."""
    permission_service.require(principal, "report:write")
    _check_report_scopes(principal, permission_service)

    definition = _validate_report_definition(
        source_entity=payload.source_entity,
        columns=payload.columns,
        filters=payload.filters,
        group_by=payload.group_by,
    )
    _require_cost_permission_if_sensitive(
        principal, permission_service, definition.sensitive_fields
    )

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="Report.create",
        )
        if replay is not None:
            replay_dict = cast(dict[str, Any], replay)
            return _attach_action_meta(
                session,
                entity_type="Report",
                entity_id=UUID(str(replay_dict["id"])),
                dispatched=replay_dict,
            )

    owner_id = _require_effective_user_id(principal)
    report_id = uuid4()
    stored_columns = [
        {"field": col.field, "aggregate": col.aggregate} for col in definition.columns
    ]
    stored_filters = [flt.model_dump(by_alias=True, mode="json") for flt in payload.filters]

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        row = Report(
            id=report_id,
            name=payload.name,
            source_entity=definition.source_entity,
            columns_json=stored_columns,
            filters_json=stored_filters,
            group_by=definition.group_by,
            owner_id=owner_id,
            provenance_json=_provenance(principal, "Report.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        detail = report_detail_dict(row)
        return {
            **detail,
            "status": "created",
            **action_audit(before={}, after=detail),
            "undo": {
                "action": "Report.cancel_draft",
                "payload": {"permission": "report:write"},
            },
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="report:write",
            risk_tier=RiskTier.MEDIUM,
            action="Report.create",
            entity="Report",
            entity_id=report_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _attach_action_meta(
        session,
        entity_type="Report",
        entity_id=report_id,
        dispatched=dispatched,
    )


def run_report(
    session: Session,
    principal: Principal,
    report_id_raw: str,
    payload: ReportRunInput | None,
    *,
    file_storage: FileStorage,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """运行自定义报表 (low 风险: 先范围过滤再筛选聚合, 输出 UTF-8 CSV 至 FileStorage)."""
    permission_service.require(principal, "report:read")
    s_scope, w_scope = _check_report_scopes(principal, permission_service)

    report_id = _parse_uuid(report_id_raw, message="报表不存在")
    stmt = select(Report).where(Report.id == report_id)
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        stmt = stmt.with_for_update()
    row = session.scalar(stmt)
    if row is None:
        raise not_found(message="报表不存在")

    definition = _load_definition_from_row(row)
    _require_cost_permission_if_sensitive(
        principal, permission_service, definition.sensitive_fields
    )
    caller_id = _require_effective_user_id(principal)

    resolved_payload = ReportRunInput() if payload is None else payload
    payload_data = (
        {}
        if payload is None
        else resolved_payload.model_dump(by_alias=True, mode="json", exclude_unset=True)
    )
    replay_payload = {"reportId": str(row.id), **payload_data}
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=replay_payload,
            action="Report.run",
        )
        if replay is not None:
            replay_dict = cast(dict[str, Any], replay)
            return _attach_action_meta(
                session,
                entity_type="Report",
                entity_id=row.id,
                dispatched=replay_dict,
            )

    if (
        resolved_payload.expected_version is not None
        and row.version != resolved_payload.expected_version
    ):
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "报表版本已变化",
            details={
                "expectedVersion": resolved_payload.expected_version,
                "actualVersion": row.version,
            },
            status_code=409,
        )

    _ensure_baseline_entity_version(
        session,
        entity_type="Report",
        entity_id=row.id,
        version=row.version,
        changed_at=row.created_at,
        action_id="Report.create",
        after_json=report_detail_dict(row),
    )

    def business_action() -> dict[str, Any]:
        now = _utc_now()
        before = report_detail_dict(row)
        scoped_rows = _query_scoped_source_rows(
            session,
            source_entity=definition.source_entity,
            s_scope=s_scope,
            w_scope=w_scope,
        )
        headers, out_rows = _compute_csv_rows(scoped_rows, definition)
        csv_bytes = _render_csv_bytes(headers, out_rows)
        digest = hashlib.sha256(csv_bytes).hexdigest()

        file_obj = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
        run_id = uuid4()
        if file_obj is None:
            storage_path = file_storage.write(digest, csv_bytes)
            file_obj = FileObject(
                id=uuid4(),
                sha256=digest,
                filename=f"report-{run_id}.csv",
                content_type="text/csv; charset=utf-8",
                size=len(csv_bytes),
                storage_path=str(storage_path),
                uploaded_by=caller_id,
                created_at=now,
            )
            session.add(file_obj)
            session.flush()

        run_row = ReportRun(
            id=run_id,
            report_id=row.id,
            run_by=caller_id,
            file_id=file_obj.id,
            row_count=len(out_rows),
            contains_sensitive=definition.contains_sensitive,
            created_at=now,
        )
        session.add(run_row)
        row.version += 1
        row.updated_at = now
        row.provenance_json = _provenance(principal, "Report.run")
        session.flush()

        after = {
            **report_detail_dict(row),
            "lastRunId": str(run_row.id),
            "lastFileId": str(file_obj.id),
            "rowCount": len(out_rows),
        }
        return {
            "id": str(row.id),
            "status": "succeeded",
            "version": int(row.version),
            "runId": str(run_row.id),
            "fileId": str(file_obj.id),
            "rowCount": len(out_rows),
            "containsSensitive": definition.contains_sensitive,
            **action_audit(before=before, after=after),
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="report:read",
            risk_tier=RiskTier.LOW,
            action="Report.run",
            entity="Report",
            entity_id=row.id,
            payload=replay_payload,
            expected_version=resolved_payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _attach_action_meta(
        session,
        entity_type="Report",
        entity_id=row.id,
        dispatched=dispatched,
    )


def export_report_run(
    session: Session,
    principal: Principal,
    run_id_raw: str,
    *,
    permission_service: PermissionService,
    request_id: str | None,
) -> tuple[bytes, str]:
    """导出报表运行 CSV 文件 (限本人运行记录, 校验 SHA-256, 记敏感审计与告警)."""
    permission_service.require(principal, "report:export")
    _check_report_scopes(principal, permission_service)
    caller_id = _require_effective_user_id(principal)

    run_id = _parse_uuid(run_id_raw, message="报表运行记录不存在")
    run_row = session.get(ReportRun, run_id)
    if run_row is None or run_row.run_by != caller_id:
        raise not_found(message="报表运行记录不存在")

    report_row = session.get(Report, run_row.report_id)
    file_obj = session.get(FileObject, run_row.file_id)
    if report_row is None or file_obj is None:
        raise not_found(message="报表导出文件不存在")

    sensitive_fields = _report_sensitive_fields(report_row)
    if run_row.contains_sensitive or sensitive_fields:
        check_fields = (
            sensitive_fields if sensitive_fields else tuple(sorted(COST_SENSITIVE_FIELDS))
        )
        _require_cost_permission_if_sensitive(principal, permission_service, check_fields)

    path = Path(file_obj.storage_path)
    if not path.is_file():
        raise APIError(
            ErrorCode.AUDIT_EXPORT_INTEGRITY_ERROR,
            "报表导出文件不存在或已损坏",
            details={"runId": str(run_row.id), "reason": "missing"},
            status_code=409,
        )
    content = path.read_bytes()
    actual_digest = hashlib.sha256(content).hexdigest()
    if actual_digest != file_obj.sha256:
        raise APIError(
            ErrorCode.AUDIT_EXPORT_INTEGRITY_ERROR,
            "报表导出文件完整性校验失败",
            details={
                "runId": str(run_row.id),
                "expectedSha256": file_obj.sha256,
                "actualSha256": actual_digest,
                "reason": "hash_mismatch",
            },
            status_code=409,
        )

    audit_entry = DefaultAuditRecorder(session).record(
        principal=principal,
        entity="Report",
        action="Report.read_runs_export",
        diff={
            "reportId": str(report_row.id),
            "runId": str(run_row.id),
            "fileId": str(file_obj.id),
            "containsSensitive": bool(run_row.contains_sensitive),
            "rowCount": int(run_row.row_count),
            "status": "exported",
        },
        request_id=request_id,
    )
    if run_row.contains_sensitive:
        session.add(
            AuditAlert(
                id=uuid4(),
                kind="sensitive_report_export",
                status="open",
                detail_json={
                    "reportId": str(report_row.id),
                    "reportName": report_row.name,
                    "sourceEntity": report_row.source_entity,
                    "runId": str(run_row.id),
                    "fileId": str(file_obj.id),
                    "rowCount": int(run_row.row_count),
                    "exportedBy": str(caller_id),
                },
                audit_log_id=audit_entry.id,
                created_at=_utc_now(),
                resolved_at=None,
                resolved_by=None,
            )
        )
    session.flush()
    return content, f"report-{run_row.id}.csv"


__all__ = [
    "COST_SENSITIVE_FIELDS",
    "ENTITY_FIELD_WHITELIST",
    "FieldKind",
    "ReportColumnInput",
    "ReportCreateInput",
    "ReportFieldSpec",
    "ReportFilterInput",
    "ReportRunInput",
    "create_report",
    "export_report_run",
    "get_report",
    "list_reports",
    "report_detail_dict",
    "run_report",
]
