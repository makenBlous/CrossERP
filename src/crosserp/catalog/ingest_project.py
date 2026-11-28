"""导入批次投射与替代重放。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, ValidationError
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.catalog.cost import create_cost, require_sku_store
from crosserp.catalog.sku import update_sku
from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE
from crosserp.core.money import to_amount_minor
from crosserp.db.schema import (
    CleansingIssue,
    EntityEvent,
    FreightCheck,
    ImportBatch,
    IngestProjection,
    MappingRule,
    OrderException,
    RawRow,
    SalesOrder,
    SalesOrderLine,
    Shipment,
    Sku,
    SkuMapping,
    TrackingEvent,
    Warehouse,
)
from crosserp.iam.scope import AllStores, store_contains, warehouse_contains
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.logi.freight import (
    compute_expected_freight_for_shipment,
    ensure_freight_check_baseline_version,
    freight_check_dict,
)
from crosserp.logi.tracking import (
    ensure_tracking_baseline_version,
    normalize_tracking_tags,
    tracking_event_dict,
)
from crosserp.ontology.catalog import OntologyCatalog, load_catalog
from crosserp.platform.dispatcher import RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.principal import Principal

_CATALOG = load_catalog()
# Sku.create 会写入 store_id. 本体属性列表没有 storeId.
_STORE_DIMENSION_ENTITIES = frozenset({"Sku"})
_MONEY_ENTITIES = frozenset({"SkuCost", "Settlement", "Voucher", "OpeningBatch"})
_SALES_ORDER_STATUSES = frozenset(
    {"pending", "shipped", "cancelled", "partially_refunded", "closed"}
)
_KNOWN_FULFILLMENTS = frozenset({"FBA", "FBM", "Merchant"})
_PROJECTION_EXCEPTION_KINDS = frozenset({"sku_unmapped", "qty_mismatch", "fulfillment_unknown"})


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ProjectionSpec(_StrictModel):
    entity: str = Field(min_length=1)
    action: str = Field(min_length=1)
    fields: dict[str, str] = Field(default_factory=dict)


class MappingRuleBody(_StrictModel):
    """投射使用的、已验证映射规则结构。"""

    required: list[str] = Field(default_factory=list)
    amount_fields: list[str] = Field(default_factory=list, alias="amountFields")
    period_field: str | None = Field(default=None, alias="periodField")
    direction_field: str | None = Field(default=None, alias="directionField")
    columns: dict[str, str] = Field(default_factory=dict)
    projection: ProjectionSpec


class _RawProjectionPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="allow")

    data: dict[str, Any] | None = Field(default=None)


class _SkuCreatePayload(_StrictModel):
    model_config = ConfigDict(strict=True, extra="allow")

    id: str | None = Field(default=None)
    store_id: str = Field(alias="storeId", min_length=1)
    platform_sku: str = Field(alias="platformSku", min_length=1)
    internal_sku: str = Field(alias="internalSku", min_length=1)
    title: str
    active: bool


class _SkuCostScopePayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    internal_sku: str = Field(alias="internalSku", min_length=1, max_length=128)


class _UnitCostPayload(_StrictModel):
    amount_minor: int = Field(alias="amountMinor")
    currency: str = Field(min_length=1, max_length=16)


class _SkuCostCreatePayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    internal_sku: str = Field(alias="internalSku", min_length=1, max_length=128)
    period: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")
    unit_cost: _UnitCostPayload = Field(alias="unitCost")
    source: Literal["purchase", "landed", "manual"]


class _SalesOrderLinePayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    id: StrictStr | None = Field(default=None)
    line_no: StrictInt | None = Field(default=None, alias="lineNo", ge=1)
    internal_sku: StrictStr = Field(alias="internalSku", min_length=1, max_length=128)
    title: StrictStr = Field(default="", max_length=255)
    qty: StrictInt
    unit_price: _UnitCostPayload | None = Field(default=None, alias="unitPrice")


class _SalesOrderProjectionPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    id: StrictStr = Field(min_length=1)
    store_id: StrictStr = Field(alias="storeId", min_length=1)
    order_no: StrictStr = Field(alias="orderNo", min_length=1, max_length=128)
    ordered_at: StrictStr | None = Field(default=None, alias="orderedAt")
    status: StrictStr = Field(default="pending")
    fulfillment: StrictStr = Field(default="Merchant", min_length=1, max_length=32)
    warehouse_id: StrictStr | None = Field(default=None, alias="warehouseId")
    tracking_no: StrictStr | None = Field(default=None, alias="trackingNo", max_length=128)
    shipped_at: StrictStr | None = Field(default=None, alias="shippedAt")
    refund: _UnitCostPayload | None = Field(default=None)
    currency: StrictStr | None = Field(default=None, min_length=3, max_length=8)
    customer_id: StrictStr | None = Field(default=None, alias="customerId")
    opportunity_id: StrictStr | None = Field(default=None, alias="opportunityId")
    shipment_id: StrictStr | None = Field(default=None, alias="shipmentId")
    buyer_name: StrictStr | None = Field(default=None, alias="buyerName", max_length=255)
    buyer_email: StrictStr | None = Field(default=None, alias="buyerEmail", max_length=255)
    lines: list[_SalesOrderLinePayload] | None = Field(default=None)
    expected_total_qty: StrictInt | None = Field(default=None, alias="expectedTotalQty")
    qty_mismatch: StrictBool = Field(default=False, alias="qtyMismatch")
    exception_codes: list[StrictStr] = Field(default_factory=list, alias="exceptionCodes")


class _TrackingEventProjectionPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    id: StrictStr | None = Field(default=None)
    shipment_id: StrictStr = Field(alias="shipmentId", min_length=1)
    at: StrictStr = Field(min_length=1)
    status: StrictStr = Field(min_length=1, max_length=64)
    location: StrictStr = Field(default="", max_length=255)
    tags: list[StrictStr] = Field(default_factory=list, max_length=20)


class _FreightMoneyPayload(_StrictModel):
    amount_minor: StrictInt = Field(alias="amountMinor", ge=0)
    currency: StrictStr = Field(pattern=r"^[A-Z]{3}$")


class _FreightCheckProjectionPayload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    id: StrictStr | None = Field(default=None)
    shipment_id: StrictStr = Field(alias="shipmentId", min_length=1)
    billed: _FreightMoneyPayload


class _ProjectionResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="allow")

    posted: bool = Field(default=False)
    undo: dict[str, Any] | None = Field(default=None)


@dataclass(frozen=True)
class _ActionDefinition:
    permission: str
    risk_tier: RiskTier
    money: bool
    dispatch_action: str
    dispatch_permission: str


def _build_action_definitions(catalog: OntologyCatalog) -> dict[tuple[str, str], _ActionDefinition]:
    """从本体目录读取命令动作, 并追加 SalesOrder/TrackingEvent/FreightCheck 投射定义."""
    definitions: dict[tuple[str, str], _ActionDefinition] = {}
    for action_def in catalog.actions:
        if action_def.kind != "命令":
            continue
        permission = (
            action_def.permission[0]
            if type(action_def.permission) is tuple
            else str(action_def.permission)
        )
        definitions[(action_def.entity, action_def.id)] = _ActionDefinition(
            permission=permission,
            risk_tier=RiskTier(action_def.risk_tier),
            money=action_def.entity in _MONEY_ENTITIES,
            dispatch_action=action_def.id,
            dispatch_permission=permission,
        )
    sales_order_def = _ActionDefinition(
        permission="sales_order:write",
        risk_tier=RiskTier.MEDIUM,
        money=False,
        dispatch_action="IngestBatch.project",
        dispatch_permission="integration:import",
    )
    definitions[("SalesOrder", "IngestBatch.project")] = sales_order_def
    definitions[("SalesOrder", "SalesOrder.ingest")] = sales_order_def
    tracking_def = _ActionDefinition(
        permission="shipment:write",
        risk_tier=RiskTier.MEDIUM,
        money=False,
        dispatch_action="IngestBatch.project",
        dispatch_permission="integration:import",
    )
    definitions[("TrackingEvent", "IngestBatch.project")] = tracking_def
    definitions[("TrackingEvent", "TrackingEvent.ingest")] = tracking_def
    freight_def = _ActionDefinition(
        permission="shipment:write",
        risk_tier=RiskTier.MEDIUM,
        money=False,
        dispatch_action="IngestBatch.project",
        dispatch_permission="integration:import",
    )
    definitions[("FreightCheck", "IngestBatch.project")] = freight_def
    definitions[("FreightCheck", "FreightCheck.billed")] = freight_def
    return definitions


_ACTION_DEFINITIONS: dict[tuple[str, str], _ActionDefinition] = _build_action_definitions(_CATALOG)
_ACTION_PERMISSIONS = {
    action: definition.permission for (_entity, action), definition in _ACTION_DEFINITIONS.items()
}


def project_batch(
    session: Session,
    batch_id: UUID,
    *,
    principal: Principal,
    permission_service: Any,
    request_id: str | None,
    idempotency_key: str | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        raise not_found(message="导入批次不存在")
    if batch.status == "projected":
        rows = list(
            session.scalars(select(IngestProjection).where(IngestProjection.batch_id == batch.id))
        )
        replayed = _project_result(batch, rows)
        replayed["before"] = {
            "status": batch.status,
            "version": batch.version,
            "projectedCount": batch.projected_count,
            "counts": batch.counts_json,
        }
        return replayed
    if batch.status != "cleansed":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "只有已清洗批次可以投射")
    before = {
        "status": batch.status,
        "version": batch.version,
        "projectedCount": batch.projected_count,
        "counts": batch.counts_json,
    }
    rule = session.scalar(
        select(MappingRule).where(MappingRule.rule_version == batch.mapping_rule_version)
    )
    if rule is None or not rule.verified:
        raise APIError(ErrorCode.UNVERIFIED_RULE_VERSION, "批次绑定的映射规则未核实")
    rule_body = _parse_rule_body(rule.body_json)
    issue_rows = set(
        session.scalars(
            select(CleansingIssue.raw_record_id).where(
                CleansingIssue.batch_id == batch.id, CleansingIssue.status == "open"
            )
        )
    )
    raw_rows = list(
        session.scalars(select(RawRow).where(RawRow.batch_id == batch.id).order_by(RawRow.row_no))
    )
    projections: list[IngestProjection] = []
    dispatcher = make_action_dispatcher(
        session, permission_service, undo_restore=CATALOG_UNDO_RESTORE
    )
    for raw in raw_rows:
        if raw.id in issue_rows:
            continue
        entity, action, data = _projection_spec(rule_body, raw.payload_json)
        definition = _ACTION_DEFINITIONS.get((entity, action))
        if definition is None:
            raise APIError(ErrorCode.VALIDATION_ERROR, "映射规则包含未登记的实体动作")
        permission_service.require(principal, definition.permission)
        if entity == "FreightCheck" and action in {"FreightCheck.billed", "IngestBatch.project"}:
            matched_shipment = _resolve_freight_shipment(session, data)
            if matched_shipment is None:
                session.add(
                    CleansingIssue(
                        id=uuid4(),
                        batch_id=batch.id,
                        raw_record_id=raw.id,
                        row_no=raw.row_no,
                        kind="unmatched_shipment",
                        field="shipmentId",
                        message="运费账单未匹配到已有头程运单",
                        status="open",
                        money_impact=True,
                        version=1,
                        created_at=datetime.now(UTC),
                    )
                )
                session.flush()
                batch.quarantined_count += 1
                issue_rows.add(raw.id)
                continue
            entity_id = _resolve_freight_entity_id(session, matched_shipment.id, data)
        else:
            entity_id = _entity_id(data)
        _require_projection_scope(
            session, permission_service, principal, entity, action, entity_id, data
        )
        existing = session.scalar(
            select(IngestProjection).where(
                IngestProjection.batch_id == batch.id,
                IngestProjection.raw_record_id == raw.id,
                IngestProjection.rule_version == rule.rule_version,
                IngestProjection.action_id == action,
            )
        )
        if existing is not None:
            projections.append(existing)
            continue
        row_key = f"{idempotency_key}:{raw.id}" if idempotency_key else None

        def work(
            entity_name: str = entity,
            action_name: str = action,
            target_id: str = entity_id,
            row_data: dict[str, Any] = data,
            money_value: bool = definition.money,
        ) -> dict[str, Any]:
            return _apply_projection(
                session,
                principal,
                permission_service,
                entity_name,
                action_name,
                target_id,
                row_data,
                money_value,
            )

        result = cast(
            dict[str, Any],
            dispatcher.dispatch(
                principal=principal,
                permission=definition.dispatch_permission,
                risk_tier=definition.risk_tier,
                action=definition.dispatch_action,
                entity=entity,
                entity_id=entity_id,
                payload=data,
                idempotency_key=row_key,
                source_batch_id=batch.id,
                source_raw_row_id=raw.id,
                source_file=batch.file_name,
                source_rule_version=rule.rule_version,
                request_id=request_id,
                business_action=work,
            ),
        )
        item = IngestProjection(
            id=uuid4(),
            batch_id=batch.id,
            raw_record_id=raw.id,
            rule_version=rule.rule_version,
            entity_type=entity,
            entity_id=entity_id,
            action_id=action,
            status=str(result["status"]),
            result_json=result,
            undo_payload_json=result["undo"] if "undo" in result else None,  # noqa: SIM401
            created_at=datetime.now(UTC),
        )
        session.add(item)
        session.flush()
        projections.append(item)
    batch.projected_count = sum(
        1 for row in projections if row.status in {"projected", "created", "succeeded", "effective"}
    )
    batch.status = "projected"
    batch.version += 1
    batch.counts_json = {
        "landed": batch.landed_count,
        "valid": batch.valid_count,
        "duplicate": batch.duplicate_count,
        "quarantined": batch.quarantined_count,
        "projected": batch.projected_count,
    }
    projected = _project_result(batch, projections)
    after = {
        "status": batch.status,
        "version": batch.version,
        "projectedCount": batch.projected_count,
        "counts": batch.counts_json,
    }
    return {**projected, **action_audit(before=before, after=after)}


def supersede_batch(
    session: Session,
    old_batch_id: UUID,
    *,
    new_batch_id: UUID,
    principal: Principal,
) -> dict[str, Any]:
    old = session.get(ImportBatch, old_batch_id)
    new = session.get(ImportBatch, new_batch_id)
    if old is None or new is None:
        raise not_found(message="导入批次不存在")
    if old.status != "projected":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "只有已投射批次可以替代")
    if new.status not in {"cleansed", "projected"}:
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "替代批次必须已清洗或已投射")
    rows = list(
        session.scalars(
            select(IngestProjection).where(
                IngestProjection.batch_id == old.id, IngestProjection.compensated.is_(False)
            )
        )
    )
    now = datetime.now(UTC)
    for row in rows:
        result = _ProjectionResult.model_validate(row.result_json)
        session.add(
            EntityEvent(
                id=uuid4(),
                event_type="ingest_batch.projection.compensated",
                entity_type=row.entity_type,
                entity_id=row.entity_id,
                action_id="IngestBatch.supersede",
                payload_json={
                    "oldBatchId": str(old.id),
                    "newBatchId": str(new.id),
                    "entityType": row.entity_type,
                    "entityId": row.entity_id,
                    "redLetter": result.posted,
                    "undo": row.undo_payload_json,
                },
                created_at=now,
            )
        )
        row.compensated = True
        row.compensated_at = now
    before = {"status": old.status, "version": old.version}
    old.status = "superseded"
    old.version += 1
    new.supersedes_id = old.id
    new.version += 1
    after = {
        "id": str(old.id),
        "status": old.status,
        "version": old.version,
        "newBatchId": str(new.id),
        "compensated": len(rows),
    }
    return {
        **after,
        **action_audit(before=before, after=after),
        "undo": {"action": "IngestBatch.project", "batchId": str(old.id)},
    }


def _parse_rule_body(value: Any) -> MappingRuleBody:
    try:
        return MappingRuleBody.model_validate(value)
    except ValidationError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "映射规则结构无效",
            details={"errors": exc.errors()},
        ) from exc


def _projection_spec(rule_body: MappingRuleBody, payload: Any) -> tuple[str, str, dict[str, Any]]:
    try:
        source = _RawProjectionPayload.model_validate(payload)
    except ValidationError as exc:
        raise APIError(
            ErrorCode.VALIDATION_ERROR,
            "原始记录结构无效",
            details={"errors": exc.errors()},
        ) from exc
    data = (
        dict(source.data)
        if source.data is not None
        else dict(cast(dict[str, Any], source.model_extra))
    )
    mapped = dict(data)
    for target, source_name in rule_body.projection.fields.items():
        if source_name not in data:
            raise APIError(ErrorCode.VALIDATION_ERROR, f"原始记录缺少字段: {source_name}")
        mapped[target] = data[source_name]
    return rule_body.projection.entity, rule_body.projection.action, mapped


def _entity_has_store_dimension(entity: str) -> bool:
    if entity in _STORE_DIMENSION_ENTITIES:
        return True
    if entity not in _CATALOG.entity_by_id:
        raise APIError(ErrorCode.VALIDATION_ERROR, "映射规则包含未登记的实体")
    properties = _CATALOG.entity_by_id[entity].properties
    return any(item.split(":", 1)[0].strip() == "storeId" for item in properties)


def _entity_id(data: dict[str, Any]) -> str:
    if "id" not in data or type(data["id"]) is not str or data["id"] == "":
        raise APIError(ErrorCode.VALIDATION_ERROR, "投射缺少 id")
    return data["id"]


def _assert_not_transit_warehouse(session: Session, warehouse_id: UUID) -> None:
    if warehouse_id == TRANSIT_WAREHOUSE_ID:
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "销售订单不得指定系统在途仓",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    wh_row = session.get(Warehouse, warehouse_id)
    if wh_row is not None and wh_row.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "销售订单不得指定在途类型仓库",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )


def _require_sales_order_scope(
    session: Session,
    permission_service: Any,
    principal: Principal,
    store_scope: AllStores | frozenset[UUID],
    entity_id: str,
    data: dict[str, Any],
) -> None:
    """SalesOrder 投射双维范围检验: 店铺必检; 始终校验仓库维度, 含 warehouseId 时禁 transit."""
    wh_scope = permission_service.warehouse_scope(principal, "SalesOrder")
    if "storeId" not in data or type(data["storeId"]) is not str or data["storeId"] == "":
        raise APIError(ErrorCode.VALIDATION_ERROR, "SalesOrder 投射缺少 storeId")
    try:
        store_id = UUID(data["storeId"])
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "storeId 无效") from exc
    if not store_contains(store_scope, store_id):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出店铺数据范围",
            details={"entity": "SalesOrder", "storeId": str(store_id)},
        )
    if "warehouseId" in data and data["warehouseId"] is not None and data["warehouseId"] != "":
        if type(data["warehouseId"]) is not str:
            raise APIError(ErrorCode.VALIDATION_ERROR, "warehouseId 无效")
        try:
            warehouse_id = UUID(data["warehouseId"])
        except ValueError as exc:
            raise APIError(ErrorCode.VALIDATION_ERROR, "warehouseId 无效") from exc
        _assert_not_transit_warehouse(session, warehouse_id)
        if not warehouse_contains(wh_scope, warehouse_id):
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED,
                "超出仓库数据范围",
                details={"entity": "SalesOrder", "warehouseId": str(warehouse_id)},
            )
    try:
        order_uuid = UUID(entity_id)
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "SalesOrder id 无效") from exc
    existing_order = session.get(SalesOrder, order_uuid)
    if existing_order is not None:
        if not store_contains(store_scope, existing_order.store_id):
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED,
                "超出店铺数据范围",
                details={"entity": "SalesOrder", "storeId": str(existing_order.store_id)},
            )
        if existing_order.warehouse_id is not None and not warehouse_contains(
            wh_scope, existing_order.warehouse_id
        ):
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED,
                "超出仓库数据范围",
                details={"entity": "SalesOrder", "warehouseId": str(existing_order.warehouse_id)},
            )


def _require_tracking_event_scope(
    session: Session,
    permission_service: Any,
    principal: Principal,
    entity_id: str,
    data: dict[str, Any],
) -> None:
    """TrackingEvent 投射范围检验: 校验双仓 warehouse_scope 与目标 Shipment 存在性."""
    wh_scope = permission_service.warehouse_scope(principal, "TrackingEvent")
    try:
        event_uuid = UUID(entity_id)
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "TrackingEvent id 无效") from exc
    if "shipmentId" not in data or type(data["shipmentId"]) is not str or data["shipmentId"] == "":
        raise APIError(ErrorCode.VALIDATION_ERROR, "TrackingEvent 投射缺少 shipmentId")
    try:
        shipment_id = UUID(data["shipmentId"])
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "shipmentId 无效") from exc
    shipment = session.get(Shipment, shipment_id)
    if shipment is None:
        raise not_found(message="头程运单不存在")
    if not (
        warehouse_contains(wh_scope, shipment.origin_warehouse_id)
        and warehouse_contains(wh_scope, shipment.destination_warehouse_id)
    ):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出仓库数据范围",
            details={
                "entity": "TrackingEvent",
                "originWarehouseId": str(shipment.origin_warehouse_id),
                "destinationWarehouseId": str(shipment.destination_warehouse_id),
            },
        )
    existing_event = session.get(TrackingEvent, event_uuid)
    if existing_event is not None:
        existing_shipment = session.get(Shipment, existing_event.shipment_id)
        if existing_shipment is not None and not (
            warehouse_contains(wh_scope, existing_shipment.origin_warehouse_id)
            and warehouse_contains(wh_scope, existing_shipment.destination_warehouse_id)
        ):
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED,
                "超出仓库数据范围",
                details={
                    "entity": "TrackingEvent",
                    "originWarehouseId": str(existing_shipment.origin_warehouse_id),
                    "destinationWarehouseId": str(existing_shipment.destination_warehouse_id),
                },
            )
        ensure_tracking_baseline_version(session, existing_event)


def _resolve_freight_shipment(session: Session, data: dict[str, Any]) -> Shipment | None:
    shipment_uuid = cast(UUID | None, None)
    if "shipmentId" in data and type(data["shipmentId"]) is str:
        raw_shipment_id = data["shipmentId"].strip()
        if raw_shipment_id != "":
            try:
                shipment_uuid = UUID(raw_shipment_id)
            except ValueError:
                shipment_uuid = None
    return None if shipment_uuid is None else session.get(Shipment, shipment_uuid)


def _resolve_freight_entity_id(session: Session, shipment_id: UUID, data: dict[str, Any]) -> str:
    existing_fc = session.scalar(
        select(FreightCheck).where(FreightCheck.shipment_id == shipment_id)
    )
    if existing_fc is not None:
        return str(existing_fc.id)
    if "id" in data and data["id"] is not None and data["id"] != "":
        if type(data["id"]) is not str:
            raise APIError(ErrorCode.VALIDATION_ERROR, "FreightCheck id 无效")
        try:
            return str(UUID(data["id"].strip()))
        except ValueError as exc:
            raise APIError(ErrorCode.VALIDATION_ERROR, "FreightCheck id 无效") from exc
    return str(uuid4())


def _require_freight_check_scope(
    session: Session,
    permission_service: Any,
    principal: Principal,
    entity_id: str,
    data: dict[str, Any],
) -> None:
    """FreightCheck 投射范围检验: 校验双仓 warehouse_scope 与基线版本."""
    wh_scope = permission_service.warehouse_scope(principal, "FreightCheck")
    try:
        check_uuid = UUID(entity_id)
        shipment_id = UUID(str(data["shipmentId"]).strip())
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "FreightCheck 投射标识无效") from exc
    shipment = session.get(Shipment, shipment_id)
    if shipment is None:
        raise not_found(message="头程运单不存在")
    if not (
        warehouse_contains(wh_scope, shipment.origin_warehouse_id)
        and warehouse_contains(wh_scope, shipment.destination_warehouse_id)
    ):
        raise APIError(
            ErrorCode.DATA_SCOPE_DENIED,
            "超出仓库数据范围",
            details={
                "entity": "FreightCheck",
                "originWarehouseId": str(shipment.origin_warehouse_id),
                "destinationWarehouseId": str(shipment.destination_warehouse_id),
            },
            status_code=403,
        )
    existing_fc = session.get(FreightCheck, check_uuid)
    if existing_fc is not None:
        ensure_freight_check_baseline_version(session, existing_fc)


def _require_projection_scope(
    session: Session,
    permission_service: Any,
    principal: Principal,
    entity: str,
    action: str,
    entity_id: str,
    data: dict[str, Any],
) -> None:
    scope = permission_service.store_scope(principal, entity)
    if entity == "SalesOrder":
        _require_sales_order_scope(session, permission_service, principal, scope, entity_id, data)
        return
    if entity == "TrackingEvent":
        _require_tracking_event_scope(session, permission_service, principal, entity_id, data)
        return
    if entity == "FreightCheck":
        _require_freight_check_scope(session, permission_service, principal, entity_id, data)
        return
    missing_store = (
        "storeId" not in data or type(data["storeId"]) is not str or data["storeId"] == ""
    )
    if missing_store:
        if entity == "SkuCost":
            try:
                cost_scope = _SkuCostScopePayload.model_validate(data)
            except ValidationError as exc:
                raise APIError(ErrorCode.VALIDATION_ERROR, "SkuCost 缺少有效 internalSku") from exc
            require_sku_store(session, principal, permission_service, cost_scope.internal_sku)
            return
        if entity == "Sku" and action == "Sku.update":
            try:
                sku_uuid = UUID(entity_id)
            except ValueError as exc:
                raise APIError(ErrorCode.VALIDATION_ERROR, "Sku.update id 无效") from exc
            row = session.get(Sku, sku_uuid)
            if row is None:
                raise not_found(message="SKU 不存在")
            if isinstance(scope, AllStores) or (row.store_id is not None and row.store_id in scope):
                return
            raise APIError(
                ErrorCode.DATA_SCOPE_DENIED,
                "超出店铺数据范围",
                details={"entity": entity, "storeId": str(row.store_id) if row.store_id else None},
            )
        if _entity_has_store_dimension(entity):
            raise APIError(ErrorCode.VALIDATION_ERROR, "店铺维度实体缺少 storeId")
        return
    try:
        store_id = UUID(data["storeId"])
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "storeId 无效") from exc
    if isinstance(scope, AllStores) or store_id in scope:
        return
    raise APIError(
        ErrorCode.DATA_SCOPE_DENIED,
        "超出店铺数据范围",
        details={"entity": entity, "storeId": str(store_id)},
    )


def _parse_optional_uuid(raw: str | None, field_name: str) -> UUID | None:
    if raw is not None and raw != "":
        try:
            return UUID(raw)
        except ValueError as exc:
            raise APIError(ErrorCode.VALIDATION_ERROR, f"{field_name} 无效") from exc
    return None


def _parse_iso_datetime(raw: str, field_name: str) -> datetime:
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, f"{field_name} 时间格式无效") from exc
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise APIError(ErrorCode.VALIDATION_ERROR, f"{field_name} 必须带时区")
    return dt.astimezone(UTC)


def _sales_order_snapshot(order: SalesOrder) -> dict[str, Any]:
    return {
        "id": str(order.id),
        "storeId": str(order.store_id),
        "orderNo": order.order_no,
        "orderedAt": order.ordered_at.astimezone(UTC).isoformat(),
        "status": order.status,
        "fulfillment": order.fulfillment,
        "warehouseId": None if order.warehouse_id is None else str(order.warehouse_id),
        "trackingNo": order.tracking_no,
        "shippedAt": None
        if order.shipped_at is None
        else order.shipped_at.astimezone(UTC).isoformat(),
        "refund": {
            "amountMinor": to_amount_minor(order.refund_amount_minor),
            "currency": order.currency,
        },
        "version": order.version,
    }


def _detect_sales_order_exceptions(
    session: Session,
    store_id: UUID,
    payload: _SalesOrderProjectionPayload,
) -> list[str]:
    """检测 SalesOrder 投射闭集异常码: sku_unmapped / qty_mismatch / fulfillment_unknown."""
    detected: list[str] = []
    for code in payload.exception_codes:
        if code not in _PROJECTION_EXCEPTION_KINDS:
            raise APIError(ErrorCode.VALIDATION_ERROR, f"未知订单异常码: {code}")
        if code not in detected:
            detected.append(code)

    if payload.fulfillment not in _KNOWN_FULFILLMENTS and "fulfillment_unknown" not in detected:
        detected.append("fulfillment_unknown")

    lines = payload.lines
    if lines is not None:
        has_bad_qty = any(line.qty <= 0 for line in lines)
        total_qty = sum(line.qty for line in lines)
        qty_mismatch = (
            payload.qty_mismatch
            or has_bad_qty
            or (payload.expected_total_qty is not None and total_qty != payload.expected_total_qty)
        )
        if qty_mismatch and "qty_mismatch" not in detected:
            detected.append("qty_mismatch")

        for line in lines:
            sku_hit = session.scalar(
                select(Sku.id).where(
                    Sku.internal_sku == line.internal_sku,
                    Sku.active.is_(True),
                    or_(Sku.store_id == store_id, Sku.store_id.is_(None)),
                )
            )
            if sku_hit is not None:
                continue
            mapping_hit = session.scalar(
                select(SkuMapping.id).where(
                    SkuMapping.store_id == store_id,
                    SkuMapping.internal_sku == line.internal_sku,
                    SkuMapping.state == "confirmed",
                )
            )
            if mapping_hit is None:
                if "sku_unmapped" not in detected:
                    detected.append("sku_unmapped")
                break
    elif payload.qty_mismatch and "qty_mismatch" not in detected:
        detected.append("qty_mismatch")

    return detected


def _apply_sales_order_projection(
    session: Session,
    principal: Principal,
    action: str,
    entity_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    try:
        payload = _SalesOrderProjectionPayload.model_validate(data)
        entity_uuid = UUID(entity_id)
        store_id = UUID(payload.store_id)
    except (ValidationError, ValueError) as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "SalesOrder 投射数据无效") from exc

    if payload.status not in _SALES_ORDER_STATUSES:
        raise APIError(ErrorCode.VALIDATION_ERROR, f"SalesOrder 状态无效: {payload.status}")

    warehouse_id = _parse_optional_uuid(payload.warehouse_id, "warehouseId")
    if warehouse_id is not None:
        _assert_not_transit_warehouse(session, warehouse_id)
    customer_id = _parse_optional_uuid(payload.customer_id, "customerId")
    opportunity_id = _parse_optional_uuid(payload.opportunity_id, "opportunityId")
    shipment_id = _parse_optional_uuid(payload.shipment_id, "shipmentId")

    now = datetime.now(UTC)
    ordered_at = (
        now if payload.ordered_at is None else _parse_iso_datetime(payload.ordered_at, "orderedAt")
    )
    shipped_at = (
        None if payload.shipped_at is None else _parse_iso_datetime(payload.shipped_at, "shippedAt")
    )
    currency = "CNY" if payload.currency is None else payload.currency.upper()
    refund_decimal = Decimal("0.0000")
    if payload.refund is not None:
        if payload.refund.currency != payload.refund.currency.upper():
            raise APIError(ErrorCode.VALIDATION_ERROR, "currency 必须是大写 ISO 代码")
        currency = payload.refund.currency
        refund_decimal = Decimal(payload.refund.amount_minor).scaleb(-4)

    order = session.get(SalesOrder, entity_uuid)
    by_key = session.scalar(
        select(SalesOrder).where(
            SalesOrder.store_id == store_id,
            SalesOrder.order_no == payload.order_no,
        )
    )
    if order is None and by_key is not None:
        raise APIError(
            ErrorCode.CONFLICT_VERSION,
            "同店铺订单号已存在且实体 ID 不一致",
            details={"existingId": str(by_key.id), "orderNo": payload.order_no},
        )

    provenance = {
        "actionId": action,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": str(principal.user_id) if principal.user_id else None,
        "onBehalfOf": str(principal.on_behalf_of) if principal.on_behalf_of else None,
    }

    if order is None:
        before: dict[str, Any] = {"storeId": str(store_id), "exists": False}
        order = SalesOrder(
            id=entity_uuid,
            store_id=store_id,
            order_no=payload.order_no,
            ordered_at=ordered_at,
            status=payload.status,
            fulfillment=payload.fulfillment,
            warehouse_id=warehouse_id,
            tracking_no=payload.tracking_no,
            shipped_at=shipped_at,
            refund_amount_minor=refund_decimal,
            currency=currency,
            customer_id=customer_id,
            opportunity_id=opportunity_id,
            shipment_id=shipment_id,
            buyer_name=payload.buyer_name,
            buyer_email=payload.buyer_email,
            provenance_json=provenance,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(order)
        session.flush()
        result_status = "created"
    else:
        before = {**_sales_order_snapshot(order), "exists": True}
        order.status = payload.status
        order.fulfillment = payload.fulfillment
        if payload.ordered_at is not None:
            order.ordered_at = ordered_at
        if payload.warehouse_id is not None:
            order.warehouse_id = warehouse_id
        if payload.tracking_no is not None:
            order.tracking_no = payload.tracking_no
        if payload.shipped_at is not None:
            order.shipped_at = shipped_at
        if payload.refund is not None:
            order.refund_amount_minor = refund_decimal
            order.currency = currency
        elif payload.currency is not None:
            order.currency = currency
        if payload.customer_id is not None:
            order.customer_id = customer_id
        if payload.opportunity_id is not None:
            order.opportunity_id = opportunity_id
        if payload.shipment_id is not None:
            order.shipment_id = shipment_id
        if payload.buyer_name is not None:
            order.buyer_name = payload.buyer_name
        if payload.buyer_email is not None:
            order.buyer_email = payload.buyer_email
        order.provenance_json = provenance
        order.version += 1
        order.updated_at = now
        session.flush()
        result_status = "succeeded"

    if payload.lines is not None:
        session.execute(delete(SalesOrderLine).where(SalesOrderLine.order_id == order.id))
        for index, line_item in enumerate(payload.lines, start=1):
            line_id = (
                uuid4()
                if line_item.id is None
                else cast(UUID, _parse_optional_uuid(line_item.id, "line.id"))
            )
            line_no = index if line_item.line_no is None else line_item.line_no
            if line_item.unit_price is None:
                unit_price_decimal = None
                line_currency = currency
            else:
                if line_item.unit_price.currency != line_item.unit_price.currency.upper():
                    raise APIError(ErrorCode.VALIDATION_ERROR, "currency 必须是大写 ISO 代码")
                unit_price_decimal = Decimal(line_item.unit_price.amount_minor).scaleb(-4)
                line_currency = line_item.unit_price.currency
            session.add(
                SalesOrderLine(
                    id=line_id,
                    order_id=order.id,
                    line_no=line_no,
                    internal_sku=line_item.internal_sku,
                    title=line_item.title,
                    qty=line_item.qty,
                    unit_price_amount=unit_price_decimal,
                    currency=line_currency,
                )
            )
        session.flush()

    exception_kinds = _detect_sales_order_exceptions(session, store_id, payload)
    for kind in exception_kinds:
        existing_exc = session.scalar(
            select(OrderException).where(
                OrderException.order_id == order.id,
                OrderException.kind == kind,
                OrderException.status == "open",
            )
        )
        if existing_exc is None:
            session.add(
                OrderException(
                    id=uuid4(),
                    order_id=order.id,
                    store_id=order.store_id,
                    warehouse_id=order.warehouse_id,
                    kind=kind,
                    status="open",
                    tags_json=[],
                    resolution_note=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
    session.flush()

    after = {**_sales_order_snapshot(order), "exceptions": exception_kinds}
    return {
        "id": str(order.id),
        "status": result_status,
        "orderStatus": order.status,
        "version": order.version,
        "exceptions": exception_kinds,
        **action_audit(before=before, after=after),
    }


def _apply_tracking_event_projection(
    session: Session,
    principal: Principal,
    action: str,
    entity_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    try:
        payload = _TrackingEventProjectionPayload.model_validate(data)
        entity_uuid = UUID(entity_id)
        shipment_uuid = UUID(payload.shipment_id)
    except (ValidationError, ValueError) as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "TrackingEvent 投射数据无效") from exc

    if payload.id is not None and payload.id != entity_id:
        raise APIError(ErrorCode.VALIDATION_ERROR, "TrackingEvent id 与目标标识不一致")
    cleaned_status = payload.status.strip()
    if not cleaned_status:
        raise APIError(ErrorCode.VALIDATION_ERROR, "TrackingEvent status 不能为空")
    occurred_at = _parse_iso_datetime(payload.at, "at")
    normalized_tags = normalize_tracking_tags(list(payload.tags))

    shipment = session.get(Shipment, shipment_uuid)
    if shipment is None:
        raise not_found(message="头程运单不存在")

    old_last_tracking = (
        None
        if shipment.last_tracking_at is None
        else shipment.last_tracking_at.astimezone(UTC).isoformat()
    )
    old_shipment_version = int(shipment.version)
    now = datetime.now(UTC)
    provenance = {
        "actionId": action,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": str(principal.user_id) if principal.user_id else None,
        "onBehalfOf": str(principal.on_behalf_of) if principal.on_behalf_of else None,
    }

    row = session.get(TrackingEvent, entity_uuid)
    if row is None:
        before: dict[str, Any] = {
            "exists": False,
            "shipmentId": str(shipment.id),
            "shipmentLastTrackingAt": old_last_tracking,
            "shipmentVersion": old_shipment_version,
        }
        row = TrackingEvent(
            id=entity_uuid,
            shipment_id=shipment.id,
            occurred_at=occurred_at,
            status=cleaned_status,
            location=payload.location.strip(),
            tags_json=normalized_tags,
            provenance_json=provenance,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        result_status = "created"
    else:
        before = {
            **tracking_event_dict(row),
            "exists": True,
            "shipmentLastTrackingAt": old_last_tracking,
            "shipmentVersion": old_shipment_version,
        }
        row.shipment_id = shipment.id
        row.occurred_at = occurred_at
        row.status = cleaned_status
        row.location = payload.location.strip()
        row.tags_json = normalized_tags
        flag_modified(row, "tags_json")
        row.provenance_json = provenance
        row.version += 1
        row.updated_at = now
        result_status = "succeeded"

    if shipment.last_tracking_at is None or occurred_at > shipment.last_tracking_at.astimezone(UTC):
        shipment.last_tracking_at = occurred_at
        shipment.version += 1
        shipment.updated_at = now
    session.flush()

    after = {
        **tracking_event_dict(row),
        "shipmentLastTrackingAt": (
            None
            if shipment.last_tracking_at is None
            else shipment.last_tracking_at.astimezone(UTC).isoformat()
        ),
        "shipmentVersion": int(shipment.version),
    }
    return {
        "id": str(row.id),
        "status": result_status,
        "shipmentId": str(row.shipment_id),
        "version": int(row.version),
        "undo": {
            "action": "TrackingEvent.revert_projection",
            "entityId": str(row.id),
            "payload": {
                "permission": "shipment:write",
                "before": before,
            },
        },
        **action_audit(before=before, after=after),
    }


def _apply_freight_check_projection(
    session: Session,
    principal: Principal,
    action: str,
    entity_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    try:
        payload = _FreightCheckProjectionPayload.model_validate(data)
        entity_uuid = UUID(entity_id)
        shipment_uuid = UUID(payload.shipment_id.strip())
    except (ValidationError, ValueError) as exc:
        raise APIError(ErrorCode.VALIDATION_ERROR, "FreightCheck 投射数据无效") from exc

    shipment = session.get(Shipment, shipment_uuid)
    if shipment is None:
        raise not_found(message="头程运单不存在")

    now = datetime.now(UTC)
    provenance = {
        "actionId": action,
        "actorType": "agent" if principal.is_agent else "human",
        "actorId": str(principal.user_id) if principal.user_id else None,
        "onBehalfOf": str(principal.on_behalf_of) if principal.on_behalf_of else None,
    }
    billed_dec = Decimal(payload.billed.amount_minor).scaleb(-4)
    existing_fc = session.scalar(
        select(FreightCheck).where(FreightCheck.shipment_id == shipment.id)
    )
    if existing_fc is not None:
        if existing_fc.status != "open":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "该运单运费核对已处理, 无法更新外部账单金额",
                details={"freightCheckId": str(existing_fc.id), "status": existing_fc.status},
                status_code=409,
            )
        before: dict[str, Any] = {
            "exists": True,
            "shipmentId": str(shipment.id),
            "billedAmountMinor": to_amount_minor(existing_fc.billed_amount),
            "billedCurrency": existing_fc.billed_currency,
            "expectedAmountMinor": to_amount_minor(existing_fc.expected_amount),
            "expectedCurrency": existing_fc.expected_currency,
            "version": int(existing_fc.version),
        }
        existing_fc.billed_amount = billed_dec
        existing_fc.billed_currency = payload.billed.currency
        existing_fc.provenance_json = provenance
        existing_fc.version += 1
        existing_fc.updated_at = now
        session.flush()
        row = existing_fc
        result_status = "succeeded"
    else:
        before = {
            "exists": False,
            "shipmentId": str(shipment.id),
        }
        expected_amount, expected_currency = compute_expected_freight_for_shipment(
            session, shipment, currency=payload.billed.currency
        )
        row = FreightCheck(
            id=entity_uuid,
            shipment_id=shipment.id,
            expected_amount=expected_amount,
            expected_currency=expected_currency,
            billed_amount=billed_dec,
            billed_currency=payload.billed.currency,
            status="open",
            resolution_note=None,
            provenance_json=provenance,
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        result_status = "created"

    after = freight_check_dict(row)
    return {
        "id": str(row.id),
        "status": result_status,
        "shipmentId": str(row.shipment_id),
        "version": int(row.version),
        "undo": {
            "action": "FreightCheck.revert_projection",
            "entityId": str(row.id),
            "payload": {
                "permission": "shipment:write",
                "before": before,
            },
        },
        **action_audit(before=before, after=after),
    }


def _apply_projection(
    session: Session,
    principal: Principal,
    permission_service: Any,
    entity: str,
    action: str,
    entity_id: str,
    data: dict[str, Any],
    money: bool,
) -> dict[str, Any]:
    if entity == "SalesOrder" and action in {"IngestBatch.project", "SalesOrder.ingest"}:
        return _apply_sales_order_projection(session, principal, action, entity_id, data)
    if entity == "TrackingEvent" and action in {"IngestBatch.project", "TrackingEvent.ingest"}:
        return _apply_tracking_event_projection(session, principal, action, entity_id, data)
    if entity == "FreightCheck" and action in {"IngestBatch.project", "FreightCheck.billed"}:
        return _apply_freight_check_projection(session, principal, action, entity_id, data)
    if entity == "SkuCost" and action == "SkuCost.create":
        try:
            cost_payload = _SkuCostCreatePayload.model_validate(data)
            entity_uuid = UUID(entity_id)
        except (ValidationError, ValueError) as exc:
            raise APIError(ErrorCode.VALIDATION_ERROR, "SkuCost.create 数据无效") from exc
        if cost_payload.unit_cost.currency != cost_payload.unit_cost.currency.upper():
            raise APIError(ErrorCode.VALIDATION_ERROR, "currency 必须是大写 ISO 代码")
        return create_cost(
            session,
            entity_id=entity_uuid,
            internal_sku=cost_payload.internal_sku,
            period=cost_payload.period,
            amount_minor=cost_payload.unit_cost.amount_minor,
            currency=cost_payload.unit_cost.currency,
            source=cost_payload.source,
            principal=principal,
            permission_service=permission_service,
        )
    if money:
        return {
            "id": entity_id,
            "status": "draft",
            "draft": True,
            "undo": {"action": "draft.discard", "entityType": entity, "entityId": entity_id},
            **action_audit(before=None, after=data),
        }
    if entity == "Sku" and action == "Sku.update":
        try:
            entity_uuid = UUID(entity_id)
        except ValueError as exc:
            raise APIError(ErrorCode.VALIDATION_ERROR, "Sku.update id 无效") from exc
        return update_sku(
            session,
            entity_uuid,
            data,
            principal=principal,
            permission_service=permission_service,
        )
    if entity == "Sku" and action == "Sku.create":
        try:
            sku = _SkuCreatePayload.model_validate(data)
            store_id = UUID(sku.store_id)
            entity_uuid = UUID(entity_id)
        except (ValidationError, ValueError) as exc:
            raise APIError(ErrorCode.VALIDATION_ERROR, "Sku.create 数据无效") from exc
        row = session.scalar(
            select(Sku).where(Sku.store_id == store_id, Sku.platform_sku == sku.platform_sku)
        )
        if row is None:
            row = Sku(
                id=entity_uuid,
                store_id=store_id,
                platform_sku=sku.platform_sku,
                internal_sku=sku.internal_sku,
                title=sku.title,
                active=sku.active,
            )
            session.add(row)
            session.flush()
        after = {
            "storeId": str(row.store_id),
            "platformSku": row.platform_sku,
            "internalSku": row.internal_sku,
            "title": row.title,
            "active": row.active,
        }
        return {
            "id": str(row.id),
            "status": "created",
            **action_audit(before={}, after=after),
            "undo": {
                "action": "Sku.update",
                "entityId": str(row.id),
                "payload": {"id": str(row.id), "active": False},
            },
        }
    raise APIError(ErrorCode.VALIDATION_ERROR, f"暂不支持投射动作: {action}")


def _project_result(batch: ImportBatch, rows: list[IngestProjection]) -> dict[str, Any]:
    return {
        "id": str(batch.id),
        "status": "projected",
        "version": batch.version,
        "projected": batch.projected_count,
        "items": [
            {
                "rawRecordId": row.raw_record_id,
                "entityType": row.entity_type,
                "entityId": row.entity_id,
                "action": row.action_id,
                "status": row.status,
                "result": row.result_json,
                "undo": row.undo_payload_json,
            }
            for row in rows
        ],
    }


__all__ = ["MappingRuleBody", "project_batch", "supersede_batch"]
