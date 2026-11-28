"""v0.1 业务表。字段按实施方案第 4 节。不建 v0.5 表。

金额列用 Money4。汇率用 FxRate。时间用 UtcDateTime。JSON 用 JSON。
分类字段用 String(32)。不用数据库原生 ENUM。要建索引的字符串长度不超过 255。
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from crosserp.db.types import FxRate as FxRateColumn
from crosserp.db.types import Money4, UtcDateTime

_NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# 分类字段统一 32。原因码最长的 SETTLEMENT_UNBALANCED 也放得下。
_KIND = String(32)
_LONG_TEXT = Text().with_variant(mysql.MEDIUMTEXT(), "mysql")


class Base(DeclarativeBase):
    """v0.1 声明式基类。"""

    metadata = MetaData(naming_convention=_NAMING)


def _default_ingest_counts() -> dict[str, int]:
    return {"landed": 0, "valid": 0, "duplicate": 0, "quarantined": 0, "projected": 0}


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)


class ImportBatch(Base):
    """一次文件导入。只有成功批次才按 sha256 拒绝重复。失败批次可以重导。"""

    __tablename__ = "import_batch"
    __table_args__ = (Index("ix_import_batch_file_sha256", "file_sha256"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    connector_id: Mapped[str] = mapped_column(String(64))
    connector_version: Mapped[str] = mapped_column(String(32))
    file_name: Mapped[str] = mapped_column(String(512))
    file_sha256: Mapped[str | None] = mapped_column(String(64))
    done_sha256: Mapped[str | None] = mapped_column(String(64), unique=True)
    retry_of_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("import_batch.id")
    )
    failure_code: Mapped[str | None] = mapped_column(String(32))
    failure_reason: Mapped[str | None] = mapped_column(String(1000))
    imported_at: Mapped[datetime] = mapped_column(UtcDateTime())
    row_count: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(_KIND)
    error_count: Mapped[int] = mapped_column(Integer)
    # P1 ingest 统一链路字段。旧导入入口继续使用同一张表。
    source: Mapped[str] = mapped_column(_KIND, default="file", server_default="file")
    kind: Mapped[str] = mapped_column(_KIND, default="unknown", server_default="unknown")
    mapping_rule_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    counts_json: Mapped[dict[str, int]] = mapped_column(
        JSON(),
        default=_default_ingest_counts,
        server_default=text("('{}')"),
        nullable=False,
    )
    landed_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    valid_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    quarantined_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    projected_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    on_behalf_of: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class RawRow(Base):
    """原始行。主键用自增 BigInteger。数量大。推断不用 Uuid。

    SQLite 只有 INTEGER PRIMARY KEY 会自增。因此这一列在 SQLite 上用 Integer。
    MySQL 与 PostgreSQL 仍是 BIGINT。
    """

    __tablename__ = "raw_row"
    __table_args__ = (Index("ix_raw_row_batch_id", "batch_id"),)

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("import_batch.id"))
    row_no: Mapped[int] = mapped_column(Integer)
    payload_json: Mapped[Any] = mapped_column(JSON())
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    received_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


# 领域名称与历史表名的兼容别名：P1 不建立第二套 raw/import 表。  # noqa: RUF003
IngestBatch = ImportBatch
RawRecord = RawRow


class CleansingIssue(Base):
    """清洗隔离区中的一条问题记录。"""

    __tablename__ = "cleansing_issue"
    __table_args__ = (
        Index("ix_cleansing_issue_batch_id", "batch_id"),
        Index("ix_cleansing_issue_raw_record_id", "raw_record_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    batch_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("import_batch.id"))
    raw_record_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("raw_row.id"))
    row_no: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(_KIND)
    field: Mapped[str | None] = mapped_column(String(128), nullable=True)
    message: Mapped[str] = mapped_column(String(1000))
    suggestion_json: Mapped[Any | None] = mapped_column(JSON(), default=dict, nullable=True)
    status: Mapped[str] = mapped_column(_KIND, default="open", server_default="open")
    handler: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    money_impact: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    resolution_json: Mapped[Any | None] = mapped_column(JSON(), nullable=True)
    escalation_json: Mapped[Any | None] = mapped_column(JSON(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class CleansingIssueTransfer(Base):
    """清洗问题转交记录; 通知模块接入前作为站内待办的持久化记录。"""

    __tablename__ = "cleansing_issue_transfer"
    __table_args__ = (
        Index("ix_cleansing_issue_transfer_issue_id", "issue_id"),
        Index("ix_cleansing_issue_transfer_assignee", "assignee_user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    batch_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("import_batch.id"))
    issue_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("cleansing_issue.id"))
    assignee_user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    actor_type: Mapped[str] = mapped_column(String(16))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    on_behalf_of: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    attempts_json: Mapped[Any] = mapped_column(JSON(), default=list)
    evidence_json: Mapped[Any] = mapped_column(JSON(), default=list)
    suggestion_json: Mapped[Any | None] = mapped_column(JSON(), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class MappingRule(Base):
    """按规则键和版本保留的映射规则。"""

    __tablename__ = "mapping_rule"
    __table_args__ = (
        UniqueConstraint("rule_key", "rule_version", name="uq_mapping_rule_key_version"),
        Index("ix_mapping_rule_key", "rule_key"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    rule_key: Mapped[str] = mapped_column(String(128))
    rule_version: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(_KIND)
    body_json: Mapped[Any] = mapped_column(JSON())
    status: Mapped[str] = mapped_column(_KIND, default="active", server_default="active")
    verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    on_behalf_of: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)


class IngestProjection(Base):
    """一条原始记录在某个规则版本下的投射结果，记录补偿信息。"""  # noqa: RUF002

    __tablename__ = "ingest_projection"
    __table_args__ = (
        UniqueConstraint(
            "batch_id",
            "raw_record_id",
            "rule_version",
            "action_id",
            name="uq_ingest_projection_source_rule_action",
        ),
        Index("ix_ingest_projection_batch", "batch_id"),
        Index("ix_ingest_projection_entity", "entity_type", "entity_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    batch_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("import_batch.id"))
    raw_record_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("raw_row.id"))
    rule_version: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str] = mapped_column(String(64))
    action_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(_KIND)
    result_json: Mapped[Any] = mapped_column(JSON())
    undo_payload_json: Mapped[Any | None] = mapped_column(JSON(), nullable=True)
    compensated: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    compensated_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class Store(Base):
    """店铺。"""

    __tablename__ = "store"

    id: Mapped[uuid.UUID] = _uuid_pk()
    platform: Mapped[str] = mapped_column(_KIND)
    marketplace: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(255))
    currency: Mapped[str] = mapped_column(String(3))
    legal_entity: Mapped[str | None] = mapped_column(String(255), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)


class Warehouse(Base):
    """仓库主数据。"""

    __tablename__ = "warehouse"
    __table_args__ = (
        Index("ix_warehouse_name", "name"),
        Index("ix_warehouse_kind", "kind"),
        Index("ix_warehouse_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    country: Mapped[str] = mapped_column(String(64), nullable=False)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class Batch(Base):
    """库存批次与效期主数据。"""

    __tablename__ = "batch"
    __table_args__ = (
        UniqueConstraint("internal_sku", "batch_no", name="uq_batch_sku_batch_no"),
        Index("ix_batch_batch_no", "batch_no"),
        Index("ix_batch_internal_sku", "internal_sku"),
        Index("ix_batch_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    batch_no: Mapped[str] = mapped_column(String(128), nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[date | None] = mapped_column(Date(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class StockBalance(Base):
    """仓库 x SKU x 批次结存余额。"""

    __tablename__ = "stock_balance"
    __table_args__ = (
        UniqueConstraint(
            "warehouse_id",
            "internal_sku",
            "batch_key",
            name="uq_stock_balance_wh_sku_batch",
        ),
        CheckConstraint("on_hand >= 0", name="on_hand_non_negative"),
        CheckConstraint("reserved >= 0", name="reserved_non_negative"),
        Index("ix_stock_balance_warehouse_id", "warehouse_id"),
        Index("ix_stock_balance_internal_sku", "internal_sku"),
        Index("ix_stock_balance_batch_id", "batch_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    internal_sku: Mapped[str] = mapped_column(String(128), nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("batch.id"), nullable=True
    )
    batch_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    on_hand: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reserved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    balance_amount_minor: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0.0000")
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    moving_avg_unit_cost: Mapped[str] = mapped_column(String(32), nullable=False, default="0.0000")
    is_sellable: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class StockMovement(Base):
    """库存流水台账(只追加, 禁止更新或删除)."""

    __tablename__ = "stock_movement"
    __table_args__ = (
        Index("ix_stock_movement_warehouse_id", "warehouse_id"),
        Index("ix_stock_movement_internal_sku", "internal_sku"),
        Index("ix_stock_movement_batch_id", "batch_id"),
        Index("ix_stock_movement_source_type", "source_type"),
        Index("ix_stock_movement_source_id", "source_id"),
        Index("ix_stock_movement_posted_at", "posted_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    internal_sku: Mapped[str] = mapped_column(String(128), nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("batch.id"), nullable=True
    )
    qty_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    value_delta_minor: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    balance_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    balance_value_minor: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    moving_avg_unit_cost: Mapped[str] = mapped_column(String(32), nullable=False)
    source_type: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    posted_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class InventoryDoc(Base):
    """库存业务单据头(入库、出库、调拨)."""

    __tablename__ = "inventory_doc"
    __table_args__ = (
        Index("ix_inventory_doc_kind", "kind"),
        Index("ix_inventory_doc_warehouse_id", "warehouse_id"),
        Index("ix_inventory_doc_source_warehouse_id", "source_warehouse_id"),
        Index("ix_inventory_doc_destination_warehouse_id", "destination_warehouse_id"),
        Index("ix_inventory_doc_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=True
    )
    source_warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=True
    )
    destination_warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    reverse_reason: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    posted_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    reversed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class InventoryDocLine(Base):
    """库存业务单据明细行."""

    __tablename__ = "inventory_doc_line"
    __table_args__ = (
        Index("ix_inventory_doc_line_doc_id", "doc_id"),
        Index("ix_inventory_doc_line_internal_sku", "internal_sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    doc_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("inventory_doc.id"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(128), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("batch.id"), nullable=True
    )
    amount_minor: Mapped[Decimal | None] = mapped_column(Money4(), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    posted_amount_minor: Mapped[Decimal | None] = mapped_column(Money4(), nullable=True)


class StockCount(Base):
    """仓库盘点单头。"""

    __tablename__ = "stock_count"
    __table_args__ = (
        Index("ix_stock_count_warehouse_id", "warehouse_id"),
        Index("ix_stock_count_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    note: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    posted_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class StockCountLine(Base):
    """仓库盘点单明细行。"""

    __tablename__ = "stock_count_line"
    __table_args__ = (
        Index("ix_stock_count_line_count_id", "count_id"),
        Index("ix_stock_count_line_internal_sku", "internal_sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    count_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("stock_count.id"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(128), nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("batch.id"), nullable=True
    )
    book_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    count_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)


class InventoryAlert(Base):
    """库存预警记录 (低于安全库存、积压与 30 天临期)."""

    __tablename__ = "inventory_alert"
    __table_args__ = (
        UniqueConstraint(
            "warehouse_id",
            "internal_sku",
            "batch_key",
            "kind",
            name="uq_inv_alert_wh_sku_batch_kind",
        ),
        Index("ix_inventory_alert_warehouse_id", "warehouse_id"),
        Index("ix_inventory_alert_internal_sku", "internal_sku"),
        Index("ix_inventory_alert_batch_id", "batch_id"),
        Index("ix_inventory_alert_kind", "kind"),
        Index("ix_inventory_alert_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    internal_sku: Mapped[str] = mapped_column(String(128), nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("batch.id"), nullable=True
    )
    batch_key: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    current_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    threshold_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    expires_at: Mapped[date | None] = mapped_column(Date(), nullable=True)
    acked_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    acked_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class DemandFactor(Base):
    """补货需求因子主表 (促销、季节修正)."""

    __tablename__ = "demand_factor"
    __table_args__ = (
        CheckConstraint(
            "scope_kind IN ('sku', 'warehouse', 'store')",
            name="scope_kind",
        ),
        CheckConstraint(
            "status IN ('draft', 'approved')",
            name="status",
        ),
        Index("ix_demand_factor_status", "status"),
        Index("ix_demand_factor_scope", "scope_kind", "scope_target"),
        Index("ix_demand_factor_valid", "valid_from", "valid_to"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    scope: Mapped[str] = mapped_column(String(80), nullable=False)
    scope_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    scope_target: Mapped[str] = mapped_column(String(64), nullable=False)
    multiplier: Mapped[str] = mapped_column(String(32), nullable=False)
    valid_from: Mapped[date] = mapped_column(Date(), nullable=False)
    valid_to: Mapped[date] = mapped_column(Date(), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    proposed_by: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=False
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class ReplenishmentPlan(Base):
    """补货计划主表."""

    __tablename__ = "replenishment_plan"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'ready', 'superseded')",
            name="status",
        ),
        Index("ix_replenishment_plan_status", "status"),
        Index("ix_replenishment_plan_created_at", "created_at"),
        Index("ix_replenishment_plan_input_hash", "input_hash"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    horizon_days: Mapped[int] = mapped_column(Integer, nullable=False)
    warehouse_ids_json: Mapped[Any] = mapped_column(JSON(), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("job.id"), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class ReplenishmentPlanLine(Base):
    """补货计划明细行."""

    __tablename__ = "replenishment_plan_line"
    __table_args__ = (
        UniqueConstraint(
            "plan_id",
            "warehouse_id",
            "internal_sku",
            name="uq_replenishment_plan_line_plan_wh_sku",
        ),
        Index("ix_replenishment_plan_line_plan_id", "plan_id"),
        Index("ix_replenishment_plan_line_warehouse_id", "warehouse_id"),
        Index("ix_replenishment_plan_line_internal_sku", "internal_sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    plan_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("replenishment_plan.id"), nullable=False
    )
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    daily_scaled: Mapped[int] = mapped_column(Integer, nullable=False)
    safety_days: Mapped[int] = mapped_column(Integer, nullable=False)
    lead_time_days: Mapped[int] = mapped_column(Integer, nullable=False)
    available: Mapped[int] = mapped_column(Integer, nullable=False)
    in_transit_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    open_po_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    safety_stock: Mapped[int] = mapped_column(Integer, nullable=False)
    demand_factor_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("demand_factor.id"), nullable=True
    )
    multiplier: Mapped[str] = mapped_column(String(32), nullable=False)
    suggested_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    rounded_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    frozen: Mapped[bool] = mapped_column(Boolean(), nullable=False, default=False)
    converted_po_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("purchase_order.id"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class Category(Base):
    """商品类目树。版本由实体动作版本链同步维护。"""

    __tablename__ = "category"
    __table_args__ = (
        Index("ix_category_parent_id", "parent_id"),
        UniqueConstraint("parent_id", "name", name="uq_category_parent_name"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255))
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("category.id"), nullable=True
    )
    active: Mapped[bool] = mapped_column(Boolean(), default=True, server_default="1")
    version: Mapped[int] = mapped_column(Integer(), default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class Brand(Base):
    """商品品牌主数据。"""

    __tablename__ = "brand"
    __table_args__ = (Index("ix_brand_name", "name"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255))
    active: Mapped[bool] = mapped_column(Boolean(), default=True, server_default="1")
    version: Mapped[int] = mapped_column(Integer(), default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC)
    )
    provenance: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class Listing(Base):
    """平台 Listing。"""

    __tablename__ = "listing"
    __table_args__ = (
        UniqueConstraint("store_id", "platform_sku", name="uq_listing_store_platform_sku"),
        Index("ix_listing_store_id", "store_id"),
        Index("ix_listing_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"))
    platform_sku: Mapped[str] = mapped_column(String(128))
    asin: Mapped[str | None] = mapped_column(String(64))
    price: Mapped[Decimal] = mapped_column(Money4())
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(_KIND, default="active", server_default="active")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())
    provenance_json: Mapped[Any | None] = mapped_column(JSON())


class Sku(Base):
    """平台 SKU 与内部 SKU 的映射。"""

    __tablename__ = "sku"
    __table_args__ = (
        UniqueConstraint("store_id", "platform_sku", name="uq_sku_store_platform_sku"),
        Index("ix_sku_brand_id", "brand_id"),
        Index("ix_sku_category_id", "category_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("store.id"))
    platform_sku: Mapped[str] = mapped_column(String(128))
    internal_sku: Mapped[str] = mapped_column(String(128))
    title: Mapped[str | None] = mapped_column(String(512))
    title_en: Mapped[str | None] = mapped_column(String(512))
    brand_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("brand.id"))
    category_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("category.id"))
    uom: Mapped[str | None] = mapped_column(String(32))
    weight_kg: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    hs_code: Mapped[str | None] = mapped_column(String(32))
    aliases_json: Mapped[list[str]] = mapped_column(JSON(), nullable=False, default=list)
    source_refs_json: Mapped[list[Any]] = mapped_column(JSON(), nullable=False, default=list)
    merged_into_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean(), default=True, server_default="1")
    created_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class SkuMapping(Base):
    """平台 SKU 到内部 SKU 的建议或已确认映射。"""

    __tablename__ = "sku_mapping"
    __table_args__ = (
        Index("ix_sku_mapping_store_platform", "store_id", "platform_sku"),
        Index("ix_sku_mapping_internal_sku", "internal_sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    platform_sku: Mapped[str] = mapped_column(String(128))
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"))
    internal_sku: Mapped[str] = mapped_column(String(128))
    confidence: Mapped[str] = mapped_column(_KIND)
    source: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16))
    version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=lambda: datetime.now(UTC))
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), default=lambda: datetime.now(UTC))
    provenance_json: Mapped[Any] = mapped_column(JSON(), default=dict, nullable=False)


class SkuCost(Base):
    """按生效期存放的单位成本。取订单日期落在区间内的那条。"""

    __tablename__ = "sku_cost"
    __table_args__ = (
        Index("ix_sku_cost_internal_sku", "internal_sku"),
        Index("ix_sku_cost_period", "internal_sku", "period"),
        Index("ix_sku_cost_source_batch_id", "source_batch_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    internal_sku: Mapped[str] = mapped_column(String(128))
    valid_from: Mapped[datetime] = mapped_column(UtcDateTime())
    valid_to: Mapped[datetime | None] = mapped_column(UtcDateTime())
    unit_cost: Mapped[Decimal] = mapped_column(Money4())
    currency: Mapped[str] = mapped_column(String(3))
    freight_per_unit: Mapped[Decimal] = mapped_column(Money4())
    # 手工成本可以没有导入批次。推断。
    source_batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("import_batch.id"))
    # P1 成本期间 API 字段。旧导入数据没有 period, 按 valid_from 映射展示。
    period: Mapped[str | None] = mapped_column(String(7), nullable=True)
    source: Mapped[str] = mapped_column(String(16), default="purchase", server_default="purchase")
    status: Mapped[str] = mapped_column(String(16), default="effective", server_default="effective")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime | None] = mapped_column(
        UtcDateTime(), default=lambda: datetime.now(UTC), nullable=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        UtcDateTime(),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=True,
    )
    provenance_json: Mapped[Any | None] = mapped_column(JSON(), nullable=True)


class Bundle(Base):
    """组合装及其内部 SKU 组成。"""

    __tablename__ = "bundle"
    __table_args__ = (UniqueConstraint("bundle_sku", name="uq_bundle_bundle_sku"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    bundle_sku: Mapped[str] = mapped_column(String(128))
    components_json: Mapped[Any] = mapped_column(JSON())
    active: Mapped[bool] = mapped_column(Boolean(), default=True, server_default="1")
    version: Mapped[int] = mapped_column(Integer(), default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())
    provenance_json: Mapped[Any | None] = mapped_column(JSON())


class FeeReference(Base):
    """按 SKU、生效期存放的配送费参考值。"""

    __tablename__ = "fee_reference"
    __table_args__ = (
        Index("ix_fee_reference_internal_sku", "internal_sku"),
        Index("ix_fee_reference_source_batch_id", "source_batch_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("store.id"))
    internal_sku: Mapped[str] = mapped_column(String(64))
    fee_category: Mapped[str] = mapped_column(_KIND)
    currency: Mapped[str] = mapped_column(String(3))
    expected_per_unit: Mapped[Decimal] = mapped_column(Money4())
    valid_from: Mapped[datetime] = mapped_column(UtcDateTime())
    valid_to: Mapped[datetime | None] = mapped_column(UtcDateTime())
    source_batch_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("import_batch.id"))


class FxRate(Base):
    """用户填写的月汇率。v0.x 不调实时汇率。"""

    __tablename__ = "fx_rate"
    __table_args__ = (
        UniqueConstraint("period", "from_ccy", "to_ccy", name="uq_fx_rate_period_ccy"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    period: Mapped[str] = mapped_column(String(7))
    from_ccy: Mapped[str] = mapped_column(String(3))
    to_ccy: Mapped[str] = mapped_column(String(3))
    rate: Mapped[Decimal] = mapped_column(FxRateColumn())
    source: Mapped[str] = mapped_column(String(128))


class OrderLine(Base):
    """订单行。来自领星、赛狐或 Shopify 订单。"""

    __tablename__ = "order_line"
    __table_args__ = (
        Index("ix_order_line_store_id", "store_id"),
        Index("ix_order_line_platform_order_id", "platform_order_id"),
        Index("ix_order_line_source_batch_id", "source_batch_id"),
        Index("ix_order_line_raw_row_id", "raw_row_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"))
    platform_order_id: Mapped[str] = mapped_column(String(64))
    order_item_id: Mapped[str | None] = mapped_column(String(64))
    platform_sku: Mapped[str] = mapped_column(String(128))
    qty: Mapped[int] = mapped_column(Integer)
    order_date: Mapped[datetime] = mapped_column(UtcDateTime())
    # 实施方案 6.2 允许为空。空则不做金额比对。
    item_price: Mapped[Decimal | None] = mapped_column(Money4())
    currency: Mapped[str] = mapped_column(String(3))
    source_batch_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("import_batch.id"))
    raw_row_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("raw_row.id"))


class SalesOrder(Base):
    """销售订单主表。来源为历史 order_line 回填或导入投射。"""

    __tablename__ = "sales_order"
    __table_args__ = (
        UniqueConstraint("store_id", "order_no", name="uq_sales_order_store_order_no"),
        Index("ix_sales_order_store_id", "store_id"),
        Index("ix_sales_order_order_no", "order_no"),
        Index("ix_sales_order_ordered_at", "ordered_at"),
        Index("ix_sales_order_status", "status"),
        Index("ix_sales_order_fulfillment", "fulfillment"),
        Index("ix_sales_order_warehouse_id", "warehouse_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), nullable=False)
    order_no: Mapped[str] = mapped_column(String(128), nullable=False)
    ordered_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    fulfillment: Mapped[str] = mapped_column(String(32), nullable=False, default="Merchant")
    warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=True
    )
    tracking_no: Mapped[str | None] = mapped_column(String(128), nullable=True)
    shipped_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    refund_amount_minor: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0.0000")
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    customer_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    shipment_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    buyer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    buyer_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class SalesOrderLine(Base):
    """销售订单行。"""

    __tablename__ = "sales_order_line"
    __table_args__ = (
        Index("ix_sales_order_line_order_id", "order_id"),
        Index("ix_sales_order_line_internal_sku", "internal_sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("sales_order.id"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price_amount: Mapped[Decimal | None] = mapped_column(Money4(), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")


class OrderException(Base):
    """异常订单记录. 不提供手工创建接口, 由投射或物流轨迹分类生成."""

    __tablename__ = "order_exception"
    __table_args__ = (
        Index("ix_order_exception_order_id", "order_id"),
        Index("ix_order_exception_store_id", "store_id"),
        Index("ix_order_exception_warehouse_id", "warehouse_id"),
        Index("ix_order_exception_kind", "kind"),
        Index("ix_order_exception_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("sales_order.id"), nullable=False
    )
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), nullable=False)
    warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    tags_json: Mapped[list[str]] = mapped_column(JSON(), nullable=False, default=list)
    resolution_note: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class SalesReturn(Base):
    """销售退货单主表。"""

    __tablename__ = "sales_return"
    __table_args__ = (
        Index("ix_sales_return_order_id", "order_id"),
        Index("ix_sales_return_store_id", "store_id"),
        Index("ix_sales_return_warehouse_id", "warehouse_id"),
        Index("ix_sales_return_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("sales_order.id"), nullable=False
    )
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), nullable=False)
    warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="received")
    disposition: Mapped[str | None] = mapped_column(String(32), nullable=True)
    disposed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class SalesReturnLine(Base):
    """销售退货单明细行。"""

    __tablename__ = "sales_return_line"
    __table_args__ = (
        Index("ix_sales_return_line_return_id", "return_id"),
        Index("ix_sales_return_line_internal_sku", "internal_sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    return_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("sales_return.id"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(128), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)


class Carrier(Base):
    """物流承运商主数据。"""

    __tablename__ = "carrier"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'inactive')", name="status"),
        Index("ix_carrier_status", "status"),
        Index("ix_carrier_name", "name"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class RateCard(Base):
    """承运商运价卡主数据。"""

    __tablename__ = "rate_card"
    __table_args__ = (
        CheckConstraint(
            "charge_basis IN ('chargeable_weight', 'actual_weight', 'volume', 'qty')",
            name="charge_basis",
        ),
        Index("ix_rate_card_carrier_zone", "carrier_id", "zone"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    carrier_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("carrier.id"), nullable=False)
    charge_basis: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    zone: Mapped[str] = mapped_column(String(64), nullable=False)
    bands_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class Shipment(Base):
    """头程运单(在途孪生)."""

    __tablename__ = "shipment"
    __table_args__ = (
        CheckConstraint(
            "status IN ('planned', 'in_transit', 'arrived', 'closed')",
            name="status",
        ),
        Index("ix_shipment_carrier_id", "carrier_id"),
        Index("ix_shipment_origin_warehouse_id", "origin_warehouse_id"),
        Index("ix_shipment_destination_warehouse_id", "destination_warehouse_id"),
        Index("ix_shipment_status", "status"),
        Index("ix_shipment_eta", "eta"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    carrier_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("carrier.id"), nullable=False)
    origin_warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    destination_warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="planned")
    eta: Mapped[date | None] = mapped_column(Date(), nullable=True)
    last_tracking_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class ShipmentLine(Base):
    """头程运单明细行。"""

    __tablename__ = "shipment_line"
    __table_args__ = (Index("ix_shipment_line_shipment_id", "shipment_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    shipment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("shipment.id"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    move_amount_minor: Mapped[Decimal | None] = mapped_column(Money4(), nullable=True)


class ShipmentCharge(Base):
    """头程运单费用记录。"""

    __tablename__ = "shipment_charge"
    __table_args__ = (
        CheckConstraint(
            "charge_type IN ('freight', 'duty', 'customs', 'port', 'storage', 'accessory')",
            name="charge_type",
        ),
        Index("ix_shipment_charge_shipment_id", "shipment_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    shipment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("shipment.id"), nullable=False
    )
    charge_type: Mapped[str] = mapped_column(String(32), nullable=False)
    amount_minor: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    fx_rate: Mapped[Decimal | None] = mapped_column(FxRateColumn(), nullable=True)
    base_amount_minor: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class TrackingEvent(Base):
    """头程物流追踪事件。"""

    __tablename__ = "tracking_event"
    __table_args__ = (
        Index("ix_tracking_event_shipment_id", "shipment_id"),
        Index("ix_tracking_event_occurred_at", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    shipment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("shipment.id"), nullable=False
    )
    occurred_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(String(64), nullable=False)
    location: Mapped[str] = mapped_column(String(255), nullable=False)
    tags_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class FreightCheck(Base):
    """头程运费核对单。"""

    __tablename__ = "freight_check"
    __table_args__ = (
        UniqueConstraint("shipment_id", name="uq_freight_check_shipment_id"),
        CheckConstraint(
            "status IN ('open', 'matched', 'disputed')",
            name="status",
        ),
        Index("ix_freight_check_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    shipment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("shipment.id"), nullable=False
    )
    expected_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    expected_currency: Mapped[str] = mapped_column(String(8), nullable=False)
    billed_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    billed_currency: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    resolution_note: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class Supplier(Base):
    """供应商主数据。"""

    __tablename__ = "supplier"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'active', 'blocked')",
            name="status",
        ),
        Index("ix_supplier_status", "status"),
        Index("ix_supplier_name", "name"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    tax_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bank_account: Mapped[str | None] = mapped_column(String(64), nullable=True)
    aliases_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class PurchaseContract(Base):
    """采购合同。"""

    __tablename__ = "purchase_contract"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'active', 'expired')",
            name="status",
        ),
        Index("ix_purchase_contract_supplier_id", "supplier_id"),
        Index("ix_purchase_contract_status", "status"),
        Index("ix_purchase_contract_valid_to", "valid_to"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("supplier.id"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    valid_from: Mapped[date] = mapped_column(Date(), nullable=False)
    valid_to: Mapped[date] = mapped_column(Date(), nullable=False)
    file_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("file_object.id"), nullable=True
    )
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class PurchaseOrder(Base):
    """采购单主表。"""

    __tablename__ = "purchase_order"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'pending', 'approved', 'rejected', "
            "'partially_received', 'received', 'closed', 'cancelled')",
            name="status",
        ),
        Index("ix_purchase_order_supplier_id", "supplier_id"),
        Index("ix_purchase_order_warehouse_id", "warehouse_id"),
        Index("ix_purchase_order_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("supplier.id"), nullable=False
    )
    warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=True
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    fx_rate: Mapped[Decimal | None] = mapped_column(FxRateColumn(), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    total_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    base_total_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="human")
    from_plan_line_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    from_rfq_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class PurchaseOrderLine(Base):
    """采购单明细行。"""

    __tablename__ = "purchase_order_line"
    __table_args__ = (
        Index("ix_purchase_order_line_po_id", "po_id"),
        Index("ix_purchase_order_line_internal_sku", "internal_sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    po_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("purchase_order.id"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    received_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    returned_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unit_price: Mapped[str] = mapped_column(String(32), nullable=False)
    expected_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    line_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    base_line_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)


class Rfq(Base):
    """询价单主表。"""

    __tablename__ = "rfq"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'sent', 'quoted', 'awarded')",
            name="status",
        ),
        CheckConstraint(
            "delivery IN ('not_applicable', 'not_sent')",
            name="delivery",
        ),
        Index("ix_rfq_status", "status"),
        Index("ix_rfq_due_at", "due_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    delivery: Mapped[str] = mapped_column(String(32), nullable=False, default="not_applicable")
    due_at: Mapped[date] = mapped_column(Date(), nullable=False)
    supplier_ids_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    awarded_supplier_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    awarded_po_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class RfqLine(Base):
    """询价单明细行。"""

    __tablename__ = "rfq_line"
    __table_args__ = (Index("ix_rfq_line_rfq_id", "rfq_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    rfq_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("rfq.id"), nullable=False)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)


class RfqQuote(Base):
    """询价单供应商报价。"""

    __tablename__ = "rfq_quote"
    __table_args__ = (
        UniqueConstraint("rfq_id", "supplier_id", name="uq_rfq_quote_rfq_supplier"),
        Index("ix_rfq_quote_rfq_id", "rfq_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    rfq_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("rfq.id"), nullable=False)
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("supplier.id"), nullable=False
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    lines_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class Notification(Base):
    """站内通知消息表。"""

    __tablename__ = "notification"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('inventory_alert', 'order_exception', 'approval', 'shipment', "
            "'rfq_recorded', 'channel_test', 'replenishment')",
            name="kind",
        ),
        CheckConstraint(
            "status IN ('unread', 'read')",
            name="status",
        ),
        Index(
            "ix_notification_recipient_status_created",
            "recipient_user_id",
            "status",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    recipient_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="unread")
    ref_entity: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ref_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    read_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class NotifySubscriptionSet(Base):
    """用户通知订阅集合版本表。"""

    __tablename__ = "notify_subscription_set"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), primary_key=True, nullable=False
    )
    list_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class NotifySubscription(Base):
    """用户站内通知订阅明细表。"""

    __tablename__ = "notify_subscription"
    __table_args__ = (
        CheckConstraint(
            "channel IN ('in_app')",
            name="channel",
        ),
        UniqueConstraint(
            "user_id",
            "event_type",
            "channel",
            name="uq_notify_subscription_user_event_channel",
        ),
        Index("ix_notify_subscription_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class NotifyRule(Base):
    """系统通知规则配置表。"""

    __tablename__ = "notify_rule"
    __table_args__ = (
        CheckConstraint(
            "min_severity IS NULL OR min_severity IN ('info', 'warning')",
            name="min_severity",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    event_type: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    min_severity: Mapped[str | None] = mapped_column(String(16), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class NotifyChannel(Base):
    """通知渠道配置表 (密钥仅存 SHA-256 摘要 secret_digest)。"""

    __tablename__ = "notify_channel"
    __table_args__ = (
        CheckConstraint(
            "plugin IN ('feishu', 'wecom', 'dingtalk', 'email', 'webhook')",
            name="plugin",
        ),
        Index("ix_notify_channel_plugin", "plugin"),
        Index("ix_notify_channel_enabled", "enabled"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    plugin: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    endpoint_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    address: Mapped[str | None] = mapped_column(String(320), nullable=True)
    app_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    secret_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_tested_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    last_test_delivery: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class Report(Base):
    """自定义报表定义主表."""

    __tablename__ = "report"
    __table_args__ = (
        Index("ix_report_owner_id", "owner_id"),
        Index("ix_report_source_entity", "source_entity"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    source_entity: Mapped[str] = mapped_column(String(64), nullable=False)
    columns_json: Mapped[Any] = mapped_column(JSON(), nullable=False)
    filters_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    group_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class ReportRun(Base):
    """自定义报表运行结果与文件引用记录."""

    __tablename__ = "report_run"
    __table_args__ = (
        Index("ix_report_run_report_id", "report_id"),
        Index("ix_report_run_run_by", "run_by"),
        Index("ix_report_run_file_id", "file_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    report_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("report.id"), nullable=False)
    run_by: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    file_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("file_object.id"), nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    contains_sensitive: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class PurchaseReceipt(Base):
    """采购收货单主表。"""

    __tablename__ = "purchase_receipt"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'confirmed')",
            name="status",
        ),
        Index("ix_purchase_receipt_po_id", "po_id"),
        Index("ix_purchase_receipt_supplier_id", "supplier_id"),
        Index("ix_purchase_receipt_warehouse_id", "warehouse_id"),
        Index("ix_purchase_receipt_occurred_at", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    po_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("purchase_order.id"), nullable=False
    )
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("supplier.id"), nullable=False
    )
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="confirmed")
    occurred_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    base_total_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class PurchaseReceiptLine(Base):
    """采购收货单明细行。"""

    __tablename__ = "purchase_receipt_line"
    __table_args__ = (
        Index("ix_purchase_receipt_line_receipt_id", "receipt_id"),
        Index("ix_purchase_receipt_line_po_line_id", "po_line_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("purchase_receipt.id"), nullable=False
    )
    po_line_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("purchase_order_line.id"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    line_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    base_line_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)


class PurchaseReturn(Base):
    """采购退货单主表。"""

    __tablename__ = "purchase_return"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'confirmed')",
            name="status",
        ),
        Index("ix_purchase_return_po_id", "po_id"),
        Index("ix_purchase_return_supplier_id", "supplier_id"),
        Index("ix_purchase_return_warehouse_id", "warehouse_id"),
        Index("ix_purchase_return_status", "status"),
        Index("ix_purchase_return_confirmed_at", "confirmed_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    po_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("purchase_order.id"), nullable=False
    )
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("supplier.id"), nullable=False
    )
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    confirmed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    base_total_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class PurchaseReturnLine(Base):
    """采购退货单明细行。"""

    __tablename__ = "purchase_return_line"
    __table_args__ = (
        Index("ix_purchase_return_line_return_id", "return_id"),
        Index("ix_purchase_return_line_po_line_id", "po_line_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    return_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("purchase_return.id"), nullable=False
    )
    po_line_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("purchase_order_line.id"), nullable=False
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    line_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    base_line_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)


class SupplierScore(Base):
    """供应商评分记录表。"""

    __tablename__ = "supplier_score"
    __table_args__ = (
        CheckConstraint(
            "status IN ('scored', 'insufficient_data')",
            name="status",
        ),
        UniqueConstraint("supplier_id", name="uq_supplier_score_supplier_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("supplier.id"), nullable=False
    )
    as_of: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    period: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    score: Mapped[str | None] = mapped_column(String(32), nullable=True)
    factors_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class SupplierStatement(Base):
    """供应商对账单主表。"""

    __tablename__ = "supplier_statement"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'confirmed', 'disputed')",
            name="status",
        ),
        UniqueConstraint("supplier_id", "period", name="uq_supplier_statement_supplier_period"),
        Index("ix_supplier_statement_supplier_id", "supplier_id"),
        Index("ix_supplier_statement_period", "period"),
        Index("ix_supplier_statement_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    supplier_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("supplier.id"), nullable=False
    )
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    balance_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    dispute_reason: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class Settlement(Base):
    """一次结算或一次打款。"""

    __tablename__ = "settlement"
    __table_args__ = (
        UniqueConstraint("platform", "external_id", name="uq_settlement_platform_external_id"),
        Index("ix_settlement_store_id", "store_id"),
        Index("ix_settlement_source_batch_id", "source_batch_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"))
    platform: Mapped[str] = mapped_column(_KIND)
    external_id: Mapped[str] = mapped_column(String(64))
    period_start: Mapped[datetime] = mapped_column(UtcDateTime())
    period_end: Mapped[datetime] = mapped_column(UtcDateTime())
    # 打款前 deposit-date 可能为空。推断。
    deposit_date: Mapped[datetime | None] = mapped_column(UtcDateTime())
    total: Mapped[Decimal] = mapped_column(Money4())
    currency: Mapped[str] = mapped_column(String(3))
    source_batch_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("import_batch.id"))
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default="file", server_default="file"
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="imported", server_default="imported"
    )
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)


class SettlementLine(Base):
    """结算明细。Amazon 一行一个费用项。Shopify 一行一笔交易。"""

    __tablename__ = "settlement_line"
    __table_args__ = (
        Index("ix_settlement_line_settlement_id", "settlement_id"),
        Index("ix_settlement_line_raw_row_id", "raw_row_id"),
        # order_id 64 + sku 128。utf8mb4 下联合索引不超过 3072 字节。
        Index("ix_settlement_line_order_sku", "order_id", "sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    settlement_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("settlement.id"))
    transaction_type: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[str | None] = mapped_column(String(64))
    order_item_code: Mapped[str | None] = mapped_column(String(64))
    sku: Mapped[str | None] = mapped_column(String(128))
    qty: Mapped[int | None] = mapped_column(Integer)
    amount_type: Mapped[str | None] = mapped_column(String(64))
    amount_description: Mapped[str | None] = mapped_column(String(512))
    amount: Mapped[Decimal] = mapped_column(Money4())
    posted_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    raw_row_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("raw_row.id"))


class Fee(Base):
    """由 amount-type 与 amount-description 映射后的费用。"""

    __tablename__ = "fee"
    __table_args__ = (Index("ix_fee_settlement_line_id", "settlement_line_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    settlement_line_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("settlement_line.id"))
    fee_category: Mapped[str] = mapped_column(_KIND)
    amount: Mapped[Decimal] = mapped_column(Money4())


class ReconRun(Base):
    """一次确定性对账运行。重跑保留旧运行, 最新 done 运行是当前结果。"""

    __tablename__ = "recon_run"
    __table_args__ = (Index("ix_recon_run_store_period", "store_id", "period"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"))
    period: Mapped[str] = mapped_column(String(7))
    as_of: Mapped[date] = mapped_column(Date())
    rule_set_version: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(UtcDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    status: Mapped[str] = mapped_column(_KIND)
    groups_total: Mapped[int] = mapped_column(Integer)
    groups_matched: Mapped[int] = mapped_column(Integer)
    non_order_lines: Mapped[int] = mapped_column(Integer)
    created_by: Mapped[str | None] = mapped_column(String(64))


class Match(Base):
    """一条匹配结果。settlement_line_id 可空。表示组级匹配。推断。未另建组表。"""

    __tablename__ = "match"
    __table_args__ = (
        Index("ix_match_settlement_line_id", "settlement_line_id"),
        Index("ix_match_order_line_id", "order_line_id"),
        Index("ix_match_recon_run_id", "recon_run_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    recon_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("recon_run.id"))
    settlement_line_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("settlement_line.id")
    )
    order_line_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("order_line.id"))
    rule_id: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(_KIND)
    diff: Mapped[Decimal] = mapped_column(Money4())
    matched_at: Mapped[datetime] = mapped_column(UtcDateTime())


class Issue(Base):
    """未匹配或解析失败必须有一条异常。"""

    __tablename__ = "issue"
    __table_args__ = (
        Index("ix_issue_settlement_line_id", "settlement_line_id"),
        Index("ix_issue_order_line_id", "order_line_id"),
        Index("ix_issue_recon_run_id", "recon_run_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    recon_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("recon_run.id"))
    kind: Mapped[str] = mapped_column(_KIND)
    severity: Mapped[str] = mapped_column(_KIND)
    settlement_line_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("settlement_line.id")
    )
    order_line_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("order_line.id"))
    detail_json: Mapped[Any] = mapped_column(JSON())
    status: Mapped[str] = mapped_column(_KIND)
    resolution_note: Mapped[str | None] = mapped_column(String(2000))
    tags_json: Mapped[Any | None] = mapped_column(JSON(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class ProfitSnapshot(Base):
    """可复算的利润结果。ads 为空表示本期未含广告。"""

    __tablename__ = "profit_snapshot"
    __table_args__ = (
        Index("ix_profit_snapshot_store_id", "store_id"),
        Index("ix_profit_snapshot_recon_run_id", "recon_run_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    period: Mapped[str] = mapped_column(String(7))
    internal_sku: Mapped[str] = mapped_column(String(128))
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"))
    revenue: Mapped[Decimal] = mapped_column(Money4())
    fees: Mapped[Decimal] = mapped_column(Money4())
    refunds: Mapped[Decimal] = mapped_column(Money4())
    cogs: Mapped[Decimal | None] = mapped_column(Money4())
    freight: Mapped[Decimal | None] = mapped_column(Money4())
    ads: Mapped[Decimal | None] = mapped_column(Money4())
    profit: Mapped[Decimal | None] = mapped_column(Money4())
    currency: Mapped[str] = mapped_column(String(3))
    calc_version: Mapped[str] = mapped_column(String(32))
    inputs_hash: Mapped[str] = mapped_column(String(64))
    qty_sold: Mapped[int] = mapped_column(Integer, default=0)
    qty_refunded: Mapped[int] = mapped_column(Integer, default=0)
    qty_net: Mapped[int] = mapped_column(Integer, default=0)
    promotion: Mapped[Decimal] = mapped_column(Money4(), default=Decimal(0))
    fx_rate: Mapped[Decimal | None] = mapped_column(FxRateColumn())
    profit_cny: Mapped[Decimal | None] = mapped_column(Money4())
    ads_included: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(_KIND, default="ok")
    recon_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("recon_run.id"))


class AuditLog(Base):
    """业务审计。只追加。approval 与 app_user 是 v0.5 表。这里不做外键。

    seq 从 1 递增。应用分配。不用数据库自增。三库行为一致。
    """

    __tablename__ = "audit_log"
    __table_args__ = (UniqueConstraint("seq", name="uq_audit_log_seq"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    seq: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(UtcDateTime())
    actor_type: Mapped[str] = mapped_column(_KIND)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    actor_name: Mapped[str | None] = mapped_column(String(64))
    actor_role: Mapped[str | None] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(64))
    target_type: Mapped[str] = mapped_column(String(64))
    target_id: Mapped[str] = mapped_column(String(64))
    before_json: Mapped[Any | None] = mapped_column(JSON())
    after_json: Mapped[Any | None] = mapped_column(JSON())
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    approver_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    reason: Mapped[str | None] = mapped_column(String(512))
    request_id: Mapped[str | None] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(512))
    self_approved: Mapped[bool] = mapped_column(Boolean())
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))
    hash_version: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    agent_id: Mapped[str | None] = mapped_column(String(128))
    on_behalf_of: Mapped[str | None] = mapped_column(String(128))
    delegation_id: Mapped[str | None] = mapped_column(String(128))
    run_id: Mapped[str | None] = mapped_column(String(128))
    tool_call_id: Mapped[str | None] = mapped_column(String(128))
    is_subagent: Mapped[Any] = mapped_column(JSON(), default=False, nullable=True)
    subagent_name: Mapped[str | None] = mapped_column(String(128))
    channel: Mapped[str | None] = mapped_column(String(32))
    entity_type: Mapped[str | None] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(128))
    diff_json: Mapped[Any | None] = mapped_column(JSON())
    evidence_json: Mapped[Any | None] = mapped_column(JSON())
    model: Mapped[str | None] = mapped_column(String(128))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    llm_call: Mapped[str | None] = mapped_column(String(128))
    confidence: Mapped[Any | None] = mapped_column(JSON())
    autonomy_level: Mapped[str | None] = mapped_column(String(16))


class AuditHead(Base):
    """每条哈希链一行。last_id 只是指针。不加外键。避免和审计写入互相卡住。"""

    __tablename__ = "audit_head"
    __table_args__ = (UniqueConstraint("chain", name="uq_audit_head_chain"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    chain: Mapped[str] = mapped_column(String(32))
    last_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    last_hash: Mapped[str | None] = mapped_column(String(64))


class Approval(Base):
    """一张审批单。token 只在批准时返回一次，数据库只保存其哈希。"""  # noqa: RUF002

    __tablename__ = "approval"
    __table_args__ = (Index("ix_approval_target_type_target_id", "target_type", "target_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(32))
    payload_hash: Mapped[str | None] = mapped_column(String(64))
    requested_by: Mapped[str] = mapped_column(String(64))
    requested_at: Mapped[datetime] = mapped_column(UtcDateTime())
    approver: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    comment: Mapped[str | None] = mapped_column(String(1000))
    token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    used_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    approval_type: Mapped[str | None] = mapped_column(String(64))
    risk_tier: Mapped[str | None] = mapped_column(String(16))
    actor_type: Mapped[str] = mapped_column(String(16), default="human", server_default="human")
    on_behalf_of: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    resolution: Mapped[Any | None] = mapped_column(JSON())
    content_hash: Mapped[str | None] = mapped_column(String(64))
    initiator_confirmed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    initiator_confirmed_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    initiator_confirmation_hash: Mapped[str | None] = mapped_column(String(64))
    approver_ids: Mapped[Any | None] = mapped_column(JSON())
    current_step: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class ApprovalType(Base):
    __tablename__ = "approval_type"
    id: Mapped[uuid.UUID] = _uuid_pk()
    code: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    risk_tier: Mapped[str] = mapped_column(String(16))
    enabled: Mapped[bool] = mapped_column(Boolean(), default=True, server_default="1")
    template_json: Mapped[Any | None] = mapped_column(JSON())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class WorkflowRule(Base):
    __tablename__ = "workflow_rule"
    __table_args__ = (
        UniqueConstraint("approval_type", "version", name="uq_workflow_rule_type_version"),
    )
    id: Mapped[uuid.UUID] = _uuid_pk()
    approval_type: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer)
    steps_json: Mapped[Any] = mapped_column(JSON())
    enabled: Mapped[bool] = mapped_column(Boolean(), default=True, server_default="1")
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class AuditAlert(Base):
    __tablename__ = "audit_alert"
    id: Mapped[uuid.UUID] = _uuid_pk()
    kind: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default="open", server_default="open")
    detail_json: Mapped[Any | None] = mapped_column(JSON())
    audit_log_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    resolved_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())


class RetentionPolicy(Base):
    __tablename__ = "retention_policy"
    id: Mapped[uuid.UUID] = _uuid_pk()
    chain: Mapped[str] = mapped_column(String(32), unique=True)
    retain_days: Mapped[int] = mapped_column(Integer, default=3650, server_default="3650")
    archive_before: Mapped[datetime | None] = mapped_column(UtcDateTime())
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class ArchiveRun(Base):
    __tablename__ = "audit_archive_run"
    id: Mapped[uuid.UUID] = _uuid_pk()
    chain: Mapped[str] = mapped_column(String(32))
    upto_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    upto_hash: Mapped[str] = mapped_column(String(64))
    row_count: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class Voucher(Base):
    """凭证草稿及其输入/科目配置哈希。"""

    __tablename__ = "voucher"
    __table_args__ = (
        UniqueConstraint("voucher_no", name="uq_voucher_voucher_no"),
        Index("ix_voucher_store_period", "store_id", "period"),
        CheckConstraint(
            "total_debit >= 0 AND total_credit >= 0", name="voucher_totals_nonnegative"
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    voucher_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    period: Mapped[str] = mapped_column(String(7))
    source_type: Mapped[str] = mapped_column(String(32))
    source_id: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(16))
    docstatus: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    origin: Mapped[str] = mapped_column(
        String(16), nullable=False, default="human", server_default="human"
    )
    on_behalf_of: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    reverses_voucher_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    reversed_by_voucher_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    replaces_voucher_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    adjusts_voucher_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    company_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    currency: Mapped[str] = mapped_column(String(3))
    total_debit: Mapped[Decimal] = mapped_column(Money4())
    total_credit: Mapped[Decimal] = mapped_column(Money4())
    inputs_hash: Mapped[str] = mapped_column(String(64))
    accounts_hash: Mapped[str] = mapped_column(String(64))
    provenance_json: Mapped[Any | None] = mapped_column(JSON(), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class VoucherLine(Base):
    """凭证分录, 每行只能填借方或贷方。"""

    __tablename__ = "voucher_line"
    __table_args__ = (
        Index("ix_voucher_line_voucher_id", "voucher_id"),
        CheckConstraint(
            "debit >= 0 AND credit >= 0 AND NOT (debit > 0 AND credit > 0)",
            name="voucher_line_one_side",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    voucher_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("voucher.id"))
    line_no: Mapped[int] = mapped_column(Integer)
    account_key: Mapped[str] = mapped_column(String(64))
    account_code: Mapped[str] = mapped_column(String(32))
    account_name: Mapped[str] = mapped_column(String(128))
    debit: Mapped[Decimal] = mapped_column(Money4())
    credit: Mapped[Decimal] = mapped_column(Money4())
    summary: Mapped[str] = mapped_column(String(200))
    source_ref: Mapped[str] = mapped_column(String(128))


class PromptVersion(Base):
    __tablename__ = "prompt_version"
    __table_args__ = (UniqueConstraint("name", "sha256", name="uq_prompt_version_name_sha256"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(32))
    sha256: Mapped[str] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(_LONG_TEXT)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class LlmCall(Base):
    __tablename__ = "llm_call"

    id: Mapped[uuid.UUID] = _uuid_pk()
    ts: Mapped[datetime] = mapped_column(UtcDateTime())
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    username: Mapped[str | None] = mapped_column(String(64))
    channel: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(128))
    prompt_version_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("prompt_version.id"))
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    latency_ms: Mapped[int] = mapped_column(Integer)
    cost_estimate: Mapped[Decimal | None] = mapped_column(Money4())
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(16))
    refusal_reason: Mapped[str | None] = mapped_column(String(512))
    question_text: Mapped[str | None] = mapped_column(_LONG_TEXT)
    answer_text: Mapped[str | None] = mapped_column(_LONG_TEXT)
    trace_id: Mapped[str] = mapped_column(String(32))
    request_id: Mapped[str | None] = mapped_column(String(64))


class LlmToolCall(Base):
    __tablename__ = "llm_tool_call"
    __table_args__ = (Index("ix_llm_tool_call_llm_call_id", "llm_call_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    llm_call_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("llm_call.id"))
    seq: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str] = mapped_column(String(64))
    args_json: Mapped[Any] = mapped_column(JSON())
    result_rows: Mapped[int] = mapped_column(Integer)
    latency_ms: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))


class LlmBudget(Base):
    __tablename__ = "llm_budget"
    id: Mapped[uuid.UUID] = _uuid_pk()
    scope: Mapped[str] = mapped_column(String(16))
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    period: Mapped[str] = mapped_column(String(7))
    limit_amount: Mapped[Decimal | None] = mapped_column(Money4())
    limit_tokens: Mapped[int | None] = mapped_column(BigInteger())
    currency: Mapped[str] = mapped_column(String(3))
    warn_percent: Mapped[int] = mapped_column(Integer, default=80, server_default="80")
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class LlmAlert(Base):
    __tablename__ = "llm_alert"
    id: Mapped[uuid.UUID] = _uuid_pk()
    ts: Mapped[datetime] = mapped_column(UtcDateTime())
    budget_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("llm_budget.id"))
    kind: Mapped[str] = mapped_column(String(16))
    used_amount: Mapped[Decimal] = mapped_column(Money4())
    used_tokens: Mapped[int] = mapped_column(BigInteger())
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    acknowledged_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class EvalRun(Base):
    __tablename__ = "eval_run"
    id: Mapped[uuid.UUID] = _uuid_pk()
    ts: Mapped[datetime] = mapped_column(UtcDateTime())
    model: Mapped[str] = mapped_column(String(128))
    prompt_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    git_sha: Mapped[str] = mapped_column(String(40))
    total: Mapped[int] = mapped_column(Integer)
    passed: Mapped[int] = mapped_column(Integer)
    details_json: Mapped[Any] = mapped_column(JSON())
    triggered_by: Mapped[str] = mapped_column(String(64))


class ExportArtifact(Base):
    """一次审批后的外部文件产物。"""

    __tablename__ = "export_artifact"
    __table_args__ = (Index("ix_export_artifact_approval_id", "approval_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    approval_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("approval.id"))
    target_id: Mapped[str] = mapped_column(String(32))
    file_path: Mapped[str | None] = mapped_column(String(1000))
    ext_ref: Mapped[str | None] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class AuditCheckpoint(Base):
    """审计保留锚点。创建检查点不删除任何日志。"""

    __tablename__ = "audit_checkpoint"
    __table_args__ = (Index("ix_audit_checkpoint_chain_created_at", "chain", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    chain: Mapped[str] = mapped_column(String(32))
    upto_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    upto_hash: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class AuditExport(Base):
    """一次审计包导出的索引记录。"""

    __tablename__ = "audit_export"
    __table_args__ = (Index("ix_audit_export_file_id", "file_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    requested_by: Mapped[str] = mapped_column(String(64))
    actor_type: Mapped[str] = mapped_column(String(16), default="human", server_default="human")
    on_behalf_of: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    from_ts: Mapped[datetime] = mapped_column(UtcDateTime())
    to_ts: Mapped[datetime] = mapped_column(UtcDateTime())
    format: Mapped[str] = mapped_column(String(16))
    chain: Mapped[str] = mapped_column(String(32), default="audit_log", server_default="audit_log")
    filter_json: Mapped[Any] = mapped_column(JSON(), default=dict)
    row_count: Mapped[int] = mapped_column(Integer)
    first_hash: Mapped[str | None] = mapped_column(String(64))
    last_hash: Mapped[str | None] = mapped_column(String(64))
    file_sha256: Mapped[str] = mapped_column(String(64))
    file_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("file_object.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="ready", server_default="ready")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class AppUser(Base):
    """登录用户。用户只停用, 不物理删除。"""

    __tablename__ = "app_user"

    id: Mapped[uuid.UUID] = _uuid_pk()
    username: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(UtcDateTime())
    password_changed_at: Mapped[datetime] = mapped_column(UtcDateTime())
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    permission_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class UserRole(Base):
    """用户角色, 多角色可叠加。"""

    __tablename__ = "user_role"
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(64), primary_key=True)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    granted_at: Mapped[datetime] = mapped_column(UtcDateTime())


class UserSession(Base):
    """服务器端登录会话; id 存 token 的 sha256, 不存明文 cookie。"""

    __tablename__ = "user_session"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())
    last_seen_at: Mapped[datetime] = mapped_column(UtcDateTime())
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(512))
    csrf_token_hash: Mapped[str] = mapped_column(String(64))
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class ApiToken(Base):
    """API token 只保存哈希, 实际 token 由 T47 使用。"""

    __tablename__ = "api_token"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    name: Mapped[str] = mapped_column(String(64))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[Any] = mapped_column(JSON())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class AppSetting(Base):
    """可审计的系统设置。"""

    __tablename__ = "app_setting"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[Any] = mapped_column(JSON())
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class SecurityEvent(Base):
    """登录和权限事件独立哈希链。"""

    __tablename__ = "security_event"
    __table_args__ = (
        UniqueConstraint("seq", name="uq_security_event_seq"),
        Index("ix_security_event_ts", "ts"),
        Index("ix_security_event_user_ts", "user_id", "ts"),
        Index("ix_security_event_event_ts", "event", "ts"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    seq: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(UtcDateTime())
    event: Mapped[str] = mapped_column(String(32))
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    username: Mapped[str | None] = mapped_column(String(64))
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(512))
    request_id: Mapped[str | None] = mapped_column(String(64))
    detail_json: Mapped[Any | None] = mapped_column(JSON())
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class IdempotencyKey(Base):
    """JSON API 幂等键及首次响应; 过期记录可由维护任务清理.

    隔离范围是调用身份 + 方法 + 路由模板 + 键. scope_hash 是这四项的摘要,
    用来做唯一约束, 避免 MySQL 对多列 utf8mb4 索引超长.
    """

    __tablename__ = "idempotency_key"
    __table_args__ = (
        UniqueConstraint("idempotency_scope_hash", name="uq_idempotency_scope_hash"),
        Index("ix_idempotency_key_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    key: Mapped[str] = mapped_column(String(255))
    caller_identity: Mapped[str] = mapped_column(String(255))
    represented_user_id: Mapped[str] = mapped_column(String(64))
    actor_type: Mapped[str] = mapped_column(String(16))
    actor_key: Mapped[str] = mapped_column(String(128))
    http_method: Mapped[str] = mapped_column(String(16))
    route_template: Mapped[str] = mapped_column(String(255))
    idempotency_scope_hash: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int] = mapped_column(Integer)
    response_body: Mapped[str] = mapped_column(Text())
    response_headers: Mapped[Any] = mapped_column(JSON(), default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())


class PasswordResetToken(Base):
    """一次性密码重置令牌只保存摘要。"""

    __tablename__ = "password_reset_token"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())
    used_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class FileObject(Base):
    """上传文件元数据；内容保存在配置目录，sha256 唯一去重。"""  # noqa: RUF002

    __tablename__ = "file_object"
    __table_args__ = (UniqueConstraint("sha256", name="uq_file_object_sha256"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    sha256: Mapped[str] = mapped_column(String(64))
    filename: Mapped[str] = mapped_column(String(512))
    content_type: Mapped[str | None] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(BigInteger())
    storage_path: Mapped[str] = mapped_column(String(1000))
    uploaded_by: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class Job(Base):
    """CrossERP 自调度任务记录。"""

    __tablename__ = "job"

    id: Mapped[uuid.UUID] = _uuid_pk()
    kind: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    progress: Mapped[Decimal] = mapped_column(Numeric(6, 5), default=Decimal("0"))
    payload_json: Mapped[Any] = mapped_column(JSON(), default=dict)
    error: Mapped[str | None] = mapped_column(String(2000))
    result_ref: Mapped[str | None] = mapped_column(String(255))
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    started_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime())


class DocumentLink(Base):
    """单据关联通用边，后续业务域填充。"""  # noqa: RUF002

    __tablename__ = "document_link"
    __table_args__ = (
        Index("ix_document_link_from", "from_type", "from_id"),
        Index("ix_document_link_to", "to_type", "to_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    from_type: Mapped[str] = mapped_column(String(64))
    from_id: Mapped[str] = mapped_column(String(128))
    to_type: Mapped[str] = mapped_column(String(64))
    to_id: Mapped[str] = mapped_column(String(128))
    relation: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class Delegation(Base):
    """会话委托通行证和登出作废钩子所需的扩展记录。"""

    __tablename__ = "delegation"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    session_id: Mapped[str] = mapped_column(String(64))
    thread_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(128))
    scopes: Mapped[Any] = mapped_column(JSON(), default=list)
    permissions_epoch: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_autonomy: Mapped[str] = mapped_column(String(8), default="L1", server_default="L1")
    status: Mapped[str] = mapped_column(String(16), default="active")
    revoke_reason: Mapped[str | None] = mapped_column(String(32))
    last_seen_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class DedupCandidate(Base):
    """同一实体的别名候选; 原始候选记录只推进状态, 不删除。"""

    __tablename__ = "dedup_candidate"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'merged', 'rejected')", name="dedup_candidate_status"),
        CheckConstraint(
            "confidence IN ('exact', 'high', 'medium', 'low')",
            name="dedup_candidate_confidence",
        ),
        Index("ix_dedup_candidate_entity_status", "entity_type", "status"),
        Index("ix_dedup_candidate_updated_at", "updated_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    entity_type: Mapped[str] = mapped_column(String(64))
    ids: Mapped[Any] = mapped_column(JSON())
    reason: Mapped[str] = mapped_column(String(512))
    confidence: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="open", server_default="open")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    provenance: Mapped[Any] = mapped_column(JSON(), default=dict)
    merged_target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class EntityVersion(Base):
    """实体动作产生的不可变版本快照。"""

    __tablename__ = "entity_version"
    __table_args__ = (
        UniqueConstraint("entity_type", "entity_id", "version", name="uq_entity_version_number"),
        Index("ix_entity_version_entity", "entity_type", "entity_id", "version"),
        Index("ix_entity_version_batch", "source_batch_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    entity_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer)
    changed_at: Mapped[datetime] = mapped_column(UtcDateTime())
    actor_type: Mapped[str] = mapped_column(String(16))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    on_behalf_of: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    delegation_id: Mapped[str | None] = mapped_column(String(64))
    run_id: Mapped[str | None] = mapped_column(String(64))
    is_subagent: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    channel: Mapped[str] = mapped_column(String(32), default="web", server_default="web")
    action_id: Mapped[str | None] = mapped_column(String(128))
    source_batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    source_raw_row_id: Mapped[int | None] = mapped_column(BigInteger())
    source_file: Mapped[str | None] = mapped_column(String(512))
    source_rule_version: Mapped[str | None] = mapped_column(String(64))
    before_json: Mapped[Any | None] = mapped_column(JSON())
    after_json: Mapped[Any | None] = mapped_column(JSON())
    diff_json: Mapped[Any | None] = mapped_column(JSON())
    audit_log_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())


class ActionExecution(Base):
    """动作幂等记录; 与实体版本和审计在同一事务中写入。"""

    __tablename__ = "action_execution"
    __table_args__ = (
        UniqueConstraint("idempotency_scope_hash", name="uq_action_execution_scope_hash"),
        Index("ix_action_execution_entity", "entity_type", "entity_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    caller_identity: Mapped[str | None] = mapped_column(String(255))
    represented_user_id: Mapped[str | None] = mapped_column(String(64))
    actor_key: Mapped[str | None] = mapped_column(String(128))
    http_method: Mapped[str | None] = mapped_column(String(16))
    route_template: Mapped[str | None] = mapped_column(String(255))
    idempotency_scope_hash: Mapped[str | None] = mapped_column(String(64))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    action_id: Mapped[str] = mapped_column(String(128))
    actor_type: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(32))
    result_json: Mapped[Any | None] = mapped_column(JSON())
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    version: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class EntityEvent(Base):
    """动作产生的领域事件, 供站内摘要和后续订阅使用。"""

    __tablename__ = "entity_event"
    __table_args__ = (Index("ix_entity_event_entity", "entity_type", "entity_id", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    event_type: Mapped[str] = mapped_column(String(128))
    entity_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    action_id: Mapped[str | None] = mapped_column(String(128))
    payload_json: Mapped[Any] = mapped_column(JSON())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class AgentUndo(Base):
    """可撤销动作的不可变登记及一次性撤销状态。"""

    __tablename__ = "agent_undo"
    __table_args__ = (
        Index("ix_agent_undo_deadline", "deadline_at"),
        Index("ix_agent_undo_entity", "entity_type", "entity_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    suggestion_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    action_audit_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action_version: Mapped[int] = mapped_column(Integer, nullable=False)
    undo_payload_json: Mapped[Any] = mapped_column(JSON(), nullable=False)
    deadline_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    undone_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    undone_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class IamRole(Base):
    """权限模板/自定义角色。"""

    __tablename__ = "iam_role"

    id: Mapped[uuid.UUID] = _uuid_pk()
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    parent_ids: Mapped[Any] = mapped_column(JSON(), default=list)
    permissions: Mapped[Any] = mapped_column(JSON(), default=dict)
    data_scopes: Mapped[Any] = mapped_column(JSON(), default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    is_template: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class IamRolePermission(Base):
    """角色权限点明细, 与 JSON 快照保持一致并便于查询审计。"""

    __tablename__ = "iam_role_permission"
    __table_args__ = (UniqueConstraint("role_id", "permission"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    role_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("iam_role.id"))
    permission: Mapped[str] = mapped_column(String(128))
    effect: Mapped[str] = mapped_column(String(8))


class IamRoleInheritance(Base):
    """角色继承关系。"""

    __tablename__ = "iam_role_inheritance"
    __table_args__ = (UniqueConstraint("role_id", "parent_role_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    role_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("iam_role.id"))
    parent_role_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("iam_role.id"))


class IamPermissionOverride(Base):
    __tablename__ = "iam_permission_override"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    permission: Mapped[str] = mapped_column(String(128))
    effect: Mapped[str] = mapped_column(String(8))
    reason: Mapped[str] = mapped_column(String(512))
    data_scopes: Mapped[Any] = mapped_column(JSON(), default=list)
    starts_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class IamTemporaryGrant(Base):
    __tablename__ = "iam_temporary_grant"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    permission: Mapped[str] = mapped_column(String(128))
    effect: Mapped[str] = mapped_column(String(8))
    reason: Mapped[str] = mapped_column(String(512))
    starts_at: Mapped[datetime] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class IamFieldPolicy(Base):
    __tablename__ = "iam_field_policy"

    id: Mapped[uuid.UUID] = _uuid_pk()
    field_key: Mapped[str] = mapped_column(String(128), unique=True)
    permission: Mapped[str] = mapped_column(String(128))
    masked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class IamDataScopeRule(Base):
    __tablename__ = "iam_data_scope_rule"
    __table_args__ = (Index("ix_iam_data_scope_rule_role_id", "role_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128))
    entity: Mapped[str] = mapped_column(String(128))
    scope_type: Mapped[str] = mapped_column(String(32))
    values: Mapped[Any] = mapped_column(JSON(), default=list)
    role_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("iam_role.id"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class UserStoreGrant(Base):
    """用户负责或被授权的店铺。来源是设计表 user_store_grant。"""

    __tablename__ = "user_store_grant"

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), primary_key=True)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), primary_key=True)
    granted_by: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    granted_at: Mapped[datetime] = mapped_column(UtcDateTime())


class AgentStoreScope(Base):
    """智能体店铺收窄。没有行表示不额外限制。"""

    __tablename__ = "agent_store_scope"

    agent_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), primary_key=True)


class UserWarehouseGrant(Base):
    """用户负责或被授权的仓库.

    因 warehouse 表在 P2-01-warehouse(0044)创建, 暂不设数据库外键, 由 P2-01 或存在性校验承接.
    """

    __tablename__ = "user_warehouse_grant"

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), primary_key=True)
    warehouse_id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True)
    granted_by: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    granted_at: Mapped[datetime] = mapped_column(UtcDateTime())


class AgentWarehouseScope(Base):
    """智能体仓库收窄. 没有行表示不额外限制; warehouse 表在 P2-01-warehouse(0044)创建."""

    __tablename__ = "agent_warehouse_scope"

    agent_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    warehouse_id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True)


class IamAccessReview(Base):
    __tablename__ = "iam_access_review"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"))
    state: Mapped[str] = mapped_column(String(16), default="open")
    snapshot: Mapped[Any] = mapped_column(JSON(), default=dict)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())


class IamSodRule(Base):
    __tablename__ = "iam_sod_rule"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128))
    permissions: Mapped[Any] = mapped_column(JSON(), default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class IamModuleSwitch(Base):
    __tablename__ = "iam_module_switch"

    module: Mapped[str] = mapped_column(String(64), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    config: Mapped[Any] = mapped_column(JSON(), default=dict)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class IamDictionary(Base):
    __tablename__ = "iam_dictionary"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    values: Mapped[Any] = mapped_column(JSON(), default=list)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class IamSystemSetting(Base):
    """权限治理相关系统参数。"""

    __tablename__ = "iam_system_setting"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON(), default=dict)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())


class FxRateDaily(Base):
    """日汇率表。"""

    __tablename__ = "fx_rate_daily"
    __table_args__ = (
        UniqueConstraint("rate_date", "from_ccy", "to_ccy", name="uq_fx_rate_daily_date_ccy"),
        CheckConstraint("rate_num > 0 AND rate_den > 0", name="positive"),
        Index("ix_fx_rate_daily_rate_date", "rate_date"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    rate_date: Mapped[date] = mapped_column(Date(), nullable=False)
    from_ccy: Mapped[str] = mapped_column(String(8), nullable=False)
    to_ccy: Mapped[str] = mapped_column(String(8), nullable=False)
    rate_num: Mapped[int] = mapped_column(BigInteger, nullable=False)
    rate_den: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class SettlementSplitLine(Base):
    """平台结算清分行。"""

    __tablename__ = "settlement_split_line"
    __table_args__ = (
        Index("ix_settlement_split_line_settlement_id", "settlement_id"),
        Index("ix_settlement_split_line_bucket", "bucket"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    settlement_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("settlement.id"), nullable=False
    )
    bucket: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_fc: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    amount_cny: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    rate_text: Mapped[str] = mapped_column(String(32), nullable=False)
    fee_map_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    raw_row_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("raw_row.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class CashTransaction(Base):
    """资金流水。"""

    __tablename__ = "cash_transaction"
    __table_args__ = (
        Index("ix_cash_transaction_store_id", "store_id"),
        Index("ix_cash_transaction_value_date", "value_date"),
        Index("ix_cash_transaction_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    account_id: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    base_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    value_date: Mapped[date] = mapped_column(Date(), nullable=False)
    counterparty: Mapped[str] = mapped_column(String(128), nullable=False)
    reference_no: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    matched_ref: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class Clearing(Base):
    """收付款核销单。"""

    __tablename__ = "clearing"
    __table_args__ = (
        Index("ix_clearing_store_id", "store_id"),
        Index("ix_clearing_settlement_id", "settlement_id"),
        Index("ix_clearing_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    settlement_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("settlement.id"), nullable=True
    )
    cash_txn_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("cash_transaction.id"), nullable=True
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    bank_charge: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    fx_diff: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    rule_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    queue_status: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    items_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class AccountingPeriod(Base):
    """会计期间。"""

    __tablename__ = "accounting_period"
    __table_args__ = (
        UniqueConstraint("period", name="uq_accounting_period_period"),
        CheckConstraint(
            "status IN ('open', 'closing', 'closed', 'reopen_requested', 'reopened')",
            name="status",
        ),
        Index("ix_accounting_period_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    checklist_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    closed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    closing_voucher_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    reopen_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class PeriodReopenRequest(Base):
    """反结账申请。"""

    __tablename__ = "period_reopen_request"
    __table_args__ = (
        Index("ix_period_reopen_request_period", "period"),
        Index("ix_period_reopen_request_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    reason: Mapped[str] = mapped_column(String(2000), nullable=False)
    impact_text: Mapped[str] = mapped_column(String(2000), nullable=False)
    affected_voucher_ids_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    requested_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    closed_by_snapshot: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    reversal_voucher_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class CogsRun(Base):
    """成本结转运行。"""

    __tablename__ = "cogs_run"
    __table_args__ = (
        Index("ix_cogs_run_store_period", "store_id", "period"),
        Index("ix_cogs_run_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    total_cost: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    lines_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class FxRevaluation(Base):
    """期末未实现汇兑重估。"""

    __tablename__ = "fx_revaluation"
    __table_args__ = (
        Index("ix_fx_revaluation_period", "period"),
        Index("ix_fx_revaluation_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    base_currency: Mapped[str] = mapped_column(String(8), nullable=False)
    base_cny: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    revalued_cny: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    diff_cny: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    rate_text: Mapped[str] = mapped_column(String(32), nullable=False)
    reversal_policy: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    reversal_voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    details_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class LandedCostVoucher(Base):
    """到岸成本分摊单。"""

    __tablename__ = "landed_cost_voucher"
    __table_args__ = (
        Index("ix_landed_cost_voucher_shipment_id", "shipment_id"),
        Index("ix_landed_cost_voucher_period", "period"),
        Index("ix_landed_cost_voucher_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    shipment_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("shipment.id"), nullable=False
    )
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    basis: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    docstatus: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_cost: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    tail_difference: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class LandedCostCharge(Base):
    """到岸成本费用项。"""

    __tablename__ = "landed_cost_charge"
    __table_args__ = (Index("ix_landed_cost_charge_lcv_id", "lcv_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    lcv_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("landed_cost_voucher.id"), nullable=False
    )
    charge_type: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_fc: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    rate_text: Mapped[str] = mapped_column(String(32), nullable=False)
    amount_cny: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    basis: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class LandedCostAllocation(Base):
    """到岸成本分摊明细行。"""

    __tablename__ = "landed_cost_allocation"
    __table_args__ = (
        Index("ix_landed_cost_allocation_lcv_id", "lcv_id"),
        Index("ix_landed_cost_allocation_warehouse_sku", "warehouse_id", "internal_sku"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    lcv_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("landed_cost_voucher.id"), nullable=False
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("batch.id"), nullable=True
    )
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    weight: Mapped[int] = mapped_column(BigInteger, nullable=False)
    qty_total: Mapped[int] = mapped_column(Integer, nullable=False)
    qty_sold: Mapped[int] = mapped_column(Integer, nullable=False)
    qty_on_hand: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    to_stock: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    to_cogs: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    tail_flag: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class OpeningBatch(Base):
    """期初批次。"""

    __tablename__ = "opening_batch"
    __table_args__ = (
        Index("ix_opening_batch_period", "period"),
        Index("ix_opening_batch_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    as_of: Mapped[date] = mapped_column(Date(), nullable=False)
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    trial_debit: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    trial_credit: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    stock_total: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    source_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("import_batch.id"), nullable=True
    )
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    balances_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class OpeningStockLine(Base):
    """期初库存明细行。"""

    __tablename__ = "opening_stock_line"
    __table_args__ = (Index("ix_opening_stock_line_batch_id", "batch_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    batch_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("opening_batch.id"), nullable=False
    )
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=False
    )
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    lot_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class OpeningInvoiceLine(Base):
    """期初应收应付行。"""

    __tablename__ = "opening_invoice_line"
    __table_args__ = (
        CheckConstraint("side IN ('ar', 'ap')", name="side"),
        Index("ix_opening_invoice_line_batch_id", "batch_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    batch_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("opening_batch.id"), nullable=False
    )
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    partner_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    doc_no: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_fc: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    amount_cny: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    due_on: Mapped[date | None] = mapped_column(Date(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class TaxSiteConfig(Base):
    """海外站点与国内出口税务责任及税率配置。"""

    __tablename__ = "tax_site_config"
    __table_args__ = (
        UniqueConstraint(
            "store_id", "site", "effective_from", name="uq_tax_site_config_store_site_eff"
        ),
        CheckConstraint(
            "liability IN ('marketplace_collects', 'seller_self', 'not_applicable')",
            name="liability",
        ),
        CheckConstraint(
            "cn_export_mode IN ('exempt', 'refund', 'none')",
            name="cn_export_mode",
        ),
        CheckConstraint("vat_rate_num >= 0 AND vat_rate_den > 0", name="rate_positive"),
        Index("ix_tax_site_config_store_site", "store_id", "site"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    company_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), nullable=False)
    site: Mapped[str] = mapped_column(String(16), nullable=False)
    liability: Mapped[str] = mapped_column(String(32), nullable=False)
    vat_rate_num: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    vat_rate_den: Mapped[int] = mapped_column(BigInteger, nullable=False, default=100)
    cn_export_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="none")
    effective_from: Mapped[date] = mapped_column(Date(), nullable=False)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class VatMemoLine(Base):
    """平台代扣代缴 VAT 备查明细(只记备查, 不计提凭证)."""

    __tablename__ = "vat_memo_line"
    __table_args__ = (
        Index("ix_vat_memo_line_settlement_id", "settlement_id"),
        Index("ix_vat_memo_line_store_site_period", "store_id", "site", "period"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    settlement_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("settlement.id"), nullable=True
    )
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), nullable=False)
    site: Mapped[str] = mapped_column(String(16), nullable=False)
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False)
    amount_fc: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    amount_cny: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    source_row_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("raw_row.id"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class VatReturn(Base):
    """VAT 申报跟踪单(只做计提与跟踪, 不对外直报)."""

    __tablename__ = "vat_return"
    __table_args__ = (
        Index("ix_vat_return_store_id", "store_id"),
        Index("ix_vat_return_country_period", "country", "period"),
        Index("ix_vat_return_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    country: Mapped[str] = mapped_column(String(16), nullable=False)
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    platform_collected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    accrual_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    details_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class ExportRebateCase(Base):
    """出口退税/免税案卷与单证进度。"""

    __tablename__ = "export_rebate_case"
    __table_args__ = (
        Index("ix_export_rebate_case_store_id", "store_id"),
        Index("ix_export_rebate_case_status", "status"),
        Index("ix_export_rebate_case_po_id", "purchase_order_id"),
        Index("ix_export_rebate_case_so_id", "sales_order_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    case_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    purchase_order_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("purchase_order.id"), nullable=True
    )
    sales_order_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("sales_order.id"), nullable=True
    )
    period: Mapped[str | None] = mapped_column(String(7), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    rebate_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    docs_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    completeness: Mapped[str] = mapped_column(String(32), nullable=False, default="incomplete")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="collecting")
    validation_summary_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    filed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    filed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    filing_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class ExpensePolicy(Base):
    """费用报销标准配置。"""

    __tablename__ = "expense_policy"
    __table_args__ = (
        UniqueConstraint("code", name="uq_expense_policy_code"),
        Index("ix_expense_policy_category", "category"),
        Index("ix_expense_policy_active", "active"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False, default="general")
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    cap_amount: Mapped[Decimal | None] = mapped_column(Money4(), nullable=True)
    rules_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class Budget(Base):
    """部门期间费用预算。"""

    __tablename__ = "budget"
    __table_args__ = (
        UniqueConstraint("department", "period", name="uq_budget_department_period"),
        Index("ix_budget_department_period", "department", "period"),
        Index("ix_budget_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    department: Mapped[str] = mapped_column(String(64), nullable=False)
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    used: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    adjustments_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class ExpenseClaim(Base):
    """员工费用报销单。"""

    __tablename__ = "expense_claim"
    __table_args__ = (
        Index("ix_expense_claim_employee_id", "employee_id"),
        Index("ix_expense_claim_department", "department"),
        Index("ix_expense_claim_status", "status"),
        Index("ix_expense_claim_budget_id", "budget_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    claim_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    employee_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=False
    )
    department: Mapped[str] = mapped_column(String(64), nullable=False, default="dept_default")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    total: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    lines_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    attachments_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    budget_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("budget.id"), nullable=True
    )
    travel_request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    policy_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("expense_policy.id"), nullable=True
    )
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    origin: Mapped[str] = mapped_column(String(16), nullable=False, default="human")
    paid_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    payment_account: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class EmployeeAdvance(Base):
    """员工借款单。"""

    __tablename__ = "employee_advance"
    __table_args__ = (
        Index("ix_employee_advance_employee_id", "employee_id"),
        Index("ix_employee_advance_department", "department"),
        Index("ix_employee_advance_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    loan_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    employee_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=False
    )
    department: Mapped[str] = mapped_column(String(64), nullable=False, default="dept_default")
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    outstanding: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    reason: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    offset_claim_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("expense_claim.id"), nullable=True
    )
    paid_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    repayments_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class TravelRequest(Base):
    """员工出差申请。"""

    __tablename__ = "travel_request"
    __table_args__ = (
        Index("ix_travel_request_employee_id", "employee_id"),
        Index("ix_travel_request_department", "department"),
        Index("ix_travel_request_status", "status"),
        Index("ix_travel_request_matched_claim_id", "matched_claim_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    trip_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    employee_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=False
    )
    department: Mapped[str] = mapped_column(String(64), nullable=False, default="dept_default")
    destination: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    purpose: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    start_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    budget: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    matched_claim_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("expense_claim.id"), nullable=True
    )
    suggestions_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class TwinSnapshot(Base):
    """数字孪生历史快照。"""

    __tablename__ = "twin_snapshot"
    __table_args__ = (
        CheckConstraint("kind IN ('daily', 'period_close', 'event', 'manual')", name="kind"),
        Index("ix_twin_snapshot_kind", "kind"),
        Index("ix_twin_snapshot_as_of", "as_of"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    as_of: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    hash: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    state_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class TwinDrift(Base):
    """数字孪生偏差(系统状态与外部事实不一致)."""

    __tablename__ = "twin_drift"
    __table_args__ = (
        Index("ix_twin_drift_entity", "entity_type", "entity_id"),
        Index("ix_twin_drift_status", "status"),
        Index("ix_twin_drift_detected_at", "detected_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    handler: Mapped[str] = mapped_column(String(24), nullable=False, default="agent")
    agent_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    money_impact: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("warehouse.id"), nullable=True
    )
    field: Mapped[str] = mapped_column(String(64), nullable=False)
    system_value_json: Mapped[Any] = mapped_column(JSON(), nullable=True)
    external_value_json: Mapped[Any] = mapped_column(JSON(), nullable=True)
    external_source: Mapped[str] = mapped_column(String(128), nullable=False)
    detected_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="open")
    correction_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    escalation_json: Mapped[Any] = mapped_column(JSON(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class TwinScenario(Base):
    """数字孪生推演副本。"""

    __tablename__ = "twin_scenario"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'simulated', 'promoted', 'archived')",
            name="status",
        ),
        Index("ix_twin_scenario_owner_id", "owner_id"),
        Index("ix_twin_scenario_status", "status"),
        Index("ix_twin_scenario_base_snapshot_id", "base_snapshot_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    base_snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("twin_snapshot.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    assumptions_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    simulated_actions_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    results_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    promoted_refs_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class ModelConfigRecord(Base):
    """OpenAI 兼容模型设置与 AES-256-GCM 加密密钥, 严禁向只读智能体账号授权查询."""

    __tablename__ = "model_config"

    id: Mapped[uuid.UUID] = _uuid_pk()
    config_key: Mapped[str] = mapped_column(String(32), unique=True, default="default")
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    api_key_ciphertext: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    masked_api_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    key_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    temperature_text: Mapped[str | None] = mapped_column(String(16), nullable=True)
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_test_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AutonomyPolicyRecord(Base):
    """智能体动作自主等级策略及服务端硬上限。"""

    __tablename__ = "autonomy_policy"
    __table_args__ = (Index("ix_autonomy_policy_module", "module"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    action_pattern: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False)
    configured_level: Mapped[str] = mapped_column(String(8), nullable=False, default="L1")
    hard_cap_level: Mapped[str] = mapped_column(String(8), nullable=False, default="L1")
    requires_human_confirm: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentDefinitionRecord(Base):
    """智能体档案定义, 绑定角色模板、提示词与工具白名单."""

    __tablename__ = "agent_definition"

    id: Mapped[uuid.UUID] = _uuid_pk()
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    role_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="general-purpose")
    description: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    model_override: Mapped[str | None] = mapped_column(String(128), nullable=True)
    prompt_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    kb_space_ids_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    tool_ids_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    max_autonomy: Mapped[str] = mapped_column(String(8), nullable=False, default="L1")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentToolReg(Base):
    """智能体注册工具表, 含加密引用密钥, 严禁向只读智能体账号授权."""

    __tablename__ = "agent_tool_reg"
    __table_args__ = (Index("ix_agent_tool_reg_mcp_server_id", "mcp_server_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="erp")
    execution_mode: Mapped[str] = mapped_column(String(24), nullable=False, default="in_process")
    side_effect: Mapped[str] = mapped_column(String(16), nullable=False, default="none")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    allowed_roles_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    rate_limit_per_minute: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    max_autonomy_level: Mapped[str] = mapped_column(String(8), nullable=False, default="L1")
    config_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    secret_ciphertext: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    mcp_server_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    last_test_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class McpServerRecord(Base):
    """外部 HTTP MCP 服务器注册表, 含认证密文, 严禁向只读智能体账号授权."""

    __tablename__ = "mcp_server"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    transport: Mapped[str] = mapped_column(String(24), nullable=False, default="http")
    endpoint_url: Mapped[str] = mapped_column(String(512), nullable=False)
    auth_ciphertext: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    masked_auth: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    imported_tools_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentThread(Base):
    """智能体对话线程, 严格按创建用户隔离."""

    __tablename__ = "agent_thread"
    __table_args__ = (Index("ix_agent_thread_user_id", "user_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    agent_definition_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="新对话")
    page_context_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    last_message_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentMessage(Base):
    """智能体对话消息明细。"""

    __tablename__ = "agent_message"
    __table_args__ = (Index("ix_agent_message_thread_id", "thread_id", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    thread_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("agent_thread.id"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    tool_calls_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    citations_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentRun(Base):
    """智能体问答执行记录与状态追踪。"""

    __tablename__ = "agent_run"
    __table_args__ = (
        Index("ix_agent_run_user_id", "user_id"),
        Index("ix_agent_run_thread_id", "thread_id"),
        Index("ix_agent_run_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    thread_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    delegation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="running")
    question: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False)
    answer: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    initiator_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    page_context_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentRunStep(Base):
    """智能体运行步骤与工具调用轨迹。"""

    __tablename__ = "agent_run_step"
    __table_args__ = (Index("ix_agent_run_step_run_id", "run_id", "seq"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    run_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("agent_run.id"), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    step_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    tool_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="succeeded")
    input_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    output_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentCheckpoint(Base):
    """原生三库通用智能体断点与乐观锁表。"""

    __tablename__ = "agent_checkpoint"
    __table_args__ = (
        Index("ix_agent_checkpoint_thread_id", "thread_id", "step_seq"),
        Index("ix_agent_checkpoint_run_id", "run_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    thread_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("agent_thread.id"), nullable=False
    )
    run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    step_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    expected_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentSuggestion(Base):
    """智能体建议与审批联动生命周期。"""

    __tablename__ = "agent_suggestion"
    __table_args__ = (
        Index("ix_agent_suggestion_run_id", "agent_run_id"),
        Index("ix_agent_suggestion_behalf", "on_behalf_of"),
        Index("ix_agent_suggestion_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    module: Mapped[str] = mapped_column(String(32), nullable=False, default="agent")
    autonomy_level: Mapped[str] = mapped_column(String(8), nullable=False, default="L2")
    confidence: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="proposed")
    payload_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    evidence_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    on_behalf_of: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=False
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    undo_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    undo_deadline: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentTaskRecord(Base):
    """智能体定时与后台任务配置表。"""

    __tablename__ = "agent_task"
    __table_args__ = (Index("ix_agent_task_status", "status"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    task_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="scheduled")
    schedule_cron: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_definition_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="idle")
    config_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    last_run_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class AgentInboxItem(Base):
    """单据/票据识别收件箱草稿记录。"""

    __tablename__ = "agent_inbox_item"
    __table_args__ = (Index("ix_agent_inbox_item_user_id", "user_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    file_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    doc_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="invoice")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="parsed")
    extracted_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    suggestion_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class KbSpace(Base):
    """知识库空间与访问控制列表配置."""

    __tablename__ = "kb_space"

    id: Mapped[uuid.UUID] = _uuid_pk()
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    visibility: Mapped[str] = mapped_column(String(24), nullable=False, default="public")
    sensitivity: Mapped[str] = mapped_column(String(16), nullable=False, default="normal")
    reviewer_user_ids_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    acl_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    members_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class KbFolder(Base):
    """知识空间下的分层文件夹."""

    __tablename__ = "kb_folder"
    __table_args__ = (Index("ix_kb_folder_space_id", "space_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    space_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("kb_space.id"), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class KbPage(Base):
    """知识库文档与实体挂接页."""

    __tablename__ = "kb_page"
    __table_args__ = (
        Index("ix_kb_page_space_status", "space_id", "status"),
        Index("ix_kb_page_entity", "entity_type", "entity_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    space_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("kb_space.id"), nullable=False)
    folder_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    slug: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    current_version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content_md: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    entity_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    sources_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    tags_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    attachments_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class KbPageVersion(Base):
    """知识页不可变历史版本快照."""

    __tablename__ = "kb_page_version"
    __table_args__ = (UniqueConstraint("page_id", "version_no", name="uq_kb_page_version_no"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    page_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("kb_page.id"), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    content_md: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    change_note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    sources_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class KbReview(Base):
    """知识页发布审核记录."""

    __tablename__ = "kb_review"
    __table_args__ = (
        Index("ix_kb_review_page_id", "page_id"),
        Index("ix_kb_review_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    page_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("kb_page.id"), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    reviewer_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    submitted_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    decision_note: Mapped[str | None] = mapped_column(String(512), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class KbQaPair(Base):
    """知识库沉淀问答对与 AI 提炼草稿."""

    __tablename__ = "kb_qa_pair"
    __table_args__ = (Index("ix_kb_qa_pair_space_status", "space_id", "status"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    space_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("kb_space.id"), nullable=False)
    question: Mapped[str] = mapped_column(String(512), nullable=False)
    answer_md: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False)
    page_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="suggested")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class KbCompileRun(Base):
    """规则与知识页增量编译运行记录."""

    __tablename__ = "kb_compile_run"
    __table_args__ = (Index("ix_kb_compile_run_space_id", "space_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    space_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="completed")
    compiled_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rule_entries_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    triggered_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class KbLintFinding(Base):
    """知识体检与实体数据一致性告警."""

    __tablename__ = "kb_lint_finding"
    __table_args__ = (Index("ix_kb_lint_finding_space_status", "space_id", "status"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    space_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("kb_space.id"), nullable=False)
    page_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    finding_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    message: Mapped[str] = mapped_column(String(512), nullable=False)
    entity_ref_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    dismissed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class PersonalFileRecord(Base):
    """员工个人敏感档案文件登记, 仅本人或人事可读."""

    __tablename__ = "personal_file_record"
    __table_args__ = (Index("ix_personal_file_employee_id", "employee_user_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    employee_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=False
    )
    file_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="contract")
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class OnboardingChecklist(Base):
    """新人上手清单与个人进度配置."""

    __tablename__ = "onboarding_checklist"
    __table_args__ = (
        Index("ix_onboarding_checklist_role", "role_slug"),
        Index("ix_onboarding_checklist_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    role_slug: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    items_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    progress_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class PlatformAuthRecord(Base):
    """电商平台与 ERP 外部授权凭证表, 含加密密文, 严禁授予 crosserp_agent 读取权限."""

    __tablename__ = "platform_auth"

    id: Mapped[uuid.UUID] = _uuid_pk()
    platform: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="disconnected")
    account_alias: Mapped[str | None] = mapped_column(String(128), nullable=True)
    masked_credential: Mapped[str | None] = mapped_column(String(64), nullable=True)
    credential_ciphertext: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    key_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    scopes_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    connected_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    connected_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class IntegrationImportStaging(Base):
    """平台导出向导预览与确认状态记录."""

    __tablename__ = "integration_import_staging"
    __table_args__ = (
        Index("ix_integration_import_staging_batch_id", "batch_id"),
        Index("ix_integration_import_staging_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    connector_id: Mapped[str] = mapped_column(String(64), nullable=False)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="uploaded")
    preview_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    counts_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class IntegrationSyncJob(Base):
    """平台自动同步任务与确定性沙盒记录."""

    __tablename__ = "integration_sync_job"
    __table_args__ = (Index("ix_integration_sync_job_platform", "platform"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    sync_kind: Mapped[str] = mapped_column(String(32), nullable=False, default="orders_settlements")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="sandbox_simulated")
    summary_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    triggered_by: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)


class LedgerTargetConfig(Base):
    """外部账套输出配置与加密秘钥, 严禁授予 crosserp_agent 读取权限."""

    __tablename__ = "ledger_target_config"

    id: Mapped[uuid.UUID] = _uuid_pk()
    target: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    mode: Mapped[str] = mapped_column(String(24), nullable=False, default="xlsx_template")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    config_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    secret_ciphertext: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    masked_secret: Mapped[str | None] = mapped_column(String(64), nullable=True)
    has_secret: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_test_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class IntegrationLog(Base):
    """平台集成与同步调用运行日志(凭证已脱敏)."""

    __tablename__ = "integration_log"
    __table_args__ = (Index("ix_integration_log_category", "category", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    target_key: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="info")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="ok")
    message: Mapped[str] = mapped_column(String(512), nullable=False)
    detail_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


class HrDepartment(Base):
    """人事部门与组织架构树。"""

    __tablename__ = "hr_department"
    __table_args__ = (
        Index("ix_hr_department_parent_id", "parent_id"),
        Index("ix_hr_department_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    head_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class HrEmployee(Base):
    """员工档案与敏感薪资证件信息(受字段权限与部门范围保护)."""

    __tablename__ = "hr_employee"
    __table_args__ = (
        Index("ix_hr_employee_user_id", "user_id"),
        Index("ix_hr_employee_department_id", "department_id"),
        Index("ix_hr_employee_department_code", "department_code"),
        Index("ix_hr_employee_status", "employment_status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    employee_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    department_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("hr_department.id"), nullable=True
    )
    department_code: Mapped[str] = mapped_column(String(64), nullable=False, default="dept_default")
    position: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    manager_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    employment_status: Mapped[str] = mapped_column(String(24), nullable=False, default="onboarding")
    hire_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    offboard_date: Mapped[date | None] = mapped_column(Date(), nullable=True)
    base_salary_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0")
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    id_number: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    bank_account: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    leave_balance_days: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    contract_meta_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class HrAttendanceRecord(Base):
    """员工每日考勤记录。"""

    __tablename__ = "hr_attendance_record"
    __table_args__ = (
        UniqueConstraint("employee_id", "work_date", name="uq_hr_attendance_emp_date"),
        Index("ix_hr_attendance_user_id", "user_id"),
        Index("ix_hr_attendance_dept_date", "department_code", "work_date"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    employee_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("hr_employee.id"), nullable=False
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    department_code: Mapped[str] = mapped_column(String(64), nullable=False, default="dept_default")
    work_date: Mapped[date] = mapped_column(Date(), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="present")
    check_in_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    check_out_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    late_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    overtime_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    import_batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    source_file: Mapped[str | None] = mapped_column(String(255), nullable=True)
    row_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class HrLeaveRequest(Base):
    """员工请假申请单。"""

    __tablename__ = "hr_leave_request"
    __table_args__ = (
        Index("ix_hr_leave_request_employee_id", "employee_id"),
        Index("ix_hr_leave_request_user_id", "employee_user_id"),
        Index("ix_hr_leave_request_dept", "department_code"),
        Index("ix_hr_leave_request_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    employee_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("hr_employee.id"), nullable=False
    )
    employee_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    department_code: Mapped[str] = mapped_column(String(64), nullable=False, default="dept_default")
    leave_type: Mapped[str] = mapped_column(String(32), nullable=False, default="annual")
    start_date: Mapped[date] = mapped_column(Date(), nullable=False)
    end_date: Mapped[date] = mapped_column(Date(), nullable=False)
    leave_days: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    reason: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class HrPayrollRule(Base):
    """社保公积金与个税规则版本(未核实版本禁止用于正式算薪)."""

    __tablename__ = "hr_payroll_rule"
    __table_args__ = (Index("ix_hr_payroll_rule_city_status", "city", "status"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    city: Mapped[str] = mapped_column(String(64), nullable=False, default="SH")
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    effective_from: Mapped[date] = mapped_column(Date(), nullable=False)
    pension_rate: Mapped[Decimal] = mapped_column(FxRateColumn(), nullable=False)
    medical_rate: Mapped[Decimal] = mapped_column(FxRateColumn(), nullable=False)
    unemployment_rate: Mapped[Decimal] = mapped_column(FxRateColumn(), nullable=False)
    housing_fund_rate: Mapped[Decimal] = mapped_column(FxRateColumn(), nullable=False)
    base_min_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    base_max_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    tax_threshold_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("5000")
    )
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class HrTaxDeduction(Base):
    """员工个税专项附加扣除登记。"""

    __tablename__ = "hr_tax_deduction"
    __table_args__ = (
        Index("ix_hr_tax_deduction_employee_id", "employee_id"),
        Index("ix_hr_tax_deduction_user_id", "employee_user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    employee_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("hr_employee.id"), nullable=False
    )
    employee_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    department_code: Mapped[str] = mapped_column(String(64), nullable=False, default="dept_default")
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    monthly_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    effective_from: Mapped[date] = mapped_column(Date(), nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class HrPayrollRun(Base):
    """薪资计算批次(确定性计算、复核、提交审批与发薪凭证联动)."""

    __tablename__ = "hr_payroll_run"
    __table_args__ = (
        Index("ix_hr_payroll_run_period", "period"),
        Index("ix_hr_payroll_run_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    rule_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("hr_payroll_rule.id"), nullable=False
    )
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="calculated")
    employee_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    gross_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    net_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    tax_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    review_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    submitted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    published_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    adjustments_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class HrPayslip(Base):
    """员工月度工资条明细。"""

    __tablename__ = "hr_payslip"
    __table_args__ = (
        UniqueConstraint("payroll_run_id", "employee_id", name="uq_hr_payslip_run_emp"),
        Index("ix_hr_payslip_user_id", "employee_user_id"),
        Index("ix_hr_payslip_period", "period"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    payroll_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("hr_payroll_run.id"), nullable=False
    )
    employee_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("hr_employee.id"), nullable=False
    )
    employee_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    department_code: Mapped[str] = mapped_column(String(64), nullable=False, default="dept_default")
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    gross_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    social_personal_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    housing_fund_personal_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    taxable_cumulative_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    tax_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    net_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="calculated")
    adjustment_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class CrmCustomer(Base):
    """CRM 客户主档案。"""

    __tablename__ = "crm_customer"
    __table_args__ = (
        Index("ix_crm_customer_status", "status"),
        Index("ix_crm_customer_owner", "owner_user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="enterprise")
    country: Mapped[str] = mapped_column(String(32), nullable=False, default="US")
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    website: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    phone: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    note: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    tags_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class CrmContact(Base):
    """CRM 客户联系人(联系方式受字段权限脱敏)."""

    __tablename__ = "crm_contact"
    __table_args__ = (Index("ix_crm_contact_customer_id", "customer_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    customer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("crm_customer.id"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    phone: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class CrmLead(Base):
    """CRM 销售线索与转化记录。"""

    __tablename__ = "crm_lead"
    __table_args__ = (
        Index("ix_crm_lead_stage", "stage"),
        Index("ix_crm_lead_owner", "owner_user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    company: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    email: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    phone: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="website")
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    stage: Mapped[str] = mapped_column(String(24), nullable=False, default="new")
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("crm_customer.id"), nullable=True
    )
    contact_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("crm_contact.id"), nullable=True
    )
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class CrmOpportunity(Base):
    """CRM 商机与赢单销售订单草稿联动。"""

    __tablename__ = "crm_opportunity"
    __table_args__ = (
        Index("ix_crm_opportunity_customer_id", "customer_id"),
        Index("ix_crm_opportunity_store_id", "store_id"),
        Index("ix_crm_opportunity_stage", "stage"),
        Index("ix_crm_opportunity_sales_order_id", "sales_order_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    customer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("crm_customer.id"), nullable=False
    )
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    expected_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    internal_sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    qty: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    stage: Mapped[str] = mapped_column(String(24), nullable=False, default="open")
    lose_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    sales_order_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("sales_order.id"), nullable=True
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class CrmActivity(Base):
    """CRM 客户跟进提醒与日程记录。"""

    __tablename__ = "crm_activity"
    __table_args__ = (
        Index("ix_crm_activity_customer_id", "customer_id"),
        Index("ix_crm_activity_scheduled_at", "scheduled_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("crm_customer.id"), nullable=True
    )
    lead_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    opportunity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="call")
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="planned")
    note: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class CrmTicket(Base):
    """CRM 售后工单与对外回复记录。"""

    __tablename__ = "crm_ticket"
    __table_args__ = (
        Index("ix_crm_ticket_customer_id", "customer_id"),
        Index("ix_crm_ticket_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("crm_customer.id"), nullable=True
    )
    sales_order_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("sales_order.id"), nullable=True
    )
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False, default="after_sales")
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="open")
    replies_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class CrmCustomerReview(Base):
    """CRM 平台商品客户评价。"""

    __tablename__ = "crm_customer_review"
    __table_args__ = (
        Index("ix_crm_customer_review_store_id", "store_id"),
        Index("ix_crm_customer_review_listing_id", "listing_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("store.id"), nullable=True
    )
    listing_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("listing.id"), nullable=True
    )
    internal_sku: Mapped[str | None] = mapped_column(String(64), nullable=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="amazon")
    author: Mapped[str] = mapped_column(String(128), nullable=False)
    rating: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    content: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="published")
    reviewed_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class OfficeContract(Base):
    """行政合同管理表。"""

    __tablename__ = "office_contract"
    __table_args__ = (
        Index("ix_office_contract_status", "status"),
        Index("ix_office_contract_expires_at", "expires_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    contract_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    counterparty: Mapped[str] = mapped_column(String(128), nullable=False)
    effective_from: Mapped[date | None] = mapped_column(Date(), nullable=True)
    expires_at: Mapped[date] = mapped_column(Date(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    contract_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    owner_employee_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    note: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class OfficeAsset(Base):
    """行政固定资产与领用/折旧/处置状态表。"""

    __tablename__ = "office_asset"
    __table_args__ = (
        Index("ix_office_asset_status", "status"),
        Index("ix_office_asset_holder", "holder_employee_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    asset_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False, default="equipment")
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    purchase_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    salvage_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    accumulated_depreciation_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0")
    )
    monthly_depreciation_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0")
    )
    useful_life_months: Mapped[int] = mapped_column(Integer, nullable=False, default=36)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="idle")
    holder_employee_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("hr_employee.id"), nullable=True
    )
    checked_out_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    dispose_voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class OfficeDepreciationRun(Base):
    """固定资产月度折旧运行与凭证草稿记录。"""

    __tablename__ = "office_depreciation_run"
    __table_args__ = (Index("ix_office_depreciation_run_period", "period"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    asset_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    depreciation_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0")
    )
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("voucher.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="drafted")
    details_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class OfficeAnnouncement(Base):
    """行政公告草稿与发布表。"""

    __tablename__ = "office_announcement"
    __table_args__ = (Index("ix_office_announcement_status", "status"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(_LONG_TEXT, nullable=False, default="")
    audience: Mapped[str] = mapped_column(String(64), nullable=False, default="all")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="draft")
    published_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class OfficeSupply(Base):
    """办公用品库存主表。"""

    __tablename__ = "office_supply"

    id: Mapped[uuid.UUID] = _uuid_pk()
    code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    unit: Mapped[str] = mapped_column(String(24), nullable=False, default="pcs")
    on_hand_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    safety_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class OfficeSupplyRequest(Base):
    """办公用品领用申请单。"""

    __tablename__ = "office_supply_request"
    __table_args__ = (
        Index("ix_office_supply_request_supply_id", "supply_id"),
        Index("ix_office_supply_request_requester", "requester_user_id"),
        Index("ix_office_supply_request_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    supply_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("office_supply.id"), nullable=False
    )
    requester_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("app_user.id"), nullable=False
    )
    requested_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class AdCampaign(Base):
    """广告活动主表(按店铺隔离)."""

    __tablename__ = "ad_campaign"
    __table_args__ = (
        UniqueConstraint("store_id", "campaign_code", name="uq_ad_campaign_store_code"),
        Index("ix_ad_campaign_store_id", "store_id"),
        Index("ix_ad_campaign_status", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), nullable=False)
    campaign_code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False, default="amazon")
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    spend_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False, default=Decimal("0"))
    sales_revenue_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0")
    )
    impressions: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    clicks: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class AdSpendDaily(Base):
    """广告每日花费与效果导入明细。"""

    __tablename__ = "ad_spend_daily"
    __table_args__ = (
        Index("ix_ad_spend_daily_campaign_date", "campaign_id", "spend_date"),
        Index("ix_ad_spend_daily_store_id", "store_id"),
        Index("ix_ad_spend_daily_batch_id", "import_batch_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("ad_campaign.id"), nullable=False
    )
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), nullable=False)
    import_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(), ForeignKey("import_batch.id"), nullable=True
    )
    spend_date: Mapped[date] = mapped_column(Date(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    spend_amount: Mapped[Decimal] = mapped_column(Money4(), nullable=False)
    sales_revenue_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0")
    )
    impressions: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    clicks: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    source_file: Mapped[str | None] = mapped_column(String(255), nullable=True)
    row_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class AdAllocation(Base):
    """广告费按 SKU 分摊比例与金额。"""

    __tablename__ = "ad_allocation"
    __table_args__ = (
        UniqueConstraint(
            "campaign_id", "period", "internal_sku", name="uq_ad_allocation_camp_period_sku"
        ),
        Index("ix_ad_allocation_store_id", "store_id"),
        Index("ix_ad_allocation_period", "period"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(), ForeignKey("ad_campaign.id"), nullable=False
    )
    store_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("store.id"), nullable=False)
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    internal_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    ratio: Mapped[Decimal] = mapped_column(FxRateColumn(), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    allocated_spend_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("0")
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class ImBinding(Base):
    """用户与外部 IM 渠道身份绑定表。"""

    __tablename__ = "im_binding"
    __table_args__ = (
        UniqueConstraint("user_id", "channel", name="uq_im_binding_user_channel"),
        Index("ix_im_binding_channel_ext", "channel", "external_user_id"),
        Index("ix_im_binding_state", "oauth_state"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("app_user.id"), nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    external_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    oauth_state: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    bound_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    unbound_at: Mapped[datetime | None] = mapped_column(UtcDateTime(), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class ImApprovalSetting(Base):
    """IM 审批设置与加密回调密钥表, 严禁授予 crosserp_agent 读取权限."""

    __tablename__ = "im_approval_setting"

    id: Mapped[uuid.UUID] = _uuid_pk()
    setting_key: Mapped[str] = mapped_column(
        String(32), unique=True, nullable=False, default="default"
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    allowed_types_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    channels_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=list)
    card_ttl_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=1440)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    web_only_threshold_amount: Mapped[Decimal] = mapped_column(
        Money4(), nullable=False, default=Decimal("50000")
    )
    callback_secrets_ciphertext: Mapped[str | None] = mapped_column(_LONG_TEXT, nullable=True)
    masked_callback_secrets_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)
    key_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    provenance_json: Mapped[Any] = mapped_column(JSON(), nullable=False, default=dict)


class ImCallbackReplay(Base):
    """IM 审批卡片回调防重放登记表。"""

    __tablename__ = "im_callback_replay"
    __table_args__ = (
        UniqueConstraint("channel", "nonce", name="uq_im_callback_channel_nonce"),
        Index("ix_im_callback_replay_approval_id", "approval_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    approval_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    external_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decision: Mapped[str] = mapped_column(String(24), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    received_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)


V01_TABLES: frozenset[str] = frozenset(Base.metadata.tables)
