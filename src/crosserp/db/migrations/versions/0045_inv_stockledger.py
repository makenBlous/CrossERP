"""新增 batch、stock_balance 与只追加 stock_movement 表."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import Money4, UtcDateTime

revision: str = "0045_inv_stockledger"
down_revision: str | Sequence[str] | None = "0044_inv_warehouse"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "batch",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("batch_no", sa.String(length=128), nullable=False),
        sa.Column("internal_sku", sa.String(length=128), nullable=False),
        sa.Column("expires_at", sa.Date(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_batch"),
        sa.UniqueConstraint("internal_sku", "batch_no", name="uq_batch_sku_batch_no"),
    )
    op.create_index("ix_batch_batch_no", "batch", ["batch_no"])
    op.create_index("ix_batch_internal_sku", "batch", ["internal_sku"])
    op.create_index("ix_batch_expires_at", "batch", ["expires_at"])

    op.create_table(
        "stock_balance",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("internal_sku", sa.String(length=128), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("batch_key", sa.String(length=64), nullable=False),
        sa.Column("on_hand", sa.Integer(), nullable=False),
        sa.Column("reserved", sa.Integer(), nullable=False),
        sa.Column("balance_amount_minor", Money4(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("moving_avg_unit_cost", sa.String(length=32), nullable=False),
        sa.Column("is_sellable", sa.Boolean(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["warehouse_id"], ["warehouse.id"], name="fk_stock_balance_warehouse_id_warehouse"
        ),
        sa.ForeignKeyConstraint(["batch_id"], ["batch.id"], name="fk_stock_balance_batch_id_batch"),
        sa.PrimaryKeyConstraint("id", name="pk_stock_balance"),
        sa.UniqueConstraint(
            "warehouse_id",
            "internal_sku",
            "batch_key",
            name="uq_stock_balance_wh_sku_batch",
        ),
        sa.CheckConstraint("on_hand >= 0", name="ck_stock_balance_on_hand_non_negative"),
        sa.CheckConstraint("reserved >= 0", name="ck_stock_balance_reserved_non_negative"),
    )
    op.create_index("ix_stock_balance_warehouse_id", "stock_balance", ["warehouse_id"])
    op.create_index("ix_stock_balance_internal_sku", "stock_balance", ["internal_sku"])
    op.create_index("ix_stock_balance_batch_id", "stock_balance", ["batch_id"])

    op.create_table(
        "stock_movement",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("internal_sku", sa.String(length=128), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("qty_delta", sa.Integer(), nullable=False),
        sa.Column("value_delta_minor", Money4(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("balance_qty", sa.Integer(), nullable=False),
        sa.Column("balance_value_minor", Money4(), nullable=False),
        sa.Column("moving_avg_unit_cost", sa.String(length=32), nullable=False),
        sa.Column("source_type", sa.String(length=64), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("posted_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["warehouse_id"], ["warehouse.id"], name="fk_stock_movement_warehouse_id_warehouse"
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["batch.id"], name="fk_stock_movement_batch_id_batch"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_stock_movement"),
    )
    op.create_index("ix_stock_movement_warehouse_id", "stock_movement", ["warehouse_id"])
    op.create_index("ix_stock_movement_internal_sku", "stock_movement", ["internal_sku"])
    op.create_index("ix_stock_movement_batch_id", "stock_movement", ["batch_id"])
    op.create_index("ix_stock_movement_source_type", "stock_movement", ["source_type"])
    op.create_index("ix_stock_movement_source_id", "stock_movement", ["source_id"])
    op.create_index("ix_stock_movement_posted_at", "stock_movement", ["posted_at"])


def downgrade() -> None:
    op.drop_index("ix_stock_movement_posted_at", table_name="stock_movement")
    op.drop_index("ix_stock_movement_source_id", table_name="stock_movement")
    op.drop_index("ix_stock_movement_source_type", table_name="stock_movement")
    op.drop_index("ix_stock_movement_batch_id", table_name="stock_movement")
    op.drop_index("ix_stock_movement_internal_sku", table_name="stock_movement")
    op.drop_index("ix_stock_movement_warehouse_id", table_name="stock_movement")
    op.drop_table("stock_movement")

    op.drop_index("ix_stock_balance_batch_id", table_name="stock_balance")
    op.drop_index("ix_stock_balance_internal_sku", table_name="stock_balance")
    op.drop_index("ix_stock_balance_warehouse_id", table_name="stock_balance")
    op.drop_table("stock_balance")

    op.drop_index("ix_batch_expires_at", table_name="batch")
    op.drop_index("ix_batch_internal_sku", table_name="batch")
    op.drop_index("ix_batch_batch_no", table_name="batch")
    op.drop_table("batch")
