"""企业级模拟数据公用辅助函数与 EntityVersion 全量对齐工具。"""

# 中文演示业务文本与说明使用全角标点。
# ruff: noqa: RUF002

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from datetime import timezone as fixed_timezone
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from crosserp.config import load_settings
from crosserp.db.schema import (
    AccountingPeriod,
    AdCampaign,
    AgentDefinitionRecord,
    AgentInboxItem,
    AgentSuggestion,
    AgentTaskRecord,
    AgentToolReg,
    Approval,
    AppUser,
    AutonomyPolicyRecord,
    Brand,
    Budget,
    Bundle,
    Carrier,
    Category,
    CleansingIssue,
    Clearing,
    CogsRun,
    CrmActivity,
    CrmCustomer,
    CrmLead,
    CrmOpportunity,
    CrmTicket,
    DedupCandidate,
    DemandFactor,
    EmployeeAdvance,
    EntityVersion,
    EvalRun,
    ExpenseClaim,
    ExpensePolicy,
    ExportRebateCase,
    FileObject,
    FreightCheck,
    FxRate,
    FxRateDaily,
    FxRevaluation,
    HrDepartment,
    HrEmployee,
    HrLeaveRequest,
    HrPayrollRule,
    HrPayrollRun,
    HrTaxDeduction,
    ImApprovalSetting,
    ImBinding,
    ImportBatch,
    InventoryAlert,
    InventoryDoc,
    KbLintFinding,
    KbPage,
    KbSpace,
    LandedCostVoucher,
    LedgerTargetConfig,
    Listing,
    LlmBudget,
    MappingRule,
    McpServerRecord,
    Notification,
    NotifyChannel,
    NotifyRule,
    OfficeAnnouncement,
    OfficeAsset,
    OfficeContract,
    OfficeDepreciationRun,
    OfficeSupplyRequest,
    OnboardingChecklist,
    OpeningBatch,
    OrderException,
    PlatformAuthRecord,
    PurchaseContract,
    PurchaseOrder,
    PurchaseReceipt,
    PurchaseReturn,
    RateCard,
    ReconRun,
    ReplenishmentPlan,
    Rfq,
    SalesOrder,
    SalesReturn,
    Shipment,
    Sku,
    SkuCost,
    SkuMapping,
    StockCount,
    Supplier,
    SupplierScore,
    SupplierStatement,
    TravelRequest,
    TwinDrift,
    TwinScenario,
    TwinSnapshot,
    VatReturn,
    Voucher,
    Warehouse,
)


def demo_uuid(key: str) -> UUID:
    """生成确定性 UUID5，确保每次重启重建 ID 完全稳定。"""
    return uuid5(NAMESPACE_DNS, f"crosserp.demo.{key}")


def beijing_now(now_utc: datetime) -> datetime:
    """将 UTC 时间转为 Asia/Shanghai（Windows 无 tzdata 时回退固定 +08:00）。"""
    try:
        bj_tz: tzinfo = ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        bj_tz = fixed_timezone(timedelta(hours=8), "Asia/Shanghai")
    return now_utc.astimezone(bj_tz)


def ensure_demo_file(
    session: Session,
    *,
    key: str,
    filename: str,
    content_type: str,
    content_bytes: bytes,
    uploaded_by: UUID,
    now: datetime,
) -> FileObject:
    """幂等创建真实磁盘文件记录（供采购合同、知识库附件、财务导出包引用）。"""
    digest = sha256(content_bytes).hexdigest()
    existing = session.scalar(select(FileObject).where(FileObject.sha256 == digest))
    if existing is not None:
        return existing

    files_root = load_settings(file_storage_dir=None).file_storage_dir / "demo-seed-files"
    files_root.mkdir(parents=True, exist_ok=True)
    disk_path = Path(files_root / f"{digest[:16]}_{filename}")
    disk_path.write_bytes(content_bytes)

    row = FileObject(
        id=demo_uuid(f"file.{key}"),
        sha256=digest,
        filename=filename,
        content_type=content_type,
        size=len(content_bytes),
        storage_path=str(disk_path),
        uploaded_by=uploaded_by,
        created_at=now,
    )
    session.add(row)
    session.flush()
    return row


def _version_rows_for_model(
    session: Session,
    model: type[Any],
    entity_type: str,
) -> list[tuple[str, str, int]]:
    table = model.__table__
    items: list[tuple[str, str, int]] = []
    if "version" in table.c:
        stmt = select(table.c.id, table.c.version)
        for row_id, raw_ver in session.execute(stmt).all():
            ver = 1 if raw_ver is None or int(raw_ver) <= 0 else int(raw_ver)
            items.append((entity_type, str(row_id), ver))
    else:
        for row_id in session.scalars(select(table.c.id)):
            items.append((entity_type, str(row_id), 1))
    return items


def sync_all_entity_versions(
    session: Session,
    *,
    now: datetime,
    actor_id: UUID,
) -> int:
    """为所有受 ActionDispatcher 保护的种子实体同步写入 EntityVersion 基线，杜绝编辑报 409."""
    targets: tuple[tuple[type[Any], str], ...] = (
        (Brand, "Brand"),
        (Category, "Category"),
        (Sku, "Sku"),
        (Listing, "Listing"),
        (SkuMapping, "SkuMapping"),
        (SkuCost, "SkuCost"),
        (Bundle, "Bundle"),
        (Warehouse, "Warehouse"),
        (InventoryDoc, "InventoryDoc"),
        (StockCount, "StockCount"),
        (InventoryAlert, "InventoryAlert"),
        (DemandFactor, "DemandFactor"),
        (ReplenishmentPlan, "ReplenishmentPlan"),
        (Supplier, "Supplier"),
        (PurchaseContract, "PurchaseContract"),
        (PurchaseOrder, "PurchaseOrder"),
        (Rfq, "Rfq"),
        (PurchaseReceipt, "PurchaseReceipt"),
        (PurchaseReturn, "PurchaseReturn"),
        (SupplierScore, "SupplierScore"),
        (SupplierStatement, "SupplierStatement"),
        (Carrier, "Carrier"),
        (RateCard, "RateCard"),
        (Shipment, "Shipment"),
        (FreightCheck, "FreightCheck"),
        (SalesOrder, "SalesOrder"),
        (OrderException, "OrderException"),
        (SalesReturn, "SalesReturn"),
        (ImportBatch, "IngestBatch"),
        (CleansingIssue, "CleansingIssue"),
        (DedupCandidate, "DedupCandidate"),
        (MappingRule, "MappingRule"),
        (FxRate, "FxRate"),
        (FxRateDaily, "FxRate"),
        (ReconRun, "ReconRun"),
        (Voucher, "Voucher"),
        (Clearing, "Clearing"),
        (AccountingPeriod, "AccountingPeriod"),
        (CogsRun, "CogsRun"),
        (FxRevaluation, "FxRevaluation"),
        (OpeningBatch, "OpeningBatch"),
        (LandedCostVoucher, "LandedCostVoucher"),
        (VatReturn, "VatReturn"),
        (ExportRebateCase, "ExportRebateCase"),
        (ExpensePolicy, "ExpensePolicy"),
        (Budget, "Budget"),
        (ExpenseClaim, "ExpenseClaim"),
        (EmployeeAdvance, "EmployeeAdvance"),
        (TravelRequest, "TravelRequest"),
        (CrmCustomer, "Customer"),
        (CrmLead, "Lead"),
        (CrmOpportunity, "Opportunity"),
        (CrmActivity, "Activity"),
        (CrmTicket, "Ticket"),
        (AdCampaign, "AdCampaign"),
        (HrDepartment, "Department"),
        (HrEmployee, "Employee"),
        (HrLeaveRequest, "LeaveRequest"),
        (HrPayrollRule, "PayrollRule"),
        (HrTaxDeduction, "TaxDeduction"),
        (HrPayrollRun, "PayrollRun"),
        (OfficeContract, "OfficeContract"),
        (OfficeAsset, "Asset"),
        (OfficeDepreciationRun, "DepreciationRun"),
        (OfficeAnnouncement, "Announcement"),
        (OfficeSupplyRequest, "SupplyRequest"),
        (KbSpace, "KbSpace"),
        (KbPage, "KnowledgePage"),
        (KbLintFinding, "KbLintFinding"),
        (OnboardingChecklist, "OnboardingChecklist"),
        (Approval, "Approval"),
        (AgentSuggestion, "AgentSuggestion"),
        (AgentDefinitionRecord, "AgentDefinition"),
        (AgentToolReg, "AgentTool"),
        (McpServerRecord, "McpServer"),
        (AutonomyPolicyRecord, "AutonomyPolicy"),
        (EvalRun, "EvalRun"),
        (LlmBudget, "AgentBudget"),
        (AgentTaskRecord, "AgentTask"),
        (AgentInboxItem, "AgentInbox"),
        (TwinSnapshot, "TwinSnapshot"),
        (TwinDrift, "TwinDrift"),
        (TwinScenario, "TwinScenario"),
        (NotifyRule, "NotifyRule"),
        (NotifyChannel, "NotifyChannel"),
        (Notification, "Notification"),
        (ImBinding, "ImBinding"),
        (ImApprovalSetting, "ImApprovalSetting"),
        (PlatformAuthRecord, "PlatformAuth"),
        (LedgerTargetConfig, "LedgerTarget"),
    )

    existing_keys: set[tuple[str, str, int]] = set(
        session.execute(
            select(EntityVersion.entity_type, EntityVersion.entity_id, EntityVersion.version)
        ).all()
    )
    actor_row = session.get(AppUser, actor_id)
    effective_actor = actor_row.id if actor_row is not None else None

    added = 0
    for model, entity_type in targets:
        for ent_type, ent_id, ver in _version_rows_for_model(session, model, entity_type):
            if (ent_type, ent_id, ver) in existing_keys:
                continue
            existing_keys.add((ent_type, ent_id, ver))
            session.add(
                EntityVersion(
                    id=demo_uuid(f"ev.{ent_type}.{ent_id}.v{ver}"),
                    entity_type=ent_type,
                    entity_id=ent_id,
                    version=ver,
                    changed_at=now.astimezone(UTC),
                    actor_type="human",
                    actor_id=effective_actor,
                    on_behalf_of=effective_actor,
                    delegation_id=None,
                    run_id=None,
                    is_subagent=False,
                    channel="web",
                    action_id=f"{ent_type}.seed",
                    source_batch_id=None,
                    source_raw_row_id=None,
                    source_file=None,
                    source_rule_version=None,
                    before_json=None,
                    after_json={"id": ent_id, "version": ver},
                    diff_json=None,
                    audit_log_id=None,
                )
            )
            added += 1
    session.flush()
    return added


__all__ = ["beijing_now", "demo_uuid", "ensure_demo_file", "sync_all_entity_versions"]
