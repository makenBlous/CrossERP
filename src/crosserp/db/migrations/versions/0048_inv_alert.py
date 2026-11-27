"""新增 inventory_alert 表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0048_inv_alert"
down_revision: str | Sequence[str] | None = "0047_inv_count"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "inventory_alert",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("internal_sku", sa.String(length=128), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("batch_key", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("current_qty", sa.Integer(), nullable=False),
        sa.Column("threshold_qty", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.Date(), nullable=True),
        sa.Column("acked_by", sa.Uuid(), nullable=True),
        sa.Column("acked_at", UtcDateTime(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["warehouse_id"], ["warehouse.id"], name="fk_inventory_alert_warehouse_id_warehouse"
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["batch.id"], name="fk_inventory_alert_batch_id_batch"
        ),
        sa.ForeignKeyConstraint(
            ["acked_by"], ["app_user.id"], name="fk_inventory_alert_acked_by_app_user"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_inventory_alert"),
        sa.UniqueConstraint(
            "warehouse_id",
            "internal_sku",
            "batch_key",
            "kind",
            name="uq_inv_alert_wh_sku_batch_kind",
        ),
    )
    op.create_index("ix_inventory_alert_warehouse_id", "inventory_alert", ["warehouse_id"])
    op.create_index("ix_inventory_alert_internal_sku", "inventory_alert", ["internal_sku"])
    op.create_index("ix_inventory_alert_batch_id", "inventory_alert", ["batch_id"])
    op.create_index("ix_inventory_alert_kind", "inventory_alert", ["kind"])
    op.create_index("ix_inventory_alert_status", "inventory_alert", ["status"])


def downgrade() -> None:
    op.drop_index("ix_inventory_alert_status", table_name="inventory_alert")
    op.drop_index("ix_inventory_alert_kind", table_name="inventory_alert")
    op.drop_index("ix_inventory_alert_batch_id", table_name="inventory_alert")
    op.drop_index("ix_inventory_alert_internal_sku", table_name="inventory_alert")
    op.drop_index("ix_inventory_alert_warehouse_id", table_name="inventory_alert")
    op.drop_table("inventory_alert")
