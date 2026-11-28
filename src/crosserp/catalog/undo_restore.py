"""按实体版本前快照回退目录实体。新建动作的反向停用也在这里执行。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from crosserp.api.errors import APIError, ErrorCode, not_found
from crosserp.catalog.bundles import bundle_in_store_scope, deactivate_bundle
from crosserp.catalog.sku import ensure_store_allowed
from crosserp.db.schema import (
    AdCampaign,
    AdSpendDaily,
    AgentRun,
    AgentSuggestion,
    Approval,
    Brand,
    Bundle,
    Carrier,
    Category,
    CleansingIssue,
    CleansingIssueTransfer,
    CrmContact,
    CrmCustomer,
    CrmLead,
    CrmOpportunity,
    DedupCandidate,
    DemandFactor,
    ExportRebateCase,
    FreightCheck,
    HrLeaveRequest,
    ImportBatch,
    IntegrationImportStaging,
    InventoryAlert,
    InventoryDoc,
    InventoryDocLine,
    Issue,
    KbFolder,
    KbPage,
    KbPageVersion,
    KbQaPair,
    KbSpace,
    Listing,
    Match,
    Notification,
    NotifyChannel,
    OfficeAnnouncement,
    OfficeAsset,
    OfficeContract,
    OfficeSupply,
    OfficeSupplyRequest,
    OrderException,
    OrderLine,
    PurchaseContract,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseReturn,
    PurchaseReturnLine,
    RateCard,
    ReconRun,
    ReplenishmentPlan,
    ReplenishmentPlanLine,
    Report,
    ReportRun,
    Rfq,
    RfqLine,
    RfqQuote,
    SalesOrder,
    SalesOrderLine,
    SalesReturn,
    Settlement,
    Shipment,
    ShipmentCharge,
    ShipmentLine,
    Sku,
    SkuMapping,
    StockCount,
    StockCountLine,
    StockMovement,
    Store,
    Supplier,
    SupplierStatement,
    TrackingEvent,
    TravelRequest,
    TwinDrift,
    Voucher,
    VoucherLine,
    Warehouse,
)
from crosserp.exp.scope import ensure_exp_record_writable, resolve_exp_scope
from crosserp.hr.scope import ensure_hr_record_writable, resolve_hr_scope
from crosserp.iam.scope import AllStores, AllWarehouses, store_contains, warehouse_contains
from crosserp.inv.warehouse import (
    TRANSIT_WAREHOUSE_ID,
    WAREHOUSE_STATUSES,
    WRITABLE_WAREHOUSE_KINDS,
)
from crosserp.logi.carriers import CARRIER_STATUSES, RATE_CARD_CHARGE_BASES
from crosserp.logi.freight import freight_check_dict
from crosserp.logi.tracking import tracking_event_dict
from crosserp.platform.approval_effect import bind_undo_restore
from crosserp.platform.dispatcher import action_audit
from crosserp.platform.permissions import PermissionService
from crosserp.platform.principal import Principal

UNDO_UNSUPPORTED = "该实体不支持撤销"
EMPTY_BEFORE = "撤销前快照没有可回退字段"


class CatalogUndoRestore:
    """目录实体的字段回退与新建反向动作。"""

    def supports(self, entity_type: str) -> bool:
        return entity_type in _MODEL or entity_type in _CUSTOM

    def restorable_fields(self, entity_type: str) -> frozenset[str]:
        if entity_type == "StockCount":
            return frozenset({"status", "lines"})
        if entity_type == "SalesOrder":
            return frozenset({"status", "exists"})
        if entity_type == "RateCard":
            return frozenset({"chargeBasis", "currency", "zone", "bands"})
        if entity_type == "Shipment":
            return frozenset({"exists"})
        if entity_type == "TrackingEvent":
            return frozenset({"_reverse"})
        if entity_type == "PurchaseContract":
            return frozenset({"exists"})
        if entity_type == "PurchaseOrder":
            return frozenset({"exists"})
        if entity_type == "PurchaseReturn":
            return frozenset({"exists"})
        if entity_type == "SupplierStatement":
            return frozenset({"exists"})
        if entity_type == "Rfq":
            return frozenset({"status", "quote", "awardedPoId"})
        if entity_type == "DemandFactor":
            return frozenset({"exists"})
        if entity_type == "ReplenishmentPlan":
            return frozenset({"_reverse"})
        if entity_type == "CleansingIssue":
            return frozenset({"status", "handler", "version"})
        if entity_type == "Notification":
            return frozenset({"status", "readAt"})
        if entity_type == "NotifyChannel":
            return frozenset({"lastTestedAt", "lastTestDelivery"})
        if entity_type == "Report":
            return frozenset({"_reverse"})
        if entity_type == "ExportRebateCase":
            return frozenset(
                {
                    "docs",
                    "docs_json",
                    "completeness",
                    "status",
                    "validationSummary",
                    "validation_summary_json",
                }
            )
        if entity_type in {
            "TravelRequest",
            "LeaveRequest",
            "Customer",
            "Lead",
            "Opportunity",
            "OfficeContract",
            "Asset",
            "Announcement",
            "SupplyRequest",
        }:
            return frozenset({"_reverse"})
        if entity_type == "TwinDrift":
            return frozenset(
                {
                    "status",
                    "handler",
                    "agentAttempts",
                    "agent_attempts",
                    "assigneeUserId",
                    "assignee_user_id",
                    "correctionRef",
                    "correction_ref",
                    "resolutionNote",
                    "resolution_note",
                    "escalation",
                    "escalation_json",
                }
            )
        if entity_type in _CUSTOM:
            return frozenset({"status", "resolutionNote"})
        if entity_type not in _RESTORABLE:
            raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)
        return _RESTORABLE[entity_type]

    def restore(
        self, session: Session, entity_type: str, entity_id: str, before: dict[str, Any]
    ) -> None:
        if not self.supports(entity_type):
            raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)
        if entity_type in _CUSTOM:
            _CUSTOM[entity_type](session, entity_id, before)
            return
        present = [name for name in self.restorable_fields(entity_type) if name in before]
        if not present:
            raise APIError(ErrorCode.VALIDATION_FAILED, EMPTY_BEFORE)
        model = _MODEL[entity_type]
        row: Any = session.get(model, UUID(entity_id))
        if row is None:
            raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
        _FIELDS[entity_type](row, before)
        row.updated_at = datetime.now(UTC)
        if entity_type != "Sku":
            row.version = int(row.version) + 1
        session.flush()

    def apply_reverse(
        self,
        session: Session,
        *,
        action: str,
        entity_id: str,
        payload: dict[str, Any],
        principal: Principal,
        permission_service: PermissionService,
    ) -> dict[str, Any]:
        if action not in _REVERSE:
            raise APIError(ErrorCode.VALIDATION_FAILED, "撤销反向动作未注册")
        return _REVERSE[action](session, entity_id, payload, principal, permission_service)


def supports_undo(entity_type: str) -> bool:
    return CATALOG_UNDO_RESTORE.supports(entity_type)


def restore_entity(
    session: Session, entity_type: str, entity_id: str, before: dict[str, Any]
) -> None:
    CATALOG_UNDO_RESTORE.restore(session, entity_type, entity_id, before)


def _text(row: Any, before: dict[str, Any], *names: str) -> None:
    for name in names:
        if name in before:
            setattr(row, _snake(name), before[name])


def _store(row: Store, before: dict[str, Any]) -> None:
    _text(row, before, "name", "platform", "marketplace", "currency", "legalEntity")


def _warehouse(row: Warehouse, before: dict[str, Any]) -> None:
    if "name" in before:
        row.name = str(before["name"])
    if "kind" in before:
        kind = str(before["kind"])
        if kind not in WRITABLE_WAREHOUSE_KINDS:
            raise APIError(
                ErrorCode.VALIDATION_FAILED,
                "仓库类型无效",
                details={"rule": "KIND_TRANSIT_FORBIDDEN"} if kind == "transit" else {"kind": kind},
                status_code=422,
            )
        row.kind = kind
    if "country" in before:
        row.country = str(before["country"])
    if "owner" in before:
        row.owner = None if before["owner"] is None else str(before["owner"])
    if "status" in before:
        status = str(before["status"])
        if status not in WAREHOUSE_STATUSES:
            raise APIError(ErrorCode.VALIDATION_FAILED, "仓库状态无效", status_code=422)
        row.status = status


def _brand(row: Brand, before: dict[str, Any]) -> None:
    _text(row, before, "name", "active")


def _category(row: Category, before: dict[str, Any]) -> None:
    _text(row, before, "name", "active")


def _listing(row: Listing, before: dict[str, Any]) -> None:
    _text(row, before, "status", "asin")


def _sku(row: Sku, before: dict[str, Any]) -> None:
    _text(row, before, "title", "active")


def _mapping(row: SkuMapping, before: dict[str, Any]) -> None:
    _text(row, before, "state", "internalSku")


def _cleansing_issue_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退清洗问题处理或转交状态; 撤销 escalate 时同步清理仍关联该 transferId 的未读通知."""
    row = session.get(CleansingIssue, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    is_escalate_undo = row.status == "escalated" and (
        "escalation" in before or "assigneeUserId" in before
    )
    if "status" in before:
        row.status = str(before["status"])
    if "handler" in before:
        row.handler = before["handler"]
    if "assigneeUserId" in before:
        raw_assignee = before["assigneeUserId"]
        row.assignee_user_id = None if raw_assignee is None else UUID(str(raw_assignee))
    if "escalation" in before:
        row.escalation_json = before["escalation"]
        flag_modified(row, "escalation_json")
    if "resolution" in before:
        row.resolution_json = before["resolution"]
        flag_modified(row, "resolution_json")
    if is_escalate_undo:
        transfer_id = session.scalar(
            select(CleansingIssueTransfer.id)
            .where(CleansingIssueTransfer.issue_id == row.id)
            .order_by(CleansingIssueTransfer.created_at.desc(), CleansingIssueTransfer.id.desc())
            .limit(1)
        )
        if transfer_id is not None:
            unread_notifications = list(
                session.scalars(
                    select(Notification).where(
                        Notification.ref_entity == "CleansingIssue",
                        Notification.ref_id == str(row.id),
                        Notification.kind == "approval",
                        Notification.status == "unread",
                    )
                )
            )
            for notif in unread_notifications:
                payload = notif.payload_json
                if (
                    payload is not None
                    and "transferId" in payload
                    and payload["transferId"] == str(transfer_id)
                ):
                    session.delete(notif)
    _touch(row, bump_version=True)
    session.flush()


def _notification_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退站内消息已读状态."""
    row = session.get(Notification, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if "status" in before:
        row.status = str(before["status"])
    if "readAt" in before:
        raw_read_at = before["readAt"]
        row.read_at = (
            None
            if raw_read_at is None
            else datetime.fromisoformat(str(raw_read_at)).astimezone(UTC)
        )
    session.flush()


def _notify_channel_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退通知渠道最近测试状态."""
    row = session.get(NotifyChannel, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if "lastTestedAt" in before and before["lastTestedAt"] is not None:
        row.last_tested_at = datetime.fromisoformat(str(before["lastTestedAt"])).astimezone(UTC)
    else:
        row.last_tested_at = None
    if "lastTestDelivery" in before and before["lastTestDelivery"] is not None:
        row.last_test_delivery = str(before["lastTestDelivery"])
    else:
        row.last_test_delivery = None
    _touch(row, bump_version=True)
    session.flush()


def _dedup_candidate(row: DedupCandidate, before: dict[str, Any]) -> None:
    if "status" in before:
        row.status = str(before["status"])
    if "version" in before:
        row.version = int(before["version"])


def _ingest_batch(row: ImportBatch, before: dict[str, Any]) -> None:
    if "status" in before:
        row.status = str(before["status"])
    if "projectedCount" in before:
        row.projected_count = int(before["projectedCount"])
    if "counts" in before:
        row.counts_json = before["counts"]
    if "version" in before:
        row.version = int(before["version"])


def _bundle(row: Bundle, before: dict[str, Any]) -> None:
    if "bundleSku" in before:
        row.bundle_sku = before["bundleSku"]
    if "components" in before:
        row.components_json = before["components"]
    if "active" in before:
        row.active = before["active"]


def _inventory_doc(row: InventoryDoc, before: dict[str, Any]) -> None:
    if "status" in before:
        row.status = str(before["status"])


def _inventory_alert(row: InventoryAlert, before: dict[str, Any]) -> None:
    if "status" in before:
        row.status = str(before["status"])
    if "ackedBy" in before:
        raw_acked_by = before["ackedBy"]
        row.acked_by = None if raw_acked_by is None else UUID(str(raw_acked_by))
    if "ackedAt" in before:
        raw_acked_at = before["ackedAt"]
        row.acked_at = None if raw_acked_at is None else datetime.fromisoformat(str(raw_acked_at))


def _order_exception(row: OrderException, before: dict[str, Any]) -> None:
    """回退异常订单状态、标签与处置备注(版本号由 restore() 统一递增以对齐 EntityVersion)."""
    if "status" in before:
        row.status = str(before["status"])
    if "tags" in before:
        row.tags_json = list(before["tags"])
        flag_modified(row, "tags_json")
    if "resolutionNote" in before:
        note = before["resolutionNote"]
        row.resolution_note = None if note is None else str(note)


def _carrier(row: Carrier, before: dict[str, Any]) -> None:
    if "name" in before:
        row.name = str(before["name"])
    if "status" in before:
        status = str(before["status"])
        if status not in CARRIER_STATUSES:
            raise APIError(ErrorCode.VALIDATION_FAILED, "承运商状态无效", status_code=422)
        row.status = status


def _supplier(row: Supplier, before: dict[str, Any]) -> None:
    if "status" in before:
        status = str(before["status"])
        if status not in {"active", "blocked"}:
            raise APIError(ErrorCode.VALIDATION_FAILED, "供应商状态无效", status_code=422)
        row.status = status


def _snake(name: str) -> str:
    names = {
        "internalSku": "internal_sku",
        "bundleSku": "bundle_sku",
        "legalEntity": "legal_entity",
    }
    if name in names:
        return names[name]
    return name


def _touch(row: Any, *, bump_version: bool) -> None:
    row.updated_at = datetime.now(UTC)
    if bump_version:
        row.version = int(row.version) + 1


def _load(session: Session, model: type[Any], entity_id: str) -> Any:
    row = session.get(model, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    return row


def _require_key(payload: dict[str, Any], key: str, action: str) -> Any:
    if key not in payload:
        raise APIError(ErrorCode.VALIDATION_FAILED, f"{action} 撤销缺少 {key}")
    return payload[key]


def _reverse_brand_status(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    _principal: Principal,
    _permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, Brand, entity_id)
    active = bool(_require_key(payload, "active", "Brand.status"))
    previous = bool(row.active)
    row.active = active
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before={"active": previous}, after={"active": row.active}))


def _reverse_sku_update(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, Sku, entity_id)
    ensure_store_allowed(principal, row.store_id, permission_service)
    active = bool(_require_key(payload, "active", "Sku.update"))
    previous = bool(row.active)
    row.active = active
    _touch(row, bump_version=False)
    session.flush()
    return dict(action_audit(before={"active": previous}, after={"active": row.active}))


def _reverse_bundle_deactivate(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, Bundle, entity_id)
    if not bundle_in_store_scope(session, row, principal, permission_service):
        raise not_found(message="组合装不存在")
    if not row.active:
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "组合装已作废")
    before, after = deactivate_bundle(session, row)
    return dict(action_audit(before=before, after=after))


def _reverse_listing_status(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    _principal: Principal,
    _permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, Listing, entity_id)
    status = str(_require_key(payload, "status", "Listing.status"))
    previous = row.status
    row.status = status
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before={"status": previous}, after={"status": row.status}))


def _reverse_category_status(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    _principal: Principal,
    _permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, Category, entity_id)
    status = str(_require_key(payload, "status", "Category.status"))
    previous = bool(row.active)
    row.active = status == "active"
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before={"active": previous}, after={"active": row.active}))


def _reverse_mapping_delete(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    _principal: Principal,
    _permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, SkuMapping, entity_id)
    previous = row.state
    if previous == "rejected":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "映射已停用")
    row.state = "rejected"
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before={"state": previous}, after={"state": row.state}))


def _reverse_ingest_supersede(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """创建导入的撤销按目录动作标记替代. 不删除原件."""
    row = _load(session, ImportBatch, entity_id)
    owner_id = principal.effective_user_id
    if owner_id is None or row.created_by != owner_id:
        raise not_found()
    _require_batch_stores(session, row.id, permission_service.store_scope(principal, "IngestBatch"))
    previous = row.status
    row.status = "superseded"
    row.version = int(row.version) + 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    return dict(action_audit(before={"status": previous}, after={"status": row.status}))


def _reverse_warehouse_status(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, Warehouse, entity_id)
    if row.id == TRANSIT_WAREHOUSE_ID or row.kind == "transit":
        raise APIError(
            ErrorCode.VALIDATION_FAILED,
            "不得修改系统在途仓状态",
            details={"rule": "KIND_TRANSIT_FORBIDDEN"},
            status_code=422,
        )
    scope = permission_service.warehouse_scope(principal, "Warehouse")
    if isinstance(scope, AllWarehouses):
        pass
    elif row.id not in scope:
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")
    status = str(_require_key(payload, "status", "Warehouse.status"))
    if status not in WAREHOUSE_STATUSES:
        raise APIError(ErrorCode.VALIDATION_FAILED, "仓库状态无效", status_code=422)
    previous = row.status
    row.status = status
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before={"status": previous}, after={"status": row.status}))


def _reverse_carrier_status(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    _principal: Principal,
    _permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, Carrier, entity_id)
    status = str(_require_key(payload, "status", "Carrier.status"))
    if status not in CARRIER_STATUSES:
        raise APIError(ErrorCode.VALIDATION_FAILED, "承运商状态无效", status_code=422)
    previous = row.status
    if previous == status:
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "承运商已处于目标状态", status_code=409)
    row.status = status
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before={"status": previous}, after={"status": row.status}))


def _reverse_rate_card_delete_created(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    _principal: Principal,
    _permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, RateCard, entity_id)
    before = {
        "id": str(row.id),
        "carrierId": str(row.carrier_id),
        "chargeBasis": row.charge_basis,
        "currency": row.currency,
        "zone": row.zone,
        "bands": [dict(item) for item in row.bands_json],
        "version": row.version,
    }
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _reverse_shipment_cancel_planned(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Shipment.create 新建的 planned 状态头程运单 (需双仓范围且无审批或流水)."""
    row = _load(session, Shipment, entity_id)
    permission_service.store_scope(principal, "Shipment")
    w_scope = permission_service.warehouse_scope(principal, "Shipment")
    if not (
        warehouse_contains(w_scope, row.origin_warehouse_id)
        and warehouse_contains(w_scope, row.destination_warehouse_id)
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if row.status != "planned":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 planned 状态的头程运单可撤销",
            status_code=409,
        )
    pending_approval = session.scalar(
        select(Approval.id).where(
            Approval.target_type == "Shipment",
            Approval.target_id == str(row.id),
            Approval.state.in_(("pending", "awaiting_initiator")),
        )
    )
    if pending_approval is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的头程动作, 不可撤销",
            status_code=409,
        )
    has_charge = session.scalar(
        select(ShipmentCharge.id).where(ShipmentCharge.shipment_id == row.id).limit(1)
    )
    has_event = session.scalar(
        select(TrackingEvent.id).where(TrackingEvent.shipment_id == row.id).limit(1)
    )
    has_check = session.scalar(
        select(FreightCheck.id).where(FreightCheck.shipment_id == row.id).limit(1)
    )
    has_stock_mv = session.scalar(
        select(StockMovement.id).where(StockMovement.source_id == row.id).limit(1)
    )
    if (
        has_charge is not None
        or has_event is not None
        or has_check is not None
        or has_stock_mv is not None
    ):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "头程运单已产生费用、轨迹或库存流水, 不可撤销",
            status_code=409,
        )

    lines = list(
        session.scalars(
            select(ShipmentLine)
            .where(ShipmentLine.shipment_id == row.id)
            .order_by(ShipmentLine.line_no.asc(), ShipmentLine.id.asc())
        )
    )
    before: dict[str, Any] = {
        "id": str(row.id),
        "carrierId": str(row.carrier_id),
        "originWarehouseId": str(row.origin_warehouse_id),
        "destinationWarehouseId": str(row.destination_warehouse_id),
        "status": row.status,
        "version": row.version,
        "lines": [
            {
                "internalSku": line.internal_sku,
                "qty": line.qty,
                **({} if line.batch_id is None else {"batchId": str(line.batch_id)}),
            }
            for line in lines
        ],
    }
    if row.eta is not None:
        before["eta"] = row.eta.isoformat()

    session.execute(delete(FreightCheck).where(FreightCheck.shipment_id == row.id))
    session.execute(delete(ShipmentCharge).where(ShipmentCharge.shipment_id == row.id))
    session.execute(delete(TrackingEvent).where(TrackingEvent.shipment_id == row.id))
    session.execute(delete(ShipmentLine).where(ShipmentLine.shipment_id == row.id))
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _reverse_inventory_doc_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    row = _load(session, InventoryDoc, entity_id)
    scope = permission_service.warehouse_scope(principal, "InventoryDoc")
    if isinstance(scope, AllWarehouses):
        pass
    elif row.kind == "transfer":
        if not (
            warehouse_contains(scope, row.source_warehouse_id)
            and warehouse_contains(scope, row.destination_warehouse_id)
        ):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")
    elif not warehouse_contains(scope, row.warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿状态的库存单据可撤销",
            status_code=409,
        )
    previous = row.status
    row.status = "cancelled"
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before={"status": previous}, after={"status": row.status}))


def _reverse_stock_count_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    from crosserp.inv.counts import has_pending_submit_approval

    row = _load(session, StockCount, entity_id)
    scope = permission_service.warehouse_scope(principal, "StockCount")
    if isinstance(scope, AllWarehouses):
        pass
    elif not warehouse_contains(scope, row.warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围")
    if row.status not in {"draft", "counting"} or has_pending_submit_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前状态的盘点单不可撤销作废",
            status_code=409,
        )
    previous = row.status
    row.status = "cancelled"
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before={"status": previous}, after={"status": row.status}))


def _reverse_sales_return_cancel(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 SalesOrder.returns 登记的未处置退货单."""
    return_id = UUID(str(_require_key(payload, "returnId", "SalesReturn.cancel")))
    row = _load(session, SalesReturn, str(return_id))
    order = _load(session, SalesOrder, entity_id)
    if row.order_id != order.id:
        raise APIError(ErrorCode.VALIDATION_FAILED, "退货单与原订单不匹配", status_code=422)

    s_scope = permission_service.store_scope(principal, "SalesReturn")
    w_scope = permission_service.warehouse_scope(principal, "SalesReturn")
    if not store_contains(s_scope, row.store_id) or (
        row.warehouse_id is not None and not warehouse_contains(w_scope, row.warehouse_id)
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出数据范围", status_code=403)
    if order.warehouse_id is not None and not warehouse_contains(w_scope, order.warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)

    if row.status not in {"registered", "received"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前状态的退货单不可撤销",
            status_code=409,
        )
    pending_approval = session.scalar(
        select(Approval.id).where(
            Approval.target_type == "SalesReturn",
            Approval.target_id == str(row.id),
            Approval.state.in_(("pending", "awaiting_initiator")),
        )
    )
    if pending_approval is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的退货处置单, 不可撤销",
            status_code=409,
        )

    previous = row.status
    row.status = "cancelled"
    _touch(row, bump_version=True)
    _touch(order, bump_version=True)
    session.flush()
    return dict(
        action_audit(
            before={"returnId": str(row.id), "status": previous},
            after={"returnId": str(row.id), "status": row.status},
        )
    )


def _require_batch_stores(
    session: Session, batch_id: UUID, scope: AllStores | frozenset[UUID]
) -> None:
    if isinstance(scope, AllStores):
        return
    produced = [
        *session.scalars(select(Settlement.store_id).where(Settlement.source_batch_id == batch_id)),
        *session.scalars(select(OrderLine.store_id).where(OrderLine.source_batch_id == batch_id)),
    ]
    if not produced or any(not store_contains(scope, store_id) for store_id in produced):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)


def _recon_run(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """创建对账运行的撤销删除该运行。有前快照时只回写状态。"""
    row = session.get(ReconRun, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if not before:
        session.execute(delete(Match).where(Match.recon_run_id == row.id))
        session.execute(delete(Issue).where(Issue.recon_run_id == row.id))
        session.delete(row)
        session.flush()
        return
    if "status" in before:
        row.status = str(before["status"])
    session.flush()


def _recon_issue(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    row = session.get(Issue, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if "status" in before:
        row.status = str(before["status"])
    if "resolutionNote" in before:
        note = before["resolutionNote"]
        row.resolution_note = None if note is None else str(note)
    session.flush()


def _stock_count_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退 StockCount.set_lines 写入的状态、实盘行数量与版本号."""
    from crosserp.inv.counts import has_pending_submit_approval

    row = session.get(StockCount, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if row.status not in {"draft", "counting"} or has_pending_submit_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "当前状态的盘点单不可回退实盘数量",
            status_code=409,
        )
    if "status" in before:
        row.status = str(before["status"])
    if "lines" in before:
        for item in before["lines"]:
            line_row = session.get(StockCountLine, UUID(str(item["lineId"])))
            if line_row is not None and line_row.count_id == row.id:
                line_row.count_qty = item["countQty"]
    _touch(row, bump_version=True)
    session.flush()


def _sales_order_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退 SalesOrder 投射状态或删除新建的投射订单草稿。"""
    from decimal import Decimal

    row = session.get(SalesOrder, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if "exists" in before and before["exists"] is False:
        session.execute(delete(OrderException).where(OrderException.order_id == row.id))
        session.execute(delete(SalesOrderLine).where(SalesOrderLine.order_id == row.id))
        session.delete(row)
        session.flush()
        return
    if "status" in before:
        row.status = str(before["status"])
    if "fulfillment" in before:
        row.fulfillment = str(before["fulfillment"])
    if "warehouseId" in before:
        raw_wh = before["warehouseId"]
        row.warehouse_id = None if raw_wh is None else UUID(str(raw_wh))
    if "trackingNo" in before:
        raw_tn = before["trackingNo"]
        row.tracking_no = None if raw_tn is None else str(raw_tn)
    if "shippedAt" in before:
        raw_shipped = before["shippedAt"]
        row.shipped_at = None if raw_shipped is None else datetime.fromisoformat(str(raw_shipped))
    if "refund" in before and before["refund"] is not None:
        refund_data = before["refund"]
        row.refund_amount_minor = Decimal(int(refund_data["amountMinor"])).scaleb(-4)
        row.currency = str(refund_data["currency"])
    _touch(row, bump_version=True)
    session.flush()


def _rate_card_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退 RateCard.update 写入的计费基准、币种、区域、价格带与版本号。"""
    row = session.get(RateCard, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if not any(key in before for key in ("chargeBasis", "currency", "zone", "bands")):
        raise APIError(ErrorCode.VALIDATION_FAILED, EMPTY_BEFORE)
    if "chargeBasis" in before:
        charge_basis = str(before["chargeBasis"])
        if charge_basis not in RATE_CARD_CHARGE_BASES:
            raise APIError(ErrorCode.VALIDATION_FAILED, "计费基准无效", status_code=422)
        row.charge_basis = charge_basis
    if "currency" in before:
        row.currency = str(before["currency"])
    if "zone" in before:
        row.zone = str(before["zone"])
    if "bands" in before:
        row.bands_json = [dict(item) for item in before["bands"]]
        flag_modified(row, "bands_json")
    _touch(row, bump_version=True)
    session.flush()


def _shipment_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _tracking_event_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退 TrackingEvent 投射或归类: 新建则删除并还原 Shipment.last_tracking_at, 否则还原旧字段."""
    row = session.get(TrackingEvent, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")

    shipment_id_raw = before["shipmentId"] if "shipmentId" in before else str(row.shipment_id)
    shipment = session.get(Shipment, UUID(str(shipment_id_raw)))
    if shipment is not None and "shipmentLastTrackingAt" in before:
        raw_last = before["shipmentLastTrackingAt"]
        restored_last = (
            None if raw_last is None else datetime.fromisoformat(str(raw_last)).astimezone(UTC)
        )
        current_last = (
            None if shipment.last_tracking_at is None else shipment.last_tracking_at.astimezone(UTC)
        )
        if current_last != restored_last:
            shipment.last_tracking_at = restored_last
            shipment.version += 1
            shipment.updated_at = datetime.now(UTC)

    if "exists" in before and before["exists"] is False:
        session.delete(row)
        session.flush()
        return

    if "occurredAt" in before:
        row.occurred_at = datetime.fromisoformat(str(before["occurredAt"])).astimezone(UTC)
    if "status" in before:
        row.status = str(before["status"])
    if "location" in before:
        row.location = str(before["location"])
    if "tags" in before:
        row.tags_json = list(before["tags"])
        flag_modified(row, "tags_json")
    _touch(row, bump_version=True)
    session.flush()


def _reverse_tracking_event(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 TrackingEvent 投射或归类前校验双仓 warehouse_scope, 再委托 _CUSTOM 还原."""
    row = _load(session, TrackingEvent, entity_id)
    permission_service.store_scope(principal, "TrackingEvent")
    w_scope = permission_service.warehouse_scope(principal, "TrackingEvent")
    shipment = session.get(Shipment, row.shipment_id)
    if shipment is None:
        raise not_found(message="关联头程运单不存在")
    if not (
        warehouse_contains(w_scope, shipment.origin_warehouse_id)
        and warehouse_contains(w_scope, shipment.destination_warehouse_id)
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if "before" not in payload:
        raise APIError(ErrorCode.VALIDATION_FAILED, EMPTY_BEFORE)
    before = dict(payload["before"])
    current_snapshot = tracking_event_dict(row)
    _tracking_event_restore(session, entity_id, before)
    after_snapshot: dict[str, Any] | None = (
        None if "exists" in before and before["exists"] is False else tracking_event_dict(row)
    )
    return dict(action_audit(before=current_snapshot, after=after_snapshot))


def _freight_check_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退 FreightCheck 外部账单投射: 新建则删除, 否则还原旧账单金额/币种与版本号."""
    row = session.get(FreightCheck, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if row.status != "open":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 open 状态的运费核对单可撤销投射",
            status_code=409,
        )
    pending_approval = session.scalar(
        select(Approval.id).where(
            Approval.target_type == "FreightCheck",
            Approval.target_id == str(row.id),
            Approval.state.in_(("pending", "awaiting_initiator")),
        )
    )
    if pending_approval is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的运费核对动作, 不可撤销",
            status_code=409,
        )
    if "exists" in before and before["exists"] is False:
        session.delete(row)
        session.flush()
        return
    if "billedAmountMinor" not in before or "billedCurrency" not in before:
        raise APIError(ErrorCode.VALIDATION_FAILED, EMPTY_BEFORE)
    row.billed_amount = Decimal(int(before["billedAmountMinor"])).scaleb(-4)
    row.billed_currency = str(before["billedCurrency"])
    if "expectedAmountMinor" in before and "expectedCurrency" in before:
        row.expected_amount = Decimal(int(before["expectedAmountMinor"])).scaleb(-4)
        row.expected_currency = str(before["expectedCurrency"])
    _touch(row, bump_version=True)
    session.flush()


def _reverse_freight_check(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 FreightCheck 投射前校验双仓 warehouse_scope, 再委托 _freight_check_restore."""
    row = _load(session, FreightCheck, entity_id)
    permission_service.store_scope(principal, "FreightCheck")
    w_scope = permission_service.warehouse_scope(principal, "FreightCheck")
    shipment = session.get(Shipment, row.shipment_id)
    if shipment is None:
        raise not_found(message="关联头程运单不存在")
    if not (
        warehouse_contains(w_scope, shipment.origin_warehouse_id)
        and warehouse_contains(w_scope, shipment.destination_warehouse_id)
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if "before" not in payload:
        raise APIError(ErrorCode.VALIDATION_FAILED, EMPTY_BEFORE)
    before = dict(payload["before"])
    current_snapshot = freight_check_dict(row)
    _freight_check_restore(session, entity_id, before)
    after_snapshot: dict[str, Any] | None = (
        None if "exists" in before and before["exists"] is False else freight_check_dict(row)
    )
    return dict(action_audit(before=current_snapshot, after=after_snapshot))


def _purchase_contract_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _reverse_purchase_contract_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 PurchaseContract.create 新建的草稿采购合同."""
    from crosserp.proc.contracts import purchase_contract_detail_dict

    row = _load(session, PurchaseContract, entity_id)
    permission_service.store_scope(principal, "PurchaseContract")
    permission_service.warehouse_scope(principal, "PurchaseContract")
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 draft 状态的采购合同可撤销删除",
            status_code=409,
        )
    pending_approval = session.scalar(
        select(Approval.id).where(
            Approval.target_type == "PurchaseContract",
            Approval.target_id == str(row.id),
            Approval.state.in_(("pending", "awaiting_initiator")),
        )
    )
    if pending_approval is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的采购合同动作, 不可撤销",
            status_code=409,
        )
    before = purchase_contract_detail_dict(row)
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _purchase_order_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _reverse_purchase_order_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 PurchaseOrder.create 新建的草稿采购单."""
    from crosserp.proc.orders import (
        has_pending_po_submit_approval,
        load_po_lines,
        purchase_order_detail_dict,
    )

    row = _load(session, PurchaseOrder, entity_id)
    permission_service.store_scope(principal, "PurchaseOrder")
    w_scope = permission_service.warehouse_scope(principal, "PurchaseOrder")
    if isinstance(w_scope, AllWarehouses):
        pass
    elif len(w_scope) == 0 or (
        row.warehouse_id is not None and not warehouse_contains(w_scope, row.warehouse_id)
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 draft 状态的采购单可撤销删除",
            status_code=409,
        )
    if has_pending_po_submit_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的采购单动作, 不可撤销",
            status_code=409,
        )
    lines = load_po_lines(session, row.id)
    if any(line.received_qty > 0 for line in lines):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已存在收货数量的采购单不可撤销删除",
            status_code=409,
        )
    before = purchase_order_detail_dict(row, lines, row.status)
    session.execute(delete(PurchaseOrderLine).where(PurchaseOrderLine.po_id == row.id))
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _rfq_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退 Rfq.quotes 报价录入或 Rfq.award 定标动作."""
    from crosserp.proc.orders import has_pending_po_submit_approval, load_po_lines

    row = session.get(Rfq, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")

    if "awardedPoId" in before:
        if row.status != "awarded":
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅 awarded 状态的询价单可撤销定标",
                status_code=409,
            )
        if row.awarded_po_id is not None:
            po_row = session.get(PurchaseOrder, row.awarded_po_id)
            if po_row is not None:
                po_lines = load_po_lines(session, po_row.id)
                if (
                    po_row.status != "draft"
                    or has_pending_po_submit_approval(session, po_row.id)
                    or any(line.received_qty > 0 for line in po_lines)
                ):
                    raise APIError(
                        ErrorCode.ILLEGAL_TRANSITION,
                        "衍生采购单已不再是草稿或已进入审批/收货, 不可撤销定标",
                        status_code=409,
                    )
                session.execute(
                    delete(PurchaseOrderLine).where(PurchaseOrderLine.po_id == po_row.id)
                )
                session.delete(po_row)
        row.status = str(before["status"])
        raw_sup = before["awardedSupplierId"]
        raw_po = before["awardedPoId"]
        row.awarded_supplier_id = None if raw_sup is None else UUID(str(raw_sup))
        row.awarded_po_id = None if raw_po is None else UUID(str(raw_po))
        _touch(row, bump_version=True)
        session.flush()
    elif "quote" in before:
        if row.status not in {"sent", "quoted"}:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "仅 sent 或 quoted 状态的询价单可撤销报价",
                status_code=409,
            )
        supplier_uuid = UUID(str(before["supplierId"]))
        quote_before = before["quote"]
        quote_row = session.scalar(
            select(RfqQuote).where(
                RfqQuote.rfq_id == row.id,
                RfqQuote.supplier_id == supplier_uuid,
            )
        )
        if quote_before["exists"] is False:
            if quote_row is not None:
                session.delete(quote_row)
        else:
            restored_updated_at = datetime.fromisoformat(str(quote_before["updatedAt"])).astimezone(
                UTC
            )
            if quote_row is None:
                session.add(
                    RfqQuote(
                        id=uuid4(),
                        rfq_id=row.id,
                        supplier_id=supplier_uuid,
                        currency=str(quote_before["currency"]),
                        lines_json=[dict(item) for item in quote_before["lines"]],
                        updated_at=restored_updated_at,
                    )
                )
            else:
                quote_row.currency = str(quote_before["currency"])
                quote_row.lines_json = [dict(item) for item in quote_before["lines"]]
                flag_modified(quote_row, "lines_json")
                quote_row.updated_at = restored_updated_at
        row.status = str(before["status"])
        _touch(row, bump_version=True)
        session.flush()
    else:
        raise APIError(ErrorCode.VALIDATION_FAILED, EMPTY_BEFORE)


def _reverse_rfq_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Rfq.create 新建的草稿询价单."""
    from crosserp.proc.rfqs import has_pending_rfq_send_approval, rfq_detail_dict

    row = _load(session, Rfq, entity_id)
    permission_service.store_scope(principal, "Rfq")
    permission_service.warehouse_scope(principal, "Rfq")
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 draft 状态的询价单可撤销删除",
            status_code=409,
        )
    if has_pending_rfq_send_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的询价发送动作, 不可撤销",
            status_code=409,
        )
    before = rfq_detail_dict(row)
    session.execute(delete(RfqQuote).where(RfqQuote.rfq_id == row.id))
    session.execute(delete(RfqLine).where(RfqLine.rfq_id == row.id))
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _purchase_return_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _reverse_purchase_return_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 PurchaseReturn.create 新建的草稿采购退货单."""
    from crosserp.proc.returns import (
        has_pending_return_confirm_approval,
        load_return_lines,
        purchase_return_detail_dict,
    )

    row = _load(session, PurchaseReturn, entity_id)
    permission_service.store_scope(principal, "PurchaseReturn")
    w_scope = permission_service.warehouse_scope(principal, "PurchaseReturn")
    po = session.get(PurchaseOrder, row.po_id)
    if isinstance(w_scope, AllWarehouses):
        pass
    elif (
        len(w_scope) == 0
        or not warehouse_contains(w_scope, row.warehouse_id)
        or (
            po is not None
            and po.warehouse_id is not None
            and not warehouse_contains(w_scope, po.warehouse_id)
        )
    ):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 draft 状态的采购退货单可撤销删除",
            status_code=409,
        )
    if has_pending_return_confirm_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的采购退货确认动作, 不可撤销",
            status_code=409,
        )
    lines = load_return_lines(session, row.id, lock=False)
    before = purchase_return_detail_dict(row, lines)
    session.execute(delete(PurchaseReturnLine).where(PurchaseReturnLine.return_id == row.id))
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _supplier_statement_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _demand_factor_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _reverse_demand_factor_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 DemandFactor.create 新建的草稿需求因子."""
    from crosserp.inv.demand_factors import demand_factor_dict, require_demand_factor_scope

    row = _load(session, DemandFactor, entity_id)
    s_scope = permission_service.store_scope(principal, "DemandFactor")
    w_scope = permission_service.warehouse_scope(principal, "DemandFactor")
    require_demand_factor_scope(session, s_scope, w_scope, row, for_read=False)
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 draft 状态的需求因子可撤销删除",
            status_code=409,
        )
    before = demand_factor_dict(row)
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _reverse_supplier_statement_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 SupplierStatement.create 新建的草稿供应商对账单."""
    from crosserp.proc.statements import (
        has_pending_statement_approval,
        supplier_statement_detail_dict,
    )

    row = _load(session, SupplierStatement, entity_id)
    permission_service.store_scope(principal, "SupplierStatement")
    permission_service.warehouse_scope(principal, "SupplierStatement")
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 draft 状态的供应商对账单可撤销删除",
            status_code=409,
        )
    if has_pending_statement_approval(session, row.id):
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的供应商对账单动作, 不可撤销",
            status_code=409,
        )
    before = supplier_statement_detail_dict(row)
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _replenishment_plan_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _reverse_replenishment_set_lines(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 ReplenishmentPlan.set_lines 修改的计划行冻结状态."""
    plan = _load(session, ReplenishmentPlan, entity_id)
    permission_service.store_scope(principal, "ReplenishmentPlan")
    w_scope = permission_service.warehouse_scope(principal, "ReplenishmentPlan")
    line_id = UUID(str(_require_key(payload, "lineId", "ReplenishmentPlan.set_lines")))
    previous_frozen = bool(_require_key(payload, "frozen", "ReplenishmentPlan.set_lines"))

    line = session.get(ReplenishmentPlanLine, line_id)
    if line is None or line.plan_id != plan.id:
        raise not_found(message="补货计划行不存在")
    if not warehouse_contains(w_scope, line.warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if plan.status != "ready":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已替代或非就绪状态的补货计划不可撤销",
            status_code=409,
        )
    if line.converted_po_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已转采购单的计划行不可撤销冻结状态",
            status_code=409,
        )

    before_audit = {"lineId": str(line.id), "frozen": bool(line.frozen)}
    now = datetime.now(UTC)
    line.frozen = previous_frozen
    line.version += 1
    line.updated_at = now
    _touch(plan, bump_version=True)
    session.flush()
    return dict(
        action_audit(
            before=before_audit,
            after={"lineId": str(line.id), "frozen": bool(line.frozen)},
        )
    )


def _reverse_replenishment_convert(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 ReplenishmentPlan.lines_convert 生成的草稿采购单."""
    from crosserp.proc.orders import has_pending_po_submit_approval, load_po_lines

    plan = _load(session, ReplenishmentPlan, entity_id)
    permission_service.store_scope(principal, "ReplenishmentPlan")
    w_scope = permission_service.warehouse_scope(principal, "ReplenishmentPlan")
    line_id = UUID(str(_require_key(payload, "lineId", "ReplenishmentPlan.lines_convert")))
    po_id = UUID(str(_require_key(payload, "poId", "ReplenishmentPlan.lines_convert")))
    previous_frozen = bool(_require_key(payload, "frozen", "ReplenishmentPlan.lines_convert"))

    line = session.get(ReplenishmentPlanLine, line_id)
    if line is None or line.plan_id != plan.id:
        raise not_found(message="补货计划行不存在")
    if not warehouse_contains(w_scope, line.warehouse_id):
        raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出仓库数据范围", status_code=403)
    if plan.status != "ready":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已替代或非就绪状态的补货计划不可撤销转单",
            status_code=409,
        )
    if line.converted_po_id != po_id:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "补货计划行关联采购单已变更, 不可撤销转单",
            status_code=409,
        )

    po_row = session.get(PurchaseOrder, po_id)
    if po_row is not None:
        po_lines = load_po_lines(session, po_row.id)
        if (
            po_row.status != "draft"
            or has_pending_po_submit_approval(session, po_row.id)
            or any(po_line.received_qty > 0 for po_line in po_lines)
        ):
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "衍生采购单已不再是草稿或已进入审批/收货, 不可撤销转单",
                status_code=409,
            )

    before_audit = {
        "lineId": str(line.id),
        "frozen": bool(line.frozen),
        "convertedPurchaseOrderId": str(po_id),
    }
    now = datetime.now(UTC)
    line.converted_po_id = None
    line.frozen = previous_frozen
    line.version += 1
    line.updated_at = now
    _touch(plan, bump_version=True)
    session.flush()

    if po_row is not None:
        session.execute(delete(PurchaseOrderLine).where(PurchaseOrderLine.po_id == po_row.id))
        session.delete(po_row)
        session.flush()

    return dict(
        action_audit(
            before=before_audit,
            after={
                "lineId": str(line.id),
                "frozen": bool(line.frozen),
                "convertedPurchaseOrderId": None,
            },
        )
    )


def _report_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _export_rebate_case_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退出口退税案卷单证上传; 已向税务申报登记(filed)的案卷拒绝撤销."""
    row = session.get(ExportRebateCase, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if row.status == "filed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已申报登记的出口退税案卷不可撤销",
            status_code=409,
        )
    has_payload = False
    if "docs_json" in before:
        row.docs_json = list(before["docs_json"])
        flag_modified(row, "docs_json")
        has_payload = True
    elif "docs" in before:
        row.docs_json = list(before["docs"])
        flag_modified(row, "docs_json")
        has_payload = True
    if "completeness" in before:
        row.completeness = str(before["completeness"])
        has_payload = True
    if "status" in before:
        row.status = str(before["status"])
        has_payload = True
    if "validation_summary_json" in before:
        row.validation_summary_json = dict(before["validation_summary_json"])
        flag_modified(row, "validation_summary_json")
        has_payload = True
    elif "validationSummary" in before:
        row.validation_summary_json = dict(before["validationSummary"])
        flag_modified(row, "validation_summary_json")
        has_payload = True
    if not has_payload:
        raise APIError(ErrorCode.VALIDATION_FAILED, EMPTY_BEFORE)
    _touch(row, bump_version=True)
    session.flush()


def _travel_request_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _reverse_travel_request_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 TravelRequest.create 新建的草稿差旅申请(非草稿或存在待审拒绝 409)."""
    row = _load(session, TravelRequest, entity_id)
    scope = resolve_exp_scope(
        permission_service, principal, "TravelRequest", permission="travel_request:create"
    )
    ensure_exp_record_writable(scope, employee_id=row.employee_id, department=row.department)
    if row.status != "draft":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅 draft 状态的差旅申请可撤销删除",
            status_code=409,
        )
    pending_approval = session.scalar(
        select(Approval.id).where(
            Approval.target_type == "TravelRequest",
            Approval.target_id == str(row.id),
            Approval.state.in_(("pending", "awaiting_initiator")),
        )
    )
    if pending_approval is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "存在待审批的差旅申请动作, 不可撤销",
            status_code=409,
        )
    before: dict[str, Any] = {
        "id": str(row.id),
        "employeeId": str(row.employee_id),
        "department": row.department,
        "destination": row.destination,
        "purpose": row.purpose,
        "currency": row.currency,
        "budgetMinor": int((row.budget * Decimal("10000")).to_integral_value()),
        "status": row.status,
        "version": row.version,
    }
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _parse_ref_uuid(raw_ref: str) -> tuple[str, UUID | None]:
    if ":" in raw_ref:
        prefix, raw_id = raw_ref.split(":", 1)
        try:
            return prefix, UUID(raw_id)
        except ValueError:
            return prefix, None
    try:
        return "", UUID(raw_ref)
    except ValueError:
        return "", None


def _cleanup_drift_correction_or_reject(
    session: Session,
    current_ref: str,
    *,
    cleanup_draft: bool,
) -> None:
    ref_type, ref_uuid = _parse_ref_uuid(current_ref)
    if ref_uuid is not None:
        if ref_type in {"", "Voucher"}:
            voucher = session.get(Voucher, ref_uuid)
            if voucher is not None:
                if voucher.state != "draft" or voucher.docstatus != 0:
                    raise APIError(
                        ErrorCode.ILLEGAL_TRANSITION,
                        "孪生偏差关联纠偏凭证已过账或非草稿, 不可撤销",
                        status_code=409,
                    )
                if cleanup_draft:
                    session.execute(delete(VoucherLine).where(VoucherLine.voucher_id == voucher.id))
                    session.delete(voucher)
                return
        if ref_type in {"", "StockCount"}:
            stock_count = session.get(StockCount, ref_uuid)
            if stock_count is not None:
                if stock_count.status not in {"draft", "counting"}:
                    raise APIError(
                        ErrorCode.ILLEGAL_TRANSITION,
                        "孪生偏差关联盘点单已过账, 不可撤销",
                        status_code=409,
                    )
                if cleanup_draft and stock_count.status == "draft":
                    session.execute(
                        delete(StockCountLine).where(StockCountLine.count_id == stock_count.id)
                    )
                    session.delete(stock_count)
                return
        if ref_type in {"", "InventoryDoc"}:
            inv_doc = session.get(InventoryDoc, ref_uuid)
            if inv_doc is not None:
                if inv_doc.status != "draft":
                    raise APIError(
                        ErrorCode.ILLEGAL_TRANSITION,
                        "孪生偏差关联库存单据已过账, 不可撤销",
                        status_code=409,
                    )
                if cleanup_draft and inv_doc.status == "draft":
                    session.execute(
                        delete(InventoryDocLine).where(InventoryDocLine.doc_id == inv_doc.id)
                    )
                    session.delete(inv_doc)


def _cleanup_drift_notifications(session: Session, row: TwinDrift) -> None:
    if type(row.escalation_json) is dict and "notificationId" in row.escalation_json:
        raw_nid = row.escalation_json["notificationId"]
        if raw_nid is not None:
            notif = session.get(Notification, UUID(str(raw_nid)))
            if notif is not None and notif.status == "unread":
                session.delete(notif)
    unread_rows = list(
        session.scalars(
            select(Notification).where(
                Notification.ref_entity == "TwinDrift",
                Notification.ref_id == str(row.id),
                Notification.status == "unread",
            )
        )
    )
    for notif in unread_rows:
        session.delete(notif)


def _twin_drift_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退孪生偏差状态与转交/纠偏引用; 已过账或已关闭偏差拒绝 409."""
    row = session.get(TwinDrift, UUID(entity_id))
    if row is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标不存在")
    if row.status == "closed":
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "已过账关闭的孪生偏差不可撤销",
            status_code=409,
        )

    restoring_ref_reset = False
    if "correction_ref" in before:
        restoring_ref_reset = before["correction_ref"] != row.correction_ref
    elif "correctionRef" in before:
        restoring_ref_reset = before["correctionRef"] != row.correction_ref

    if row.correction_ref is not None and row.correction_ref != "":
        _cleanup_drift_correction_or_reject(
            session, row.correction_ref, cleanup_draft=restoring_ref_reset
        )

    is_escalate_undo = row.status == "escalated" and (
        "escalation" in before
        or "escalation_json" in before
        or "assigneeUserId" in before
        or "assignee_user_id" in before
    )
    if is_escalate_undo:
        _cleanup_drift_notifications(session, row)

    has_payload = False
    if "status" in before:
        row.status = str(before["status"])
        has_payload = True
    if "handler" in before:
        row.handler = str(before["handler"])
        has_payload = True
    if "agent_attempts" in before:
        row.agent_attempts = int(before["agent_attempts"])
        has_payload = True
    elif "agentAttempts" in before:
        row.agent_attempts = int(before["agentAttempts"])
        has_payload = True
    if "assignee_user_id" in before:
        raw_assignee = before["assignee_user_id"]
        row.assignee_user_id = None if raw_assignee is None else UUID(str(raw_assignee))
        has_payload = True
    elif "assigneeUserId" in before:
        raw_assignee = before["assigneeUserId"]
        row.assignee_user_id = None if raw_assignee is None else UUID(str(raw_assignee))
        has_payload = True
    if "correction_ref" in before:
        raw_ref = before["correction_ref"]
        row.correction_ref = None if raw_ref is None else str(raw_ref)
        has_payload = True
    elif "correctionRef" in before:
        raw_ref = before["correctionRef"]
        row.correction_ref = None if raw_ref is None else str(raw_ref)
        has_payload = True
    if "resolution_note" in before:
        raw_note = before["resolution_note"]
        row.resolution_note = None if raw_note is None else str(raw_note)
        has_payload = True
    elif "resolutionNote" in before:
        raw_note = before["resolutionNote"]
        row.resolution_note = None if raw_note is None else str(raw_note)
        has_payload = True
    if "escalation_json" in before:
        row.escalation_json = before["escalation_json"]
        flag_modified(row, "escalation_json")
        has_payload = True
    elif "escalation" in before:
        row.escalation_json = before["escalation"]
        flag_modified(row, "escalation_json")
        has_payload = True
    if not has_payload:
        raise APIError(ErrorCode.VALIDATION_FAILED, EMPTY_BEFORE)
    _touch(row, bump_version=True)
    session.flush()


def _reverse_report_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Report.create 新建的未运行自定义报表定义."""
    from crosserp.dash.reports import report_detail_dict

    row = _load(session, Report, entity_id)
    permission_service.store_scope(principal, "Report")
    permission_service.warehouse_scope(principal, "Report")
    has_run = session.scalar(select(ReportRun.id).where(ReportRun.report_id == row.id).limit(1))
    if has_run is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "报表已有运行记录, 不可撤销删除",
            status_code=409,
        )
    before = report_detail_dict(row)
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _agent_suggestion_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退 AgentSuggestion 的前态; 新建建议撤销由 reverseAction 处理."""
    row = _load(session, AgentSuggestion, entity_id)
    if "status" in before:
        row.status = str(before["status"])
    _touch(row, bump_version=True)
    session.flush()


def _agent_run_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退 AgentRun 的建议步骤计数; 新建建议由 reverseAction 处理."""
    row = _load(session, AgentRun, entity_id)
    if "status" in before:
        row.status = str(before["status"])
    _touch(row, bump_version=True)
    session.flush()


def _reverse_agent_suggestion_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 24h 内新建的智能体建议并同步标记已撤销."""
    row = _load(session, AgentSuggestion, entity_id)
    if row.status == "undone":
        raise APIError(ErrorCode.UNDO_ALREADY_APPLIED, "建议已撤销", status_code=409)
    before = {
        "id": str(row.id),
        "status": row.status,
        "approvalId": str(row.approval_id) if row.approval_id else None,
    }
    row.status = "undone"
    row.updated_at = datetime.now(UTC)
    row.version = int(row.version) + 1
    session.flush()
    after = {"id": str(row.id), "status": row.status}
    return dict(action_audit(before=before, after=after))


def _reverse_agent_run_suggestion_step(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销智能体运行过程中记录的建议步骤."""
    suggestion_id = str(payload["suggestionId"]) if "suggestionId" in payload else ""
    before: dict[str, Any] = {"runId": entity_id, "suggestionId": suggestion_id}
    if suggestion_id:
        sug = session.get(AgentSuggestion, UUID(suggestion_id))
        if sug is not None:
            before["status"] = sug.status
            sug.status = "undone"
            sug.updated_at = datetime.now(UTC)
            sug.version = int(sug.version) + 1
            session.flush()
    after = {"runId": entity_id, "suggestionId": suggestion_id, "status": "undone"}
    return dict(action_audit(before=before, after=after))


def _kb_space_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退知识空间或其文件夹状态."""
    row = _load(session, KbSpace, entity_id)
    _touch(row, bump_version=True)
    session.flush()


def _kb_page_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退知识页状态."""
    row = _load(session, KbPage, entity_id)
    if "status" in before:
        row.status = str(before["status"])
    _touch(row, bump_version=True)
    session.flush()


def _kb_qa_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    """回退知识问答草稿状态."""
    row = _load(session, KbQaPair, entity_id)
    if "status" in before:
        row.status = str(before["status"])
    _touch(row, bump_version=True)
    session.flush()


def _reverse_kb_folder_create(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 24h 内新建的知识库文件夹(标记停用)."""
    folder_id = UUID(str(payload["folderId"]))
    folder = session.get(KbFolder, folder_id)
    if folder is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标文件夹不存在")
    before = {"folderId": str(folder.id), "name": folder.name, "isActive": folder.is_active}
    folder.is_active = False
    folder.updated_at = datetime.now(UTC)
    folder.version = int(folder.version) + 1
    session.flush()
    return dict(action_audit(before=before, after={"folderId": str(folder.id), "isActive": False}))


def _reverse_kb_folder_update(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 24h 内知识库文件夹重命名或排序修改."""
    folder_id = UUID(str(payload["folderId"]))
    folder = session.get(KbFolder, folder_id)
    if folder is None:
        raise APIError(ErrorCode.NOT_FOUND, "撤销目标文件夹不存在")
    before = {"folderId": str(folder.id), "name": folder.name, "sortOrder": folder.sort_order}
    if "name" in payload:
        folder.name = str(payload["name"])
    if "sortOrder" in payload:
        folder.sort_order = int(payload["sortOrder"])
    folder.updated_at = datetime.now(UTC)
    folder.version = int(folder.version) + 1
    session.flush()
    return dict(
        action_audit(
            before=before,
            after={"folderId": str(folder.id), "name": folder.name, "sortOrder": folder.sort_order},
        )
    )


def _reverse_kb_page_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 24h 内新建的知识页草稿."""
    page = _load(session, KbPage, entity_id)
    if page.status != "draft":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅草稿状态知识页可撤销", status_code=409)
    before = {"id": str(page.id), "status": page.status}
    page.status = "archived"
    page.updated_at = datetime.now(UTC)
    page.version = int(page.version) + 1
    session.flush()
    return dict(action_audit(before=before, after={"id": str(page.id), "status": page.status}))


def _reverse_kb_page_version(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 24h 内保存的知识页新版本并回退当前版本正文."""
    page = _load(session, KbPage, entity_id)
    target_ver_no = int(payload["addedVersionNo"])
    added = session.scalar(
        select(KbPageVersion).where(
            KbPageVersion.page_id == page.id, KbPageVersion.version_no == target_ver_no
        )
    )
    if added is not None:
        added.is_active = False
    prev_ver_no = int(payload["previousVersionNo"])
    prev_row = session.scalar(
        select(KbPageVersion).where(
            KbPageVersion.page_id == page.id, KbPageVersion.version_no == prev_ver_no
        )
    )
    before = {"id": str(page.id), "currentVersionNo": page.current_version_no, "title": page.title}
    if prev_row is not None:
        page.current_version_no = prev_row.version_no
        page.title = prev_row.title
        page.content_md = prev_row.content_md
    page.updated_at = datetime.now(UTC)
    page.version = int(page.version) + 1
    session.flush()
    return dict(
        action_audit(
            before=before,
            after={"id": str(page.id), "currentVersionNo": page.current_version_no},
        )
    )


def _reverse_kb_page_attachment(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 24h 内上传的知识页附件条目."""
    page = _load(session, KbPage, entity_id)
    attachment_id = str(payload["attachmentId"])
    before = {"id": str(page.id), "attachments": list(page.attachments_json)}
    remaining = [item for item in page.attachments_json if str(item["id"]) != attachment_id]
    page.attachments_json = remaining
    flag_modified(page, "attachments_json")
    page.updated_at = datetime.now(UTC)
    page.version = int(page.version) + 1
    session.flush()
    return dict(action_audit(before=before, after={"id": str(page.id), "attachments": remaining}))


def _reverse_kb_qa_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 24h 内 AI 提炼的问答草稿."""
    qa = _load(session, KbQaPair, entity_id)
    before = {"id": str(qa.id), "status": qa.status}
    qa.status = "archived"
    qa.updated_at = datetime.now(UTC)
    qa.version = int(qa.version) + 1
    session.flush()
    return dict(action_audit(before=before, after={"id": str(qa.id), "status": qa.status}))


def _reverse_integration_staging_cancel(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 24h 内平台导出导入向导上传或确认批次."""
    staging = session.get(IntegrationImportStaging, UUID(entity_id))
    if staging is None:
        raise APIError(ErrorCode.NOT_FOUND, "导入向导记录不存在")
    before = {"id": str(staging.id), "status": staging.status}
    staging.status = "undone"
    staging.updated_at = datetime.now(UTC)
    staging.version = int(staging.version) + 1
    if staging.batch_id is not None:
        batch = session.get(ImportBatch, staging.batch_id)
        if batch is not None and batch.status != "superseded":
            batch.status = "superseded"
    session.flush()
    return dict(
        action_audit(before=before, after={"id": str(staging.id), "status": staging.status})
    )


def _leave_request_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _customer_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _lead_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _opportunity_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _office_contract_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _office_asset_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _announcement_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _supply_request_restore(session: Session, entity_id: str, before: dict[str, Any]) -> None:
    raise APIError(ErrorCode.VALIDATION_FAILED, UNDO_UNSUPPORTED)


def _reverse_leave_request_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 LeaveRequest.create 新建的请假单并同步撤回未决审批单."""
    row = _load(session, HrLeaveRequest, entity_id)
    scope = resolve_hr_scope(
        permission_service, principal, "LeaveRequest", permission="leave_application:create"
    )
    ensure_hr_record_writable(
        scope, employee_user_id=row.employee_user_id, department_code=row.department_code
    )
    if row.status not in {"draft", "pending"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿或待审状态的请假单可撤销",
            status_code=409,
        )
    approvals = list(
        session.scalars(
            select(Approval).where(
                Approval.target_type == "LeaveRequest",
                Approval.target_id == str(row.id),
            )
        )
    )
    for approval in approvals:
        if approval.state in {"approved", "rejected"}:
            raise APIError(
                ErrorCode.ILLEGAL_TRANSITION,
                "已审批完成的请假单不可撤销",
                status_code=409,
            )
    for approval in approvals:
        if approval.state in {"draft", "pending", "awaiting_initiator"}:
            approval.state = "withdrawn"
            approval.version = int(approval.version) + 1
    before = {"id": str(row.id), "status": row.status, "version": row.version}
    row.status = "cancelled"
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before=before, after={"id": str(row.id), "status": row.status}))


def _reverse_customer_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Customer.create 新建的客户(停用不物理删除)."""
    row = _load(session, CrmCustomer, entity_id)
    if row.status == "inactive":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "客户已停用, 无需重复撤销", status_code=409)
    before = {"id": str(row.id), "status": row.status, "version": row.version}
    row.status = "inactive"
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before=before, after={"id": str(row.id), "status": row.status}))


def _reverse_customer_revert_deactivate(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Customer.deactivate 恢复客户状态."""
    row = _load(session, CrmCustomer, entity_id)
    if row.status != "inactive":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅停用状态客户可恢复", status_code=409)
    before = {"id": str(row.id), "status": row.status, "version": row.version}
    target_status = "active"
    if "previousStatus" in payload and payload["previousStatus"] is not None:
        candidate = str(payload["previousStatus"]).strip()
        if candidate != "":
            target_status = candidate
    row.status = target_status
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before=before, after={"id": str(row.id), "status": row.status}))


def _reverse_lead_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Lead.create 新建的初始线索."""
    row = _load(session, CrmLead, entity_id)
    if row.stage != "new" or row.opportunity_id is not None:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅未推进的初始线索可撤销删除",
            status_code=409,
        )
    before = {
        "id": str(row.id),
        "name": row.name,
        "stage": row.stage,
        "version": row.version,
    }
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _reverse_lead_revert_convert(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Lead.convert, 回退商机/新联系人并恢复线索阶段."""
    row = _load(session, CrmLead, entity_id)
    if row.stage != "converted":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅已转化线索可撤销转化", status_code=409)
    opp_id: UUID | None = row.opportunity_id
    if "opportunityId" in payload and payload["opportunityId"] is not None:
        opp_id = UUID(str(payload["opportunityId"]))
    if opp_id is not None:
        opp = session.get(CrmOpportunity, opp_id)
        if opp is not None:
            if opp.stage != "open" or opp.sales_order_id is not None:
                raise APIError(
                    ErrorCode.ILLEGAL_TRANSITION,
                    "转化生成的商机已推进或生成订单, 不可撤销转化",
                    status_code=409,
                )
            session.delete(opp)
    if "createdContactId" in payload and payload["createdContactId"] is not None:
        contact = session.get(CrmContact, UUID(str(payload["createdContactId"])))
        if contact is not None:
            session.delete(contact)
    if "createdCustomerId" in payload and payload["createdCustomerId"] is not None:
        cust = session.get(CrmCustomer, UUID(str(payload["createdCustomerId"])))
        if cust is not None:
            has_other_opp = session.scalar(
                select(CrmOpportunity.id).where(CrmOpportunity.customer_id == cust.id).limit(1)
            )
            if has_other_opp is None:
                cust.status = "inactive"
                _touch(cust, bump_version=True)
    before = {
        "id": str(row.id),
        "stage": row.stage,
        "customerId": str(row.customer_id) if row.customer_id is not None else None,
        "contactId": str(row.contact_id) if row.contact_id is not None else None,
        "opportunityId": str(row.opportunity_id) if row.opportunity_id is not None else None,
    }
    prev_stage = "qualified"
    if "previousStage" in payload and payload["previousStage"] is not None:
        candidate = str(payload["previousStage"]).strip()
        if candidate != "":
            prev_stage = candidate
    row.stage = prev_stage
    row.customer_id = None
    row.contact_id = None
    row.opportunity_id = None
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before=before, after={"id": str(row.id), "stage": row.stage}))


def _reverse_opportunity_revert_win(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Opportunity.win, 并同步作废仍为草稿状态的关联 SalesOrder."""
    row = _load(session, CrmOpportunity, entity_id)
    if row.stage != "won":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅已赢单商机可撤销赢单", status_code=409)
    if row.store_id is not None:
        s_scope = permission_service.store_scope(principal, "Opportunity")
        if not isinstance(s_scope, AllStores) and not store_contains(s_scope, row.store_id):
            raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    order_id: UUID | None = row.sales_order_id
    if order_id is None and "salesOrderId" in payload and payload["salesOrderId"] is not None:
        order_id = UUID(str(payload["salesOrderId"]))
    if order_id is not None:
        order = session.get(SalesOrder, order_id)
        if order is not None:
            if order.status == "draft":
                order.status = "cancelled"
                _touch(order, bump_version=True)
            elif order.status != "cancelled":
                raise APIError(
                    ErrorCode.ILLEGAL_TRANSITION,
                    "关联销售订单已脱离草稿状态, 不可撤销赢单",
                    status_code=409,
                )
    before = {
        "id": str(row.id),
        "stage": row.stage,
        "salesOrderId": str(row.sales_order_id) if row.sales_order_id is not None else None,
    }
    prev_stage = "open"
    if "previousStage" in payload and payload["previousStage"] is not None:
        candidate = str(payload["previousStage"]).strip()
        if candidate != "":
            prev_stage = candidate
    row.stage = prev_stage
    row.sales_order_id = None
    _touch(row, bump_version=True)
    session.flush()
    return dict(
        action_audit(
            before=before,
            after={"id": str(row.id), "stage": row.stage, "salesOrderId": None},
        )
    )


def _reverse_opportunity_revert_lose(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Opportunity.lose, 恢复商机为开放阶段并清空输单原因."""
    row = _load(session, CrmOpportunity, entity_id)
    if row.stage != "lost":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅已输单商机可撤销输单", status_code=409)
    before = {"id": str(row.id), "stage": row.stage, "loseReason": row.lose_reason}
    prev_stage = "open"
    if "previousStage" in payload and payload["previousStage"] is not None:
        candidate = str(payload["previousStage"]).strip()
        if candidate != "":
            prev_stage = candidate
    row.stage = prev_stage
    row.lose_reason = None
    _touch(row, bump_version=True)
    session.flush()
    return dict(action_audit(before=before, after={"id": str(row.id), "stage": row.stage}))


def _reverse_office_contract_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 OfficeContract.create 新建的草稿行政合同."""
    row = _load(session, OfficeContract, entity_id)
    if row.status != "draft":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅草稿合同可撤销删除", status_code=409)
    before = {"id": str(row.id), "title": row.title, "status": row.status, "version": row.version}
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _reverse_office_contract_revert_update(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 OfficeContract.update 对合同字段的修改."""
    row = _load(session, OfficeContract, entity_id)
    snapshot = (
        payload["before"] if "before" in payload and type(payload["before"]) is dict else payload
    )
    before = {
        "id": str(row.id),
        "title": row.title,
        "counterparty": row.counterparty,
        "expiresAt": row.expires_at.isoformat(),
        "status": row.status,
        "note": row.note,
    }
    if "title" in snapshot and snapshot["title"] is not None:
        row.title = str(snapshot["title"])
    if "counterparty" in snapshot and snapshot["counterparty"] is not None:
        row.counterparty = str(snapshot["counterparty"])
    if "effectiveFrom" in snapshot:
        raw_eff = snapshot["effectiveFrom"]
        row.effective_from = date.fromisoformat(str(raw_eff)) if raw_eff is not None else None
    if "expiresAt" in snapshot and snapshot["expiresAt"] is not None:
        row.expires_at = date.fromisoformat(str(snapshot["expiresAt"]))
    if "contractAmountMinor" in snapshot and snapshot["contractAmountMinor"] is not None:
        row.contract_amount = Decimal(int(snapshot["contractAmountMinor"])) / Decimal("10000")
    if "status" in snapshot and snapshot["status"] is not None:
        row.status = str(snapshot["status"])
    if "note" in snapshot and snapshot["note"] is not None:
        row.note = str(snapshot["note"])
    _touch(row, bump_version=True)
    session.flush()
    after = {
        "id": str(row.id),
        "title": row.title,
        "counterparty": row.counterparty,
        "expiresAt": row.expires_at.isoformat(),
        "status": row.status,
        "note": row.note,
    }
    return dict(action_audit(before=before, after=after))


def _reverse_asset_revert_checkout(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Asset.checkout, 恢复资产为可领用状态并清空领用人."""
    row = _load(session, OfficeAsset, entity_id)
    if row.status != "assigned":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅已领用资产可撤销领用", status_code=409)
    before = {
        "id": str(row.id),
        "status": row.status,
        "holderEmployeeId": (
            str(row.holder_employee_id) if row.holder_employee_id is not None else None
        ),
    }
    prev_status = "idle"
    if "previousStatus" in payload and payload["previousStatus"] is not None:
        candidate = str(payload["previousStatus"]).strip()
        if candidate != "":
            prev_status = candidate
    row.status = prev_status
    row.holder_employee_id = None
    row.checked_out_at = None
    _touch(row, bump_version=True)
    session.flush()
    return dict(
        action_audit(
            before=before,
            after={"id": str(row.id), "status": row.status, "holderEmployeeId": None},
        )
    )


def _reverse_asset_revert_return(
    session: Session,
    entity_id: str,
    payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Asset.return, 恢复资产领用人与已领用状态."""
    row = _load(session, OfficeAsset, entity_id)
    if row.status != "idle":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅空闲状态资产可撤销归还", status_code=409)
    holder_raw: Any = None
    if "previousHolderEmployeeId" in payload and payload["previousHolderEmployeeId"] is not None:
        holder_raw = payload["previousHolderEmployeeId"]
    elif "holderEmployeeId" in payload and payload["holderEmployeeId"] is not None:
        holder_raw = payload["holderEmployeeId"]
    if holder_raw is None:
        raise APIError(ErrorCode.VALIDATION_FAILED, "撤销资产归还缺少原领用人")
    before = {
        "id": str(row.id),
        "status": row.status,
        "holderEmployeeId": (
            str(row.holder_employee_id) if row.holder_employee_id is not None else None
        ),
    }
    row.status = "assigned"
    row.holder_employee_id = UUID(str(holder_raw))
    if "previousCheckedOutAt" in payload and payload["previousCheckedOutAt"] is not None:
        row.checked_out_at = datetime.fromisoformat(str(payload["previousCheckedOutAt"]))
    _touch(row, bump_version=True)
    session.flush()
    return dict(
        action_audit(
            before=before,
            after={
                "id": str(row.id),
                "status": row.status,
                "holderEmployeeId": str(row.holder_employee_id),
            },
        )
    )


def _reverse_announcement_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 Announcement.create 新建的公告草稿."""
    row = _load(session, OfficeAnnouncement, entity_id)
    if row.status != "draft":
        raise APIError(ErrorCode.ILLEGAL_TRANSITION, "仅草稿公告可撤销删除", status_code=409)
    before = {"id": str(row.id), "title": row.title, "status": row.status, "version": row.version}
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _reverse_supply_request_cancel_draft(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销 SupplyRequest.create 领用申请并回加 OfficeSupply.on_hand_qty."""
    row = _load(session, OfficeSupplyRequest, entity_id)
    if row.status not in {"draft", "pending"}:
        raise APIError(
            ErrorCode.ILLEGAL_TRANSITION,
            "仅草稿或待处理领用申请可撤销",
            status_code=409,
        )
    supply = session.get(OfficeSupply, row.supply_id)
    if supply is not None:
        supply.on_hand_qty = int(supply.on_hand_qty) + int(row.requested_qty)
        _touch(supply, bump_version=True)
    before = {
        "id": str(row.id),
        "supplyId": str(row.supply_id),
        "requestedQty": int(row.requested_qty),
        "status": row.status,
        "version": row.version,
    }
    session.delete(row)
    session.flush()
    return dict(action_audit(before=before, after=None))


def _reverse_ingest_cancel_ad_import(
    session: Session,
    entity_id: str,
    _payload: dict[str, Any],
    principal: Principal,
    permission_service: PermissionService,
) -> dict[str, Any]:
    """撤销广告花费导入批次: 清理对应 ad_spend_daily 记录并标记批次为 superseded."""
    row = _load(session, ImportBatch, entity_id)
    if row.status == "superseded":
        raise APIError(ErrorCode.UNDO_ALREADY_APPLIED, "广告导入批次已撤销", status_code=409)
    spend_rows = list(
        session.scalars(select(AdSpendDaily).where(AdSpendDaily.import_batch_id == row.id))
    )
    s_scope = permission_service.store_scope(principal, "IngestBatch")
    if not isinstance(s_scope, AllStores):
        for spend_row in spend_rows:
            if not store_contains(s_scope, spend_row.store_id):
                raise APIError(ErrorCode.DATA_SCOPE_DENIED, "超出店铺数据范围", status_code=403)
    campaign_deltas: dict[UUID, tuple[Decimal, Decimal, int, int]] = {}
    for spend_row in spend_rows:
        if spend_row.campaign_id in campaign_deltas:
            cur_spend, cur_rev, cur_imp, cur_clk = campaign_deltas[spend_row.campaign_id]
        else:
            cur_spend, cur_rev, cur_imp, cur_clk = Decimal("0"), Decimal("0"), 0, 0
        campaign_deltas[spend_row.campaign_id] = (
            cur_spend + spend_row.spend_amount,
            cur_rev + spend_row.sales_revenue_amount,
            cur_imp + int(spend_row.impressions),
            cur_clk + int(spend_row.clicks),
        )
    for camp_id, (d_spend, d_rev, d_imp, d_clk) in campaign_deltas.items():
        camp = session.get(AdCampaign, camp_id)
        if camp is not None:
            camp.spend_amount = max(Decimal("0"), camp.spend_amount - d_spend)
            camp.sales_revenue_amount = max(Decimal("0"), camp.sales_revenue_amount - d_rev)
            camp.impressions = max(0, int(camp.impressions) - d_imp)
            camp.clicks = max(0, int(camp.clicks) - d_clk)
            _touch(camp, bump_version=True)
    if spend_rows:
        session.execute(delete(AdSpendDaily).where(AdSpendDaily.import_batch_id == row.id))
    before = {
        "id": str(row.id),
        "status": row.status,
        "deletedSpendRows": len(spend_rows),
    }
    row.status = "superseded"
    row.version = int(row.version) + 1
    row.updated_at = datetime.now(UTC)
    session.flush()
    return dict(
        action_audit(
            before=before,
            after={"id": str(row.id), "status": row.status, "deletedSpendRows": len(spend_rows)},
        )
    )


_CUSTOM: dict[str, Callable[[Session, str, dict[str, Any]], None]] = {
    "ReconRun": _recon_run,
    "ReconIssue": _recon_issue,
    "StockCount": _stock_count_restore,
    "SalesOrder": _sales_order_restore,
    "RateCard": _rate_card_restore,
    "Shipment": _shipment_restore,
    "TrackingEvent": _tracking_event_restore,
    "FreightCheck": _freight_check_restore,
    "PurchaseContract": _purchase_contract_restore,
    "PurchaseOrder": _purchase_order_restore,
    "PurchaseReturn": _purchase_return_restore,
    "SupplierStatement": _supplier_statement_restore,
    "DemandFactor": _demand_factor_restore,
    "ReplenishmentPlan": _replenishment_plan_restore,
    "Rfq": _rfq_restore,
    "CleansingIssue": _cleansing_issue_restore,
    "Notification": _notification_restore,
    "NotifyChannel": _notify_channel_restore,
    "Report": _report_restore,
    "ExportRebateCase": _export_rebate_case_restore,
    "TravelRequest": _travel_request_restore,
    "TwinDrift": _twin_drift_restore,
    "AgentSuggestion": _agent_suggestion_restore,
    "AgentRun": _agent_run_restore,
    "KbSpace": _kb_space_restore,
    "KnowledgePage": _kb_page_restore,
    "KnowledgeQa": _kb_qa_restore,
    "LeaveRequest": _leave_request_restore,
    "Customer": _customer_restore,
    "Lead": _lead_restore,
    "Opportunity": _opportunity_restore,
    "OfficeContract": _office_contract_restore,
    "Asset": _office_asset_restore,
    "Announcement": _announcement_restore,
    "SupplyRequest": _supply_request_restore,
}
_MODEL = {
    "Brand": Brand,
    "Carrier": Carrier,
    "Supplier": Supplier,
    "Category": Category,
    "Listing": Listing,
    "Sku": Sku,
    "SkuMapping": SkuMapping,
    "Bundle": Bundle,
    "Store": Store,
    "Warehouse": Warehouse,
    "InventoryDoc": InventoryDoc,
    "InventoryAlert": InventoryAlert,
    "OrderException": OrderException,
    "IngestBatch": ImportBatch,
    "DedupCandidate": DedupCandidate,
}
_FIELDS: dict[str, Callable[[Any, dict[str, Any]], None]] = {
    "Store": _store,
    "Warehouse": _warehouse,
    "Carrier": _carrier,
    "Supplier": _supplier,
    "InventoryDoc": _inventory_doc,
    "InventoryAlert": _inventory_alert,
    "OrderException": _order_exception,
    "Brand": _brand,
    "Category": _category,
    "Listing": _listing,
    "Sku": _sku,
    "SkuMapping": _mapping,
    "Bundle": _bundle,
    "IngestBatch": _ingest_batch,
    "DedupCandidate": _dedup_candidate,
}
_RESTORABLE = {
    "Store": frozenset({"name", "platform", "marketplace", "currency", "legalEntity"}),
    "Warehouse": frozenset({"name", "kind", "country", "owner", "status", "version"}),
    "Carrier": frozenset({"name", "status", "version"}),
    "Supplier": frozenset({"status", "version"}),
    "InventoryDoc": frozenset({"status"}),
    "InventoryAlert": frozenset({"status", "ackedBy", "ackedAt"}),
    "OrderException": frozenset({"status", "tags", "resolutionNote", "version"}),
    "Brand": frozenset({"name", "active"}),
    "Category": frozenset({"name", "active"}),
    "Listing": frozenset({"status", "asin"}),
    "Sku": frozenset({"title", "active"}),
    "SkuMapping": frozenset({"state", "internalSku"}),
    "Bundle": frozenset({"bundleSku", "components", "active"}),
    "IngestBatch": frozenset({"status", "projectedCount", "counts", "version"}),
    "DedupCandidate": frozenset({"status", "version"}),
}
_REVERSE = {
    "Brand.status": _reverse_brand_status,
    "Sku.update": _reverse_sku_update,
    "Bundle.deactivate": _reverse_bundle_deactivate,
    "Listing.status": _reverse_listing_status,
    "Category.status": _reverse_category_status,
    "SkuMapping.delete": _reverse_mapping_delete,
    "IngestBatch.supersede": _reverse_ingest_supersede,
    "Warehouse.status": _reverse_warehouse_status,
    "Carrier.status": _reverse_carrier_status,
    "RateCard.delete_created": _reverse_rate_card_delete_created,
    "Shipment.cancel_planned": _reverse_shipment_cancel_planned,
    "InventoryDoc.cancel_draft": _reverse_inventory_doc_cancel_draft,
    "StockCount.cancel_draft": _reverse_stock_count_cancel_draft,
    "SalesReturn.cancel": _reverse_sales_return_cancel,
    "TrackingEvent.revert_projection": _reverse_tracking_event,
    "TrackingEvent.revert_classify": _reverse_tracking_event,
    "FreightCheck.revert_projection": _reverse_freight_check,
    "PurchaseContract.cancel_draft": _reverse_purchase_contract_cancel_draft,
    "PurchaseOrder.cancel_draft": _reverse_purchase_order_cancel_draft,
    "PurchaseReturn.cancel_draft": _reverse_purchase_return_cancel_draft,
    "SupplierStatement.cancel_draft": _reverse_supplier_statement_cancel_draft,
    "DemandFactor.cancel_draft": _reverse_demand_factor_cancel_draft,
    "ReplenishmentPlan.revert_set_lines": _reverse_replenishment_set_lines,
    "ReplenishmentPlan.revert_convert": _reverse_replenishment_convert,
    "Rfq.cancel_draft": _reverse_rfq_cancel_draft,
    "Report.cancel_draft": _reverse_report_cancel_draft,
    "TravelRequest.cancel_draft": _reverse_travel_request_cancel_draft,
    "AgentSuggestion.cancel_draft": _reverse_agent_suggestion_cancel_draft,
    "AgentRun.revert_suggestion_step": _reverse_agent_run_suggestion_step,
    "KbSpace.revert_folder_create": _reverse_kb_folder_create,
    "KbSpace.revert_folder_update": _reverse_kb_folder_update,
    "KnowledgePage.cancel_draft": _reverse_kb_page_cancel_draft,
    "KnowledgePage.revert_version": _reverse_kb_page_version,
    "KnowledgePage.revert_attachment": _reverse_kb_page_attachment,
    "KnowledgeQa.cancel_draft": _reverse_kb_qa_cancel_draft,
    "IngestBatch.cancel_staging": _reverse_integration_staging_cancel,
    "IngestBatch.revert_confirm": _reverse_integration_staging_cancel,
    "LeaveRequest.cancel_draft": _reverse_leave_request_cancel_draft,
    "Customer.cancel_draft": _reverse_customer_cancel_draft,
    "Customer.revert_deactivate": _reverse_customer_revert_deactivate,
    "Lead.cancel_draft": _reverse_lead_cancel_draft,
    "Lead.revert_convert": _reverse_lead_revert_convert,
    "Opportunity.revert_win": _reverse_opportunity_revert_win,
    "Opportunity.revert_lose": _reverse_opportunity_revert_lose,
    "OfficeContract.cancel_draft": _reverse_office_contract_cancel_draft,
    "OfficeContract.revert_update": _reverse_office_contract_revert_update,
    "Asset.revert_checkout": _reverse_asset_revert_checkout,
    "Asset.revert_return": _reverse_asset_revert_return,
    "Announcement.cancel_draft": _reverse_announcement_cancel_draft,
    "SupplyRequest.cancel_draft": _reverse_supply_request_cancel_draft,
    "IngestBatch.cancel_ad_import": _reverse_ingest_cancel_ad_import,
}
CATALOG_UNDO_RESTORE = CatalogUndoRestore()
bind_undo_restore(CATALOG_UNDO_RESTORE)
