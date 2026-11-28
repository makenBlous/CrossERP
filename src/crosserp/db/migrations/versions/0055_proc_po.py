"""新增 purchase_order 与 purchase_order_line 采购单主子表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import FxRate, Money4, UtcDateTime

revision: str = "0055_proc_po"
down_revision: str | Sequence[str] | None = "0054_proc_contract"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "purchase_order",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("supplier_id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("fx_rate", FxRate(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("total_amount", Money4(), nullable=False),
        sa.Column("base_total_amount", Money4(), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("from_plan_line_id", sa.Uuid(), nullable=True),
        sa.Column("from_rfq_id", sa.Uuid(), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'pending', 'approved', 'rejected', "
            "'partially_received', 'received', 'closed', 'cancelled')",
            name="ck_purchase_order_status",
        ),
        sa.ForeignKeyConstraint(
            ["supplier_id"],
            ["supplier.id"],
            name="fk_purchase_order_supplier_id_supplier",
        ),
        sa.ForeignKeyConstraint(
            ["warehouse_id"],
            ["warehouse.id"],
            name="fk_purchase_order_warehouse_id_warehouse",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_purchase_order"),
    )
    op.create_index("ix_purchase_order_supplier_id", "purchase_order", ["supplier_id"])
    op.create_index("ix_purchase_order_warehouse_id", "purchase_order", ["warehouse_id"])
    op.create_index("ix_purchase_order_status", "purchase_order", ["status"])

    op.create_table(
        "purchase_order_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("po_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=64), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("received_qty", sa.Integer(), nullable=False),
        sa.Column("returned_qty", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.String(length=32), nullable=False),
        sa.Column("expected_at", UtcDateTime(), nullable=False),
        sa.Column("line_amount", Money4(), nullable=False),
        sa.Column("base_line_amount", Money4(), nullable=False),
        sa.ForeignKeyConstraint(
            ["po_id"],
            ["purchase_order.id"],
            name="fk_purchase_order_line_po_id_purchase_order",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_purchase_order_line"),
    )
    op.create_index("ix_purchase_order_line_po_id", "purchase_order_line", ["po_id"])
    op.create_index("ix_purchase_order_line_internal_sku", "purchase_order_line", ["internal_sku"])


def downgrade() -> None:
    op.drop_index("ix_purchase_order_line_internal_sku", table_name="purchase_order_line")
    op.drop_index("ix_purchase_order_line_po_id", table_name="purchase_order_line")
    op.drop_table("purchase_order_line")

    op.drop_index("ix_purchase_order_status", table_name="purchase_order")
    op.drop_index("ix_purchase_order_warehouse_id", table_name="purchase_order")
    op.drop_index("ix_purchase_order_supplier_id", table_name="purchase_order")
    op.drop_table("purchase_order")
