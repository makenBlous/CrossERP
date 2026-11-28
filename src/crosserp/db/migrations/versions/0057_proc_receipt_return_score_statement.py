"""新增采购收货、采购退货、供应商评分与对账单 6 张表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import Money4, UtcDateTime

revision: str = "0057_proc_receipt_return_score_statement"
down_revision: str | Sequence[str] | None = "0056_proc_rfq_and_notification"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "purchase_receipt",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("po_id", sa.Uuid(), nullable=False),
        sa.Column("supplier_id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("occurred_at", UtcDateTime(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("total_amount", Money4(), nullable=False),
        sa.Column("base_total_amount", Money4(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'confirmed')",
            name="ck_purchase_receipt_status",
        ),
        sa.ForeignKeyConstraint(
            ["po_id"],
            ["purchase_order.id"],
            name="fk_purchase_receipt_po_id_purchase_order",
        ),
        sa.ForeignKeyConstraint(
            ["supplier_id"],
            ["supplier.id"],
            name="fk_purchase_receipt_supplier_id_supplier",
        ),
        sa.ForeignKeyConstraint(
            ["warehouse_id"],
            ["warehouse.id"],
            name="fk_purchase_receipt_warehouse_id_warehouse",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_purchase_receipt"),
    )
    op.create_index("ix_purchase_receipt_po_id", "purchase_receipt", ["po_id"])
    op.create_index("ix_purchase_receipt_supplier_id", "purchase_receipt", ["supplier_id"])
    op.create_index("ix_purchase_receipt_warehouse_id", "purchase_receipt", ["warehouse_id"])
    op.create_index("ix_purchase_receipt_occurred_at", "purchase_receipt", ["occurred_at"])

    op.create_table(
        "purchase_receipt_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("receipt_id", sa.Uuid(), nullable=False),
        sa.Column("po_line_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=64), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("line_amount", Money4(), nullable=False),
        sa.Column("base_line_amount", Money4(), nullable=False),
        sa.ForeignKeyConstraint(
            ["receipt_id"],
            ["purchase_receipt.id"],
            name="fk_purchase_receipt_line_receipt_id_purchase_receipt",
        ),
        sa.ForeignKeyConstraint(
            ["po_line_id"],
            ["purchase_order_line.id"],
            name="fk_purchase_receipt_line_po_line_id_purchase_order_line",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_purchase_receipt_line"),
    )
    op.create_index("ix_purchase_receipt_line_receipt_id", "purchase_receipt_line", ["receipt_id"])
    op.create_index("ix_purchase_receipt_line_po_line_id", "purchase_receipt_line", ["po_line_id"])

    op.create_table(
        "purchase_return",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("po_id", sa.Uuid(), nullable=False),
        sa.Column("supplier_id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("confirmed_at", UtcDateTime(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("total_amount", Money4(), nullable=False),
        sa.Column("base_total_amount", Money4(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'confirmed')",
            name="ck_purchase_return_status",
        ),
        sa.ForeignKeyConstraint(
            ["po_id"],
            ["purchase_order.id"],
            name="fk_purchase_return_po_id_purchase_order",
        ),
        sa.ForeignKeyConstraint(
            ["supplier_id"],
            ["supplier.id"],
            name="fk_purchase_return_supplier_id_supplier",
        ),
        sa.ForeignKeyConstraint(
            ["warehouse_id"],
            ["warehouse.id"],
            name="fk_purchase_return_warehouse_id_warehouse",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_purchase_return"),
    )
    op.create_index("ix_purchase_return_po_id", "purchase_return", ["po_id"])
    op.create_index("ix_purchase_return_supplier_id", "purchase_return", ["supplier_id"])
    op.create_index("ix_purchase_return_warehouse_id", "purchase_return", ["warehouse_id"])
    op.create_index("ix_purchase_return_status", "purchase_return", ["status"])
    op.create_index("ix_purchase_return_confirmed_at", "purchase_return", ["confirmed_at"])

    op.create_table(
        "purchase_return_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("return_id", sa.Uuid(), nullable=False),
        sa.Column("po_line_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=64), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("line_amount", Money4(), nullable=False),
        sa.Column("base_line_amount", Money4(), nullable=False),
        sa.ForeignKeyConstraint(
            ["return_id"],
            ["purchase_return.id"],
            name="fk_purchase_return_line_return_id_purchase_return",
        ),
        sa.ForeignKeyConstraint(
            ["po_line_id"],
            ["purchase_order_line.id"],
            name="fk_purchase_return_line_po_line_id_purchase_order_line",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_purchase_return_line"),
    )
    op.create_index("ix_purchase_return_line_return_id", "purchase_return_line", ["return_id"])
    op.create_index("ix_purchase_return_line_po_line_id", "purchase_return_line", ["po_line_id"])

    op.create_table(
        "supplier_score",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("supplier_id", sa.Uuid(), nullable=False),
        sa.Column("as_of", UtcDateTime(), nullable=False),
        sa.Column("period", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("score", sa.String(length=32), nullable=True),
        sa.Column("factors_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('scored', 'insufficient_data')",
            name="ck_supplier_score_status",
        ),
        sa.ForeignKeyConstraint(
            ["supplier_id"],
            ["supplier.id"],
            name="fk_supplier_score_supplier_id_supplier",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_supplier_score"),
        sa.UniqueConstraint("supplier_id", name="uq_supplier_score_supplier_id"),
    )

    op.create_table(
        "supplier_statement",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("supplier_id", sa.Uuid(), nullable=False),
        sa.Column("period", sa.String(length=7), nullable=False),
        sa.Column("balance_amount", Money4(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("dispute_reason", sa.String(length=2000), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'confirmed', 'disputed')",
            name="ck_supplier_statement_status",
        ),
        sa.ForeignKeyConstraint(
            ["supplier_id"],
            ["supplier.id"],
            name="fk_supplier_statement_supplier_id_supplier",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_supplier_statement"),
        sa.UniqueConstraint("supplier_id", "period", name="uq_supplier_statement_supplier_period"),
    )
    op.create_index("ix_supplier_statement_supplier_id", "supplier_statement", ["supplier_id"])
    op.create_index("ix_supplier_statement_period", "supplier_statement", ["period"])
    op.create_index("ix_supplier_statement_status", "supplier_statement", ["status"])


def downgrade() -> None:
    op.drop_index("ix_supplier_statement_status", table_name="supplier_statement")
    op.drop_index("ix_supplier_statement_period", table_name="supplier_statement")
    op.drop_index("ix_supplier_statement_supplier_id", table_name="supplier_statement")
    op.drop_table("supplier_statement")

    op.drop_table("supplier_score")

    op.drop_index("ix_purchase_return_line_po_line_id", table_name="purchase_return_line")
    op.drop_index("ix_purchase_return_line_return_id", table_name="purchase_return_line")
    op.drop_table("purchase_return_line")

    op.drop_index("ix_purchase_return_confirmed_at", table_name="purchase_return")
    op.drop_index("ix_purchase_return_status", table_name="purchase_return")
    op.drop_index("ix_purchase_return_warehouse_id", table_name="purchase_return")
    op.drop_index("ix_purchase_return_supplier_id", table_name="purchase_return")
    op.drop_index("ix_purchase_return_po_id", table_name="purchase_return")
    op.drop_table("purchase_return")

    op.drop_index("ix_purchase_receipt_line_po_line_id", table_name="purchase_receipt_line")
    op.drop_index("ix_purchase_receipt_line_receipt_id", table_name="purchase_receipt_line")
    op.drop_table("purchase_receipt_line")

    op.drop_index("ix_purchase_receipt_occurred_at", table_name="purchase_receipt")
    op.drop_index("ix_purchase_receipt_warehouse_id", table_name="purchase_receipt")
    op.drop_index("ix_purchase_receipt_supplier_id", table_name="purchase_receipt")
    op.drop_index("ix_purchase_receipt_po_id", table_name="purchase_receipt")
    op.drop_table("purchase_receipt")
