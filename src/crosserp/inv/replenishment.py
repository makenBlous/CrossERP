"""补货计划领域服务与请求校验模型."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any, cast
from uuid import UUID, uuid4

from pydantic import Field, StrictBool, StrictInt, StrictStr, field_validator
from sqlalchemy import String, func, or_, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.orm import Session

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.api.schemas import CamelModel
from crosserp.db.schema import (
    Bundle,
    DemandFactor,
    EntityVersion,
    InventoryDoc,
    InventoryDocLine,
    Job,
    Notification,
    PurchaseOrder,
    PurchaseOrderLine,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    SalesOrder,
    SalesOrderLine,
    Shipment,
    ShipmentLine,
    Sku,
    StockBalance,
    Supplier,
    Warehouse,
)
from crosserp.iam.scope import (
    AllWarehouses,
    StoreScope,
    WarehouseScope,
    warehouse_contains,
)
from crosserp.inv.alerts import compute_safety_qty
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID
from crosserp.platform.dispatcher import ActionDispatcher, RiskTier, action_audit
from crosserp.platform.factory import make_action_dispatcher
from crosserp.platform.idempotency import find_action_replay
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal
from crosserp.proc.orders import load_po_lines, purchase_order_detail_dict
from crosserp.proc.suppliers import SUPPLIER_ACTIVE_STATUSES

_SAFETY_DAYS = 14
_LEAD_DAYS = 14
_W7 = 5000
_W14 = 3000
_W30 = 2000
_EFFECTIVE_PO_STATUSES = ("approved", "partially_received", "received", "closed")
_OPEN_PO_STATUSES = ("approved", "partially_received")

_SORT_COLUMNS: dict[str, Any] = {
    "id": ReplenishmentPlan.id,
    "version": ReplenishmentPlan.version,
    "status": ReplenishmentPlan.status,
    "inputHash": ReplenishmentPlan.input_hash,
    "createdAt": ReplenishmentPlan.created_at,
    "updatedAt": ReplenishmentPlan.updated_at,
}


def _strip_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} 不能为空")
    return stripped


class ReplenishmentPlanCreateInput(CamelModel):
    """运行补货计划请求模型 (对应 OpenAPI ReplenishmentPlanCreateInput)."""

    horizon_days: StrictInt = Field(alias="horizonDays", ge=1, le=366)
    warehouse_ids: list[StrictStr] = Field(alias="warehouseIds", min_length=1, max_length=50)

    @field_validator("warehouse_ids")
    @classmethod
    def validate_warehouse_ids(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw_item in value:
            item = _strip_non_empty(raw_item, "warehouseIds")
            if len(item) > 64:
                raise ValueError("warehouseIds 单项长度不能超过 64")
            if item in seen:
                raise ValueError("warehouseIds 不得包含重复项")
            seen.add(item)
            cleaned.append(item)
        return cleaned


class ReplenishmentPlanSetLineInput(CamelModel):
    """冻结/解冻补货计划行请求模型 (对应 OpenAPI ReplenishmentPlanSetLineInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    frozen: StrictBool


class ReplenishmentPlanConvertInput(CamelModel):
    """补货计划行转采购单草稿请求模型 (对应 OpenAPI ReplenishmentPlanConvertInput)."""

    expected_version: StrictInt = Field(alias="expectedVersion", ge=0)
    supplier_id: StrictStr = Field(alias="supplierId", min_length=1, max_length=64)

    @field_validator("supplier_id")
    @classmethod
    def validate_supplier_id(cls, value: str) -> str:
        return _strip_non_empty(value, "supplierId")


def _dispatcher(session: Session, permission_service: PermissionService) -> ActionDispatcher:
    from crosserp.catalog.undo_restore import CATALOG_UNDO_RESTORE

    return make_action_dispatcher(session, permission_service, undo_restore=CATALOG_UNDO_RESTORE)


def _check_replenish_scopes(
    principal: Principal, permission_service: PermissionService
) -> tuple[StoreScope, WarehouseScope]:
    """同时触发 store_scope 与 warehouse_scope, 拦截未实现维度 (403)."""
    s_scope = permission_service.store_scope(principal, "ReplenishmentPlan")
    w_scope = permission_service.warehouse_scope(principal, "ReplenishmentPlan")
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


def _round_half_up_fraction(value: Fraction) -> int:
    if value < 0:
        raise ValueError("数量不能为负数")
    whole, remainder = divmod(value.numerator, value.denominator)
    if remainder * 2 >= value.denominator:
        return whole + 1
    return whole


def _resolve_ordering(sort: str | None) -> tuple[Any, ...]:
    if sort is None or sort == "":
        return (ReplenishmentPlan.created_at.desc(), ReplenishmentPlan.id.desc())
    descending = sort.startswith("-")
    key = sort[1:] if descending else sort
    if key not in _SORT_COLUMNS:
        raise APIError(ErrorCode.VALIDATION_ERROR, "sort 字段不支持", status_code=422)
    column = _SORT_COLUMNS[key]
    return (
        column.desc() if descending else column.asc(),
        ReplenishmentPlan.id.desc() if descending else ReplenishmentPlan.id.asc(),
    )


def replenishment_plan_line_dict(line: ReplenishmentPlanLine) -> dict[str, Any]:
    """序列化补货计划行 (严格匹配 OpenAPI ReplenishmentPlanLine)."""
    return {
        "id": str(line.id),
        "internalSku": line.internal_sku,
        "warehouseId": str(line.warehouse_id),
        "available": int(line.available),
        "safetyStock": int(line.safety_stock),
        "leadTimeDays": int(line.lead_time_days),
        "suggestedQty": int(line.suggested_qty),
        "roundedQty": int(line.rounded_qty),
        "frozen": bool(line.frozen),
        "convertedPurchaseOrderId": (
            None if line.converted_po_id is None else str(line.converted_po_id)
        ),
    }


def replenishment_plan_dict(
    row: ReplenishmentPlan,
    lines: Sequence[ReplenishmentPlanLine],
) -> dict[str, Any]:
    """序列化补货计划详情 (严格匹配 OpenAPI ReplenishmentPlan)."""
    return {
        "id": str(row.id),
        "version": int(row.version),
        "status": row.status,
        "createdAt": row.created_at.astimezone(UTC).isoformat(),
        "createdBy": str(row.created_by),
        "inputHash": row.input_hash,
        "lines": [replenishment_plan_line_dict(line) for line in lines],
    }


def _job_response_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """提取严格对齐 OpenAPI Job 的 8 个字段."""
    return {
        "id": str(raw["id"]),
        "kind": str(raw["kind"]),
        "status": str(raw["status"]),
        "progress": int(raw["progress"]),
        "error": raw["error"],
        "resultRef": raw["resultRef"],
        "createdBy": str(raw["createdBy"]),
        "createdAt": str(raw["createdAt"]),
    }


def _load_plan_lines_by_plan_ids(
    session: Session,
    plan_ids: Sequence[UUID],
) -> dict[UUID, list[ReplenishmentPlanLine]]:
    grouped: dict[UUID, list[ReplenishmentPlanLine]] = {pid: [] for pid in plan_ids}
    if not plan_ids:
        return grouped
    rows = session.scalars(
        select(ReplenishmentPlanLine)
        .where(ReplenishmentPlanLine.plan_id.in_(plan_ids))
        .order_by(
            ReplenishmentPlanLine.warehouse_id.asc(),
            ReplenishmentPlanLine.internal_sku.asc(),
            ReplenishmentPlanLine.id.asc(),
        )
    )
    for line in rows:
        grouped[line.plan_id].append(line)
    return grouped


def _visible_lines_for_plan(
    lines: Sequence[ReplenishmentPlanLine],
    w_scope: WarehouseScope,
) -> list[ReplenishmentPlanLine]:
    if isinstance(w_scope, AllWarehouses):
        return list(lines)
    return [line for line in lines if warehouse_contains(w_scope, line.warehouse_id)]


def _plan_visible_in_scope(
    plan: ReplenishmentPlan,
    lines: Sequence[ReplenishmentPlanLine],
    w_scope: WarehouseScope,
) -> bool:
    if isinstance(w_scope, AllWarehouses):
        return True
    if len(w_scope) == 0:
        return False
    if any(warehouse_contains(w_scope, line.warehouse_id) for line in lines):
        return True
    if not lines:
        scope_strs = {str(wh_id) for wh_id in w_scope}
        return any(str(wh_id) in scope_strs for wh_id in plan.warehouse_ids_json)
    return False


def _ensure_baseline_entity_version(
    session: Session,
    plan: ReplenishmentPlan,
    lines: Sequence[ReplenishmentPlanLine],
) -> None:
    existing = session.scalar(
        select(EntityVersion.id).where(
            EntityVersion.entity_type == "ReplenishmentPlan",
            EntityVersion.entity_id == str(plan.id),
        )
    )
    if existing is None:
        session.add(
            EntityVersion(
                id=uuid4(),
                entity_type="ReplenishmentPlan",
                entity_id=str(plan.id),
                version=int(plan.version),
                changed_at=plan.created_at,
                actor_type="human",
                actor_id=plan.created_by,
                on_behalf_of=None,
                delegation_id=None,
                run_id=None,
                is_subagent=False,
                channel="system",
                action_id="ReplenishmentPlan.create",
                before_json=None,
                after_json=replenishment_plan_dict(plan, lines),
                diff_json=None,
                audit_log_id=None,
            )
        )
        session.flush()


def _collect_replenishment_inputs(
    session: Session,
    *,
    warehouse_ids: Sequence[UUID],
    now: datetime,
) -> tuple[list[dict[str, Any]], dict[tuple[UUID, str], dict[str, Any]]]:
    """采集补货计算所需的全部确定性输入桶并返回规范行列表与计算元数据."""
    today_utc = now.date()
    cutoff_30 = now - timedelta(days=30)
    cutoff_14 = now - timedelta(days=14)
    cutoff_7 = now - timedelta(days=7)

    # 1. 活跃组合装父件与组件映射
    bundle_rows = list(session.scalars(select(Bundle).where(Bundle.active.is_(True))))
    bundle_map: dict[str, list[tuple[str, Fraction]]] = {}
    for bundle in bundle_rows:
        comps: list[tuple[str, Fraction]] = []
        for comp in bundle.components_json:
            comps.append((str(comp["internalSku"]), Fraction(str(comp["qty"]))))
        bundle_map[bundle.bundle_sku] = comps
    bundle_parent_skus = set(bundle_map.keys())

    # 2. 活跃非父组合装候选 SKU 及关联店铺集合
    sku_rows = list(
        session.scalars(
            select(Sku).where(Sku.active.is_(True)).order_by(Sku.internal_sku.asc(), Sku.id.asc())
        )
    )
    sku_store_ids: dict[str, set[str]] = defaultdict(set)
    candidate_sku_set: set[str] = set()
    for sku in sku_rows:
        if sku.internal_sku in bundle_parent_skus:
            continue
        candidate_sku_set.add(sku.internal_sku)
        if sku.store_id is not None:
            sku_store_ids[sku.internal_sku].add(str(sku.store_id))
    candidate_skus = sorted(candidate_sku_set)
    if not candidate_skus:
        return [], {}

    # 3. 近 7 / 14 / 30 UTC 日销量统计 (含组合装父件展开)
    sales_rows = session.execute(
        select(
            SalesOrder.warehouse_id,
            SalesOrder.ordered_at,
            SalesOrderLine.internal_sku,
            SalesOrderLine.qty,
        )
        .join(SalesOrderLine, SalesOrderLine.order_id == SalesOrder.id)
        .where(
            SalesOrder.ordered_at >= cutoff_30,
            SalesOrder.ordered_at <= now,
            SalesOrder.status != "cancelled",
        )
    ).all()

    wh_set = set(warehouse_ids)
    qty_7_map: dict[tuple[UUID, str], Fraction] = defaultdict(Fraction)
    qty_14_map: dict[tuple[UUID, str], Fraction] = defaultdict(Fraction)
    qty_30_map: dict[tuple[UUID, str], Fraction] = defaultdict(Fraction)

    for order_wh_id, ordered_at, line_sku, raw_qty in sales_rows:
        ordered_utc = ordered_at.astimezone(UTC)
        base_qty = Fraction(int(raw_qty))
        if line_sku in bundle_map:
            expanded: list[tuple[str, Fraction]] = [
                (comp_sku, base_qty * comp_qty)
                for comp_sku, comp_qty in bundle_map[line_sku]
                if comp_sku in candidate_sku_set
            ]
        elif line_sku in candidate_sku_set:
            expanded = [(line_sku, base_qty)]
        else:
            continue

        target_whs = (
            list(warehouse_ids)
            if order_wh_id is None
            else ([order_wh_id] if order_wh_id in wh_set else [])
        )
        if not target_whs:
            continue

        in_14 = ordered_utc >= cutoff_14
        in_7 = ordered_utc >= cutoff_7
        for wh_id in target_whs:
            for target_sku, add_qty in expanded:
                key = (wh_id, target_sku)
                qty_30_map[key] += add_qty
                if in_14:
                    qty_14_map[key] += add_qty
                if in_7:
                    qty_7_map[key] += add_qty

    # 4. 已批准且当前生效的需求因子 (按最近批准排序)
    active_factors = list(
        session.scalars(
            select(DemandFactor)
            .where(
                DemandFactor.status == "approved",
                DemandFactor.valid_from <= today_utc,
                DemandFactor.valid_to >= today_utc,
            )
            .order_by(
                DemandFactor.approved_at.desc(),
                DemandFactor.created_at.desc(),
                DemandFactor.id.desc(),
            )
        )
    )
    sku_factor_map: dict[str, DemandFactor] = {}
    wh_factor_map: dict[str, DemandFactor] = {}
    store_factor_map: dict[str, list[DemandFactor]] = defaultdict(list)
    for factor in active_factors:
        if factor.scope_kind == "sku" and factor.scope_target not in sku_factor_map:
            sku_factor_map[factor.scope_target] = factor
        elif factor.scope_kind == "warehouse" and factor.scope_target not in wh_factor_map:
            wh_factor_map[factor.scope_target] = factor
        elif factor.scope_kind == "store":
            store_factor_map[factor.scope_target].append(factor)

    # 5. 可售库存快照 onHandAvailable
    balance_rows = session.execute(
        select(
            StockBalance.warehouse_id,
            StockBalance.internal_sku,
            func.sum(StockBalance.on_hand - StockBalance.reserved),
        )
        .where(
            StockBalance.warehouse_id.in_(warehouse_ids),
            StockBalance.internal_sku.in_(candidate_skus),
            StockBalance.is_sellable.is_(True),
        )
        .group_by(StockBalance.warehouse_id, StockBalance.internal_sku)
    ).all()
    on_hand_map: dict[tuple[UUID, str], int] = defaultdict(int)
    for oh_wh_id, sku_code, avail in balance_rows:
        on_hand_map[(oh_wh_id, sku_code)] = max(0, int(avail))

    # 6. 在途头程 Shipment(in_transit) + 调拨 InventoryDoc(transfer, in_transit)
    in_transit_map: dict[tuple[UUID, str], int] = defaultdict(int)
    shipment_rows = session.execute(
        select(
            Shipment.destination_warehouse_id,
            ShipmentLine.internal_sku,
            func.sum(ShipmentLine.qty),
        )
        .join(ShipmentLine, ShipmentLine.shipment_id == Shipment.id)
        .where(
            Shipment.status == "in_transit",
            Shipment.destination_warehouse_id.in_(warehouse_ids),
            ShipmentLine.internal_sku.in_(candidate_skus),
        )
        .group_by(Shipment.destination_warehouse_id, ShipmentLine.internal_sku)
    ).all()
    for ship_wh_id, sku_code, total_qty in shipment_rows:
        in_transit_map[(ship_wh_id, sku_code)] += max(0, int(total_qty))

    transfer_rows = session.execute(
        select(
            InventoryDoc.destination_warehouse_id,
            InventoryDocLine.internal_sku,
            func.sum(InventoryDocLine.qty),
        )
        .join(InventoryDocLine, InventoryDocLine.doc_id == InventoryDoc.id)
        .where(
            InventoryDoc.kind == "transfer",
            InventoryDoc.status == "in_transit",
            InventoryDoc.destination_warehouse_id.in_(warehouse_ids),
            InventoryDocLine.internal_sku.in_(candidate_skus),
        )
        .group_by(InventoryDoc.destination_warehouse_id, InventoryDocLine.internal_sku)
    ).all()
    for doc_wh_id, sku_code, total_qty in transfer_rows:
        if doc_wh_id is not None:
            in_transit_map[(doc_wh_id, sku_code)] += max(0, int(total_qty))

    # 7. 未完采购单 openPoQty (approved / partially_received)
    open_po_map: dict[tuple[UUID, str], int] = defaultdict(int)
    po_rows = session.execute(
        select(
            PurchaseOrder.warehouse_id,
            PurchaseOrderLine.internal_sku,
            PurchaseOrderLine.qty,
            PurchaseOrderLine.received_qty,
        )
        .join(PurchaseOrderLine, PurchaseOrderLine.po_id == PurchaseOrder.id)
        .where(
            PurchaseOrder.warehouse_id.in_(warehouse_ids),
            PurchaseOrder.status.in_(_OPEN_PO_STATUSES),
            PurchaseOrderLine.internal_sku.in_(candidate_skus),
        )
    ).all()
    for po_wh_id, sku_code, po_qty, recv_qty in po_rows:
        if po_wh_id is not None:
            open_po_map[(po_wh_id, sku_code)] += max(0, int(po_qty) - int(recv_qty))

    # 8. 构造按 (warehouseId, internalSku) 排序的规范输入列表
    sorted_wh_pairs = sorted(((str(wh_id), wh_id) for wh_id in warehouse_ids), key=lambda x: x[0])
    canonical_rows: list[dict[str, Any]] = []
    meta_map: dict[tuple[UUID, str], dict[str, Any]] = {}

    for wh_id_str, wh_id in sorted_wh_pairs:
        for sku_code in candidate_skus:
            key = (wh_id, sku_code)
            avg7 = qty_7_map[key] / 7
            avg14 = qty_14_map[key] / 14
            avg30 = qty_30_map[key] / 30
            daily_scaled = _round_half_up_fraction(_W7 * avg7 + _W14 * avg14 + _W30 * avg30)

            matched_factor: DemandFactor | None
            if sku_code in sku_factor_map:
                matched_factor = sku_factor_map[sku_code]
            elif wh_id_str in wh_factor_map:
                matched_factor = wh_factor_map[wh_id_str]
            else:
                store_candidates: list[DemandFactor] = []
                for store_id_str in sorted(sku_store_ids[sku_code]):
                    if store_id_str in store_factor_map:
                        store_candidates.extend(store_factor_map[store_id_str])
                if store_candidates:
                    store_candidates.sort(
                        key=lambda item: (
                            item.approved_at if item.approved_at is not None else item.created_at,
                            item.created_at,
                            str(item.id),
                        ),
                        reverse=True,
                    )
                    matched_factor = store_candidates[0]
                else:
                    matched_factor = None

            demand_factor_id_str = None if matched_factor is None else str(matched_factor.id)
            multiplier_str = "1" if matched_factor is None else matched_factor.multiplier
            on_hand_available = on_hand_map[key]
            in_transit_qty = in_transit_map[key]
            open_po_qty = open_po_map[key]

            canonical_rows.append(
                {
                    "warehouseId": wh_id_str,
                    "internalSku": sku_code,
                    "dailyScaled": daily_scaled,
                    "safetyDays": _SAFETY_DAYS,
                    "leadDays": _LEAD_DAYS,
                    "onHandAvailable": on_hand_available,
                    "inTransitQty": in_transit_qty,
                    "openPoQty": open_po_qty,
                    "demandFactorId": demand_factor_id_str,
                    "multiplier": multiplier_str,
                }
            )
            meta_map[key] = {
                "warehouse_id": wh_id,
                "internal_sku": sku_code,
                "daily_scaled": daily_scaled,
                "on_hand_available": on_hand_available,
                "in_transit_qty": in_transit_qty,
                "open_po_qty": open_po_qty,
                "demand_factor_id": None if matched_factor is None else matched_factor.id,
                "multiplier": multiplier_str,
            }

    return canonical_rows, meta_map


def create_replenishment_plan(
    session: Session,
    principal: Principal,
    payload: ReplenishmentPlanCreateInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """运行补货试算并生成新计划版本 (low 风险, 返回 202 Job)."""
    permission_service.require(principal, "material_request:create")
    _, w_scope = _check_replenish_scopes(principal, permission_service)

    resolved_whs: list[UUID] = []
    seen_whs: set[UUID] = set()
    for raw_wh_id in payload.warehouse_ids:
        wh_id = _parse_uuid(raw_wh_id, message="仓库不存在")
        warehouse = session.get(Warehouse, wh_id)
        if warehouse is None:
            raise not_found(message="仓库不存在")
        if wh_id == TRANSIT_WAREHOUSE_ID or warehouse.kind == "transit":
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "不得为在途仓生成补货计划",
                details={"rule": "KIND_TRANSIT_FORBIDDEN"},
                status_code=422,
            )
        if wh_id in seen_whs:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "warehouseIds 不得包含重复仓库",
                details={"field": "warehouseIds"},
                status_code=422,
            )
        if not warehouse_contains(w_scope, warehouse.id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
        seen_whs.add(wh_id)
        resolved_whs.append(warehouse.id)

    payload_data = payload.model_dump(by_alias=True, mode="json", exclude_none=True)
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="ReplenishmentPlan.create",
        )
        if replay is not None:
            return _job_response_dict(cast(dict[str, Any], replay))

    actor_user_id = principal.effective_user_id
    if actor_user_id is None:
        raise APIError(ErrorCode.AUTH_REQUIRED, "需要登录")

    plan_id = uuid4()
    job_id = uuid4()

    def business_action() -> dict[str, Any]:
        now = datetime.now(UTC)
        canonical_rows, meta_map = _collect_replenishment_inputs(
            session,
            warehouse_ids=resolved_whs,
            now=now,
        )
        canonical_bytes = json.dumps(
            canonical_rows,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        input_hash = hashlib.sha256(canonical_bytes).hexdigest()

        # 读取当前最新 ready 计划中被冻结的行, 并将旧 ready 计划置为 superseded
        prev_ready_plans = list(
            session.scalars(
                select(ReplenishmentPlan)
                .where(ReplenishmentPlan.status == "ready")
                .order_by(ReplenishmentPlan.created_at.desc(), ReplenishmentPlan.id.desc())
            )
        )
        frozen_line_map: dict[tuple[UUID, str], ReplenishmentPlanLine] = {}
        if prev_ready_plans:
            latest_ready = prev_ready_plans[0]
            latest_lines = session.scalars(
                select(ReplenishmentPlanLine).where(
                    ReplenishmentPlanLine.plan_id == latest_ready.id,
                    ReplenishmentPlanLine.frozen.is_(True),
                )
            )
            for frozen_line in latest_lines:
                frozen_line_map[(frozen_line.warehouse_id, frozen_line.internal_sku)] = frozen_line
            for old_plan in prev_ready_plans:
                old_plan.status = "superseded"
                old_plan.version += 1
                old_plan.updated_at = now

        job_row = Job(
            id=job_id,
            kind="replenishment_plan",
            status="running",
            progress=Decimal("0"),
            payload_json={
                "horizonDays": int(payload.horizon_days),
                "warehouseIds": [str(wh_id) for wh_id in resolved_whs],
            },
            error=None,
            result_ref=None,
            created_by=actor_user_id,
            created_at=now,
            started_at=now,
            finished_at=None,
        )
        session.add(job_row)
        session.flush()

        plan_row = ReplenishmentPlan(
            id=plan_id,
            horizon_days=int(payload.horizon_days),
            warehouse_ids_json=[str(wh_id) for wh_id in resolved_whs],
            status="running",
            input_hash=input_hash,
            job_id=job_id,
            created_by=actor_user_id,
            provenance_json=_provenance(principal, "ReplenishmentPlan.create"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(plan_row)
        session.flush()

        line_rows: list[ReplenishmentPlanLine] = []
        for item in canonical_rows:
            wh_uuid = UUID(item["warehouseId"])
            sku_code = item["internalSku"]
            key = (wh_uuid, sku_code)
            meta = meta_map[key]

            adjusted_daily = _round_half_up_fraction(
                Fraction(int(meta["daily_scaled"])) * Fraction(str(meta["multiplier"]))
            )
            safety_stock = compute_safety_qty(adjusted_daily, _SAFETY_DAYS)
            if key in frozen_line_map:
                prev_frozen = frozen_line_map[key]
                suggested_qty = int(prev_frozen.suggested_qty)
                rounded_qty = int(prev_frozen.rounded_qty)
                is_frozen = True
                converted_po_id = prev_frozen.converted_po_id
            else:
                demand = (
                    _round_half_up_fraction(
                        Fraction(adjusted_daily * int(payload.horizon_days), 10000)
                    )
                    + safety_stock
                )
                supply = (
                    int(meta["on_hand_available"])
                    + int(meta["in_transit_qty"])
                    + int(meta["open_po_qty"])
                )
                suggested_qty = max(0, demand - supply)
                rounded_qty = suggested_qty
                is_frozen = False
                converted_po_id = None

            line_row = ReplenishmentPlanLine(
                id=uuid4(),
                plan_id=plan_id,
                warehouse_id=wh_uuid,
                internal_sku=sku_code,
                daily_scaled=adjusted_daily,
                safety_days=_SAFETY_DAYS,
                lead_time_days=_LEAD_DAYS,
                available=int(meta["on_hand_available"]),
                in_transit_qty=int(meta["in_transit_qty"]),
                open_po_qty=int(meta["open_po_qty"]),
                safety_stock=safety_stock,
                demand_factor_id=meta["demand_factor_id"],
                multiplier=str(meta["multiplier"]),
                suggested_qty=suggested_qty,
                rounded_qty=rounded_qty,
                frozen=is_frozen,
                converted_po_id=converted_po_id,
                version=1,
                created_at=now,
                updated_at=now,
            )
            line_rows.append(line_row)
            session.add(line_row)

        plan_row.status = "ready"
        plan_row.updated_at = now
        job_row.status = "succeeded"
        job_row.progress = Decimal("1")
        job_row.result_ref = str(plan_id)
        job_row.finished_at = now
        session.add(
            Notification(
                id=uuid4(),
                recipient_user_id=actor_user_id,
                kind="replenishment",
                status="unread",
                ref_entity="ReplenishmentPlan",
                ref_id=str(plan_id),
                payload_json={
                    "planId": str(plan_id),
                    "jobId": str(job_id),
                    "inputHash": input_hash,
                    "lineCount": len(line_rows),
                },
                read_at=None,
                created_at=now,
            )
        )
        session.flush()

        plan_detail = replenishment_plan_dict(plan_row, line_rows)
        job_payload = {
            "id": str(job_row.id),
            "kind": job_row.kind,
            "status": job_row.status,
            "progress": 1,
            "error": None,
            "resultRef": str(plan_id),
            "createdBy": str(actor_user_id),
            "createdAt": job_row.created_at.astimezone(UTC).isoformat(),
        }
        return {**job_payload, **action_audit(before={}, after=plan_detail)}

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="material_request:create",
            risk_tier=RiskTier.LOW,
            action="ReplenishmentPlan.create",
            entity="ReplenishmentPlan",
            entity_id=plan_id,
            payload=payload_data,
            expected_version=None,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _job_response_dict(dispatched)


def list_replenishment_plans(
    session: Session,
    principal: Principal,
    *,
    page: int,
    page_size: int,
    q: str | None,
    sort: str | None,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """按调用人仓库范围分页查询补货计划列表."""
    permission_service.require(principal, "material_request:read")
    _, w_scope = _check_replenish_scopes(principal, permission_service)
    ordering = _resolve_ordering(sort)

    if isinstance(w_scope, AllWarehouses):
        pass
    elif len(w_scope) == 0:
        return {"items": [], "page": page, "pageSize": page_size, "total": 0}

    statement = select(ReplenishmentPlan)
    if q:
        needle = f"%{q.strip().casefold()}%"
        matching_line_exists = (
            select(ReplenishmentPlanLine.id)
            .where(
                ReplenishmentPlanLine.plan_id == ReplenishmentPlan.id,
                func.lower(ReplenishmentPlanLine.internal_sku).like(needle),
            )
            .exists()
        )
        statement = statement.where(
            or_(
                func.lower(ReplenishmentPlan.status).like(needle),
                func.lower(ReplenishmentPlan.input_hash).like(needle),
                func.lower(sa_cast(ReplenishmentPlan.__table__.c.id, String(36))).like(needle),
                matching_line_exists,
            )
        )

    if isinstance(w_scope, AllWarehouses):
        total_scalar = session.scalar(select(func.count()).select_from(statement.subquery()))
        total = 0 if total_scalar is None else int(total_scalar)
        plans = list(
            session.scalars(
                statement.order_by(*ordering).offset((page - 1) * page_size).limit(page_size)
            )
        )
        lines_by_plan = _load_plan_lines_by_plan_ids(session, [plan.id for plan in plans])
        return {
            "items": [replenishment_plan_dict(plan, lines_by_plan[plan.id]) for plan in plans],
            "page": page,
            "pageSize": page_size,
            "total": total,
        }

    all_plans = list(session.scalars(statement.order_by(*ordering)))
    lines_by_plan = _load_plan_lines_by_plan_ids(session, [plan.id for plan in all_plans])
    visible_plans = [
        plan for plan in all_plans if _plan_visible_in_scope(plan, lines_by_plan[plan.id], w_scope)
    ]
    total = len(visible_plans)
    start = (page - 1) * page_size
    paged_plans = visible_plans[start : start + page_size]
    return {
        "items": [
            replenishment_plan_dict(plan, _visible_lines_for_plan(lines_by_plan[plan.id], w_scope))
            for plan in paged_plans
        ],
        "page": page,
        "pageSize": page_size,
        "total": total,
    }


def get_latest_replenishment_plan(
    session: Session,
    principal: Principal,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询当前仓库范围可见的最新 ready 补货计划."""
    permission_service.require(principal, "material_request:read")
    _, w_scope = _check_replenish_scopes(principal, permission_service)

    if isinstance(w_scope, AllWarehouses):
        pass
    elif len(w_scope) == 0:
        raise not_found(message="补货计划不存在")

    ready_plans = list(
        session.scalars(
            select(ReplenishmentPlan)
            .where(ReplenishmentPlan.status == "ready")
            .order_by(ReplenishmentPlan.created_at.desc(), ReplenishmentPlan.id.desc())
        )
    )
    lines_by_plan = _load_plan_lines_by_plan_ids(session, [plan.id for plan in ready_plans])
    for plan in ready_plans:
        lines = lines_by_plan[plan.id]
        if _plan_visible_in_scope(plan, lines, w_scope):
            return replenishment_plan_dict(plan, _visible_lines_for_plan(lines, w_scope))
    raise not_found(message="补货计划不存在")


def get_replenishment_plan(
    session: Session,
    principal: Principal,
    plan_id_raw: str,
    *,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """查询单条补货计划详情 (仅返回仓库范围内明细行)."""
    permission_service.require(principal, "material_request:read")
    _, w_scope = _check_replenish_scopes(principal, permission_service)

    plan_id = _parse_uuid(plan_id_raw, message="补货计划不存在")
    plan = session.get(ReplenishmentPlan, plan_id)
    if plan is None:
        raise not_found(message="补货计划不存在")

    lines = _load_plan_lines_by_plan_ids(session, [plan.id])[plan.id]
    if not _plan_visible_in_scope(plan, lines, w_scope):
        raise not_found(message="补货计划不存在")
    return replenishment_plan_dict(plan, _visible_lines_for_plan(lines, w_scope))


def _action_response(
    session: Session,
    plan_id: UUID,
    dispatched: dict[str, Any],
) -> dict[str, Any]:
    version_num = int(dispatched["version"])
    audit_log_uuid = session.scalar(
        select(EntityVersion.audit_log_id).where(
            EntityVersion.entity_type == "ReplenishmentPlan",
            EntityVersion.entity_id == str(plan_id),
            EntityVersion.version == version_num,
        )
    )
    response: dict[str, Any] = {
        "id": str(plan_id),
        "status": str(dispatched["status"]),
        "version": version_num,
        "approvalId": None,
        "jobId": None,
    }
    if audit_log_uuid is not None:
        response["auditLogId"] = str(audit_log_uuid)
    if "undoId" in dispatched:
        response["undoId"] = dispatched["undoId"]
    if "purchaseOrderId" in dispatched:
        response["purchaseOrderId"] = dispatched["purchaseOrderId"]
    if "line" in dispatched:
        response["line"] = dispatched["line"]
    return response


def set_replenishment_plan_line(
    session: Session,
    principal: Principal,
    plan_id_raw: str,
    line_id_raw: str,
    payload: ReplenishmentPlanSetLineInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """冻结或解冻补货计划行 (medium 风险, 支持 24h 撤销)."""
    permission_service.require(principal, "material_request:write")
    _, w_scope = _check_replenish_scopes(principal, permission_service)

    plan_id = _parse_uuid(plan_id_raw, message="补货计划不存在")
    line_id = _parse_uuid(line_id_raw, message="补货计划行不存在")
    plan = session.get(ReplenishmentPlan, plan_id)
    line = session.get(ReplenishmentPlanLine, line_id)
    if plan is None or line is None or line.plan_id != plan.id:
        raise not_found(message="补货计划行不存在")
    if not warehouse_contains(w_scope, line.warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)

    payload_data = {
        "planId": str(plan.id),
        "lineId": str(line.id),
        **payload.model_dump(by_alias=True, mode="json", exclude_none=True),
    }
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="ReplenishmentPlan.set_lines",
        )
        if replay is not None:
            return _action_response(session, plan.id, cast(dict[str, Any], replay))

    all_lines = _load_plan_lines_by_plan_ids(session, [plan.id])[plan.id]
    _ensure_baseline_entity_version(session, plan, all_lines)

    def business_action() -> dict[str, Any]:
        plan_stmt = select(ReplenishmentPlan).where(ReplenishmentPlan.id == plan_id)
        line_stmt = select(ReplenishmentPlanLine).where(ReplenishmentPlanLine.id == line_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            plan_stmt = plan_stmt.with_for_update()
            line_stmt = line_stmt.with_for_update()
        locked_plan = session.scalar(plan_stmt)
        locked_line = session.scalar(line_stmt)
        if locked_plan is None or locked_line is None or locked_line.plan_id != locked_plan.id:
            raise not_found(message="补货计划行不存在")
        if locked_plan.status != "ready":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅 ready 状态的补货计划可修改冻结标记",
                status_code=409,
            )
        if locked_plan.version != payload.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": payload.expected_version,
                    "actualVersion": locked_plan.version,
                },
            )

        previous_frozen = bool(locked_line.frozen)
        before = {
            "lineId": str(locked_line.id),
            "warehouseId": str(locked_line.warehouse_id),
            "frozen": previous_frozen,
            "status": locked_plan.status,
        }
        now = datetime.now(UTC)
        locked_line.frozen = bool(payload.frozen)
        locked_line.version += 1
        locked_line.updated_at = now
        locked_plan.version += 1
        locked_plan.updated_at = now
        session.flush()

        line_detail = replenishment_plan_line_dict(locked_line)
        after = {
            "lineId": str(locked_line.id),
            "warehouseId": str(locked_line.warehouse_id),
            "frozen": bool(locked_line.frozen),
            "status": locked_plan.status,
        }
        return {
            "id": str(locked_plan.id),
            "status": locked_plan.status,
            "version": int(locked_plan.version),
            "line": line_detail,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "ReplenishmentPlan.revert_set_lines",
                "payload": {
                    "permission": "material_request:write",
                    "lineId": str(locked_line.id),
                    "frozen": previous_frozen,
                },
            },
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="material_request:write",
            risk_tier=RiskTier.MEDIUM,
            action="ReplenishmentPlan.set_lines",
            entity="ReplenishmentPlan",
            entity_id=plan.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _action_response(session, plan.id, dispatched)


def _lookup_supplier_sku_unit_price(
    session: Session,
    *,
    supplier_id: UUID,
    internal_sku: str,
) -> str:
    """从该供应商 + SKU 最近已生效采购单行读取单价, 无历史记录时返回 '0.0000'."""
    price = session.scalar(
        select(PurchaseOrderLine.unit_price)
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderLine.po_id)
        .where(
            PurchaseOrder.supplier_id == supplier_id,
            PurchaseOrder.status.in_(_EFFECTIVE_PO_STATUSES),
            PurchaseOrderLine.internal_sku == internal_sku,
        )
        .order_by(
            PurchaseOrder.updated_at.desc(),
            PurchaseOrder.created_at.desc(),
            PurchaseOrderLine.line_no.asc(),
        )
        .limit(1)
    )
    return "0.0000" if price is None else str(price)


def convert_replenishment_plan_line(
    session: Session,
    principal: Principal,
    plan_id_raw: str,
    line_id_raw: str,
    payload: ReplenishmentPlanConvertInput,
    *,
    permission_service: PermissionService,
    idempotency_key: str | None,
    request_id: str | None,
    tool_call_id: str | None,
) -> dict[str, Any]:
    """将补货计划行转为 CNY 采购单草稿 (medium 风险, 支持 24h 撤销)."""
    permission_service.require(principal, "material_request:submit")
    _, w_scope = _check_replenish_scopes(principal, permission_service)

    plan_id = _parse_uuid(plan_id_raw, message="补货计划不存在")
    line_id = _parse_uuid(line_id_raw, message="补货计划行不存在")
    plan = session.get(ReplenishmentPlan, plan_id)
    line = session.get(ReplenishmentPlanLine, line_id)
    if plan is None or line is None or line.plan_id != plan.id:
        raise not_found(message="补货计划行不存在")

    supplier_id = _parse_uuid(payload.supplier_id, message="供应商不存在")
    supplier_row = session.get(Supplier, supplier_id)
    if supplier_row is None or supplier_row.status not in SUPPLIER_ACTIVE_STATUSES:
        raise not_found(message="供应商不存在")

    if not warehouse_contains(w_scope, line.warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)

    if supplier_row.currency != "CNY":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "非 CNY 供应商转单需要提供汇率",
            details={"rule": "FX_RATE_REQUIRED", "currency": supplier_row.currency},
            status_code=422,
        )

    payload_data = {
        "planId": str(plan.id),
        "lineId": str(line.id),
        **payload.model_dump(by_alias=True, mode="json", exclude_none=True),
    }
    if idempotency_key:
        replay = find_action_replay(
            session,
            principal,
            key=idempotency_key,
            payload=payload_data,
            action="ReplenishmentPlan.lines_convert",
        )
        if replay is not None:
            return _action_response(session, plan.id, cast(dict[str, Any], replay))

    all_lines = _load_plan_lines_by_plan_ids(session, [plan.id])[plan.id]
    _ensure_baseline_entity_version(session, plan, all_lines)
    po_id = uuid4()

    def business_action() -> dict[str, Any]:
        plan_stmt = select(ReplenishmentPlan).where(ReplenishmentPlan.id == plan_id)
        line_stmt = select(ReplenishmentPlanLine).where(ReplenishmentPlanLine.id == line_id)
        if session.bind is not None and session.bind.dialect.name != "sqlite":
            plan_stmt = plan_stmt.with_for_update()
            line_stmt = line_stmt.with_for_update()
        locked_plan = session.scalar(plan_stmt)
        locked_line = session.scalar(line_stmt)
        if locked_plan is None or locked_line is None or locked_line.plan_id != locked_plan.id:
            raise not_found(message="补货计划行不存在")
        if locked_plan.status != "ready":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅 ready 状态的补货计划可执行转单",
                status_code=409,
            )
        if locked_line.converted_po_id is not None:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "该补货计划行已转为采购单, 不得重复转单",
                status_code=409,
            )
        if locked_plan.version != payload.expected_version:
            raise APIError(
                ErrorCode.CONFLICT_VERSION,
                "实体版本已变化",
                details={
                    "expectedVersion": payload.expected_version,
                    "actualVersion": locked_plan.version,
                },
            )
        if int(locked_line.rounded_qty) < 1:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "建议补货数量不足 1 件, 不可转为采购单",
                details={"roundedQty": int(locked_line.rounded_qty)},
                status_code=422,
            )

        unit_price = _lookup_supplier_sku_unit_price(
            session,
            supplier_id=supplier_id,
            internal_sku=locked_line.internal_sku,
        )
        qty = int(locked_line.rounded_qty)
        line_amount_minor = _round_half_up_fraction(qty * Fraction(unit_price) * 10000)
        amount_dec = Decimal(line_amount_minor).scaleb(-4)
        now = datetime.now(UTC)
        expected_at = now + timedelta(days=int(locked_line.lead_time_days))

        po_row = PurchaseOrder(
            id=po_id,
            supplier_id=supplier_id,
            warehouse_id=locked_line.warehouse_id,
            currency="CNY",
            fx_rate=None,
            status="draft",
            total_amount=amount_dec,
            base_total_amount=amount_dec,
            origin="agent" if principal.is_agent else "human",
            from_plan_line_id=locked_line.id,
            from_rfq_id=None,
            provenance_json=_provenance(principal, "ReplenishmentPlan.lines_convert"),
            version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(po_row)
        po_line = PurchaseOrderLine(
            id=uuid4(),
            po_id=po_id,
            line_no=1,
            internal_sku=locked_line.internal_sku,
            qty=qty,
            received_qty=0,
            returned_qty=0,
            unit_price=unit_price,
            expected_at=expected_at,
            line_amount=amount_dec,
            base_line_amount=amount_dec,
        )
        session.add(po_line)
        session.flush()

        po_detail = purchase_order_detail_dict(po_row, load_po_lines(session, po_id), "draft")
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

        previous_frozen = bool(locked_line.frozen)
        before = {
            "lineId": str(locked_line.id),
            "warehouseId": str(locked_line.warehouse_id),
            "frozen": previous_frozen,
            "convertedPurchaseOrderId": None,
        }
        locked_line.converted_po_id = po_id
        locked_line.frozen = True
        locked_line.version += 1
        locked_line.updated_at = now
        locked_plan.version += 1
        locked_plan.updated_at = now
        session.flush()

        line_detail = replenishment_plan_line_dict(locked_line)
        after = {
            "lineId": str(locked_line.id),
            "warehouseId": str(locked_line.warehouse_id),
            "frozen": True,
            "convertedPurchaseOrderId": str(po_id),
        }
        return {
            "id": str(locked_plan.id),
            "status": locked_plan.status,
            "version": int(locked_plan.version),
            "purchaseOrderId": str(po_id),
            "line": line_detail,
            **action_audit(before=before, after=after),
            "undo": {
                "action": "ReplenishmentPlan.revert_convert",
                "payload": {
                    "permission": "material_request:submit",
                    "lineId": str(locked_line.id),
                    "poId": str(po_id),
                    "frozen": previous_frozen,
                },
            },
        }

    dispatched = cast(
        dict[str, Any],
        _dispatcher(session, permission_service).dispatch(
            principal=principal,
            permission="material_request:submit",
            risk_tier=RiskTier.MEDIUM,
            action="ReplenishmentPlan.lines_convert",
            entity="ReplenishmentPlan",
            entity_id=plan.id,
            payload=payload_data,
            expected_version=payload.expected_version,
            idempotency_key=idempotency_key,
            request_id=request_id,
            tool_call_id=tool_call_id,
            business_action=business_action,
        ),
    )
    return _action_response(session, plan.id, dispatched)


__all__ = [
    "ReplenishmentPlanConvertInput",
    "ReplenishmentPlanCreateInput",
    "ReplenishmentPlanSetLineInput",
    "convert_replenishment_plan_line",
    "create_replenishment_plan",
    "get_latest_replenishment_plan",
    "get_replenishment_plan",
    "list_replenishment_plans",
    "replenishment_plan_dict",
    "replenishment_plan_line_dict",
    "set_replenishment_plan_line",
]
