"""新增 inventory_doc 与 inventory_doc_line 表."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import Money4, UtcDateTime

revision: str = "0046_inv_doc"
down_revision: str | Sequence[str] | None = "0045_inv_stockledger"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "inventory_doc",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=True),
        sa.Column("source_warehouse_id", sa.Uuid(), nullable=True),
        sa.Column("destination_warehouse_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("reverse_reason", sa.String(length=2000), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("posted_at", UtcDateTime(), nullable=True),
        sa.Column("reversed_at", UtcDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["warehouse_id"], ["warehouse.id"], name="fk_inventory_doc_warehouse_id_warehouse"
        ),
        sa.ForeignKeyConstraint(
            ["source_warehouse_id"],
            ["warehouse.id"],
            name="fk_inventory_doc_source_warehouse_id_warehouse",
        ),
        sa.ForeignKeyConstraint(
            ["destination_warehouse_id"],
            ["warehouse.id"],
            name="fk_inventory_doc_destination_warehouse_id_warehouse",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.id"], name="fk_inventory_doc_created_by_app_user"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_inventory_doc"),
    )
    op.create_index("ix_inventory_doc_kind", "inventory_doc", ["kind"])
    op.create_index("ix_inventory_doc_warehouse_id", "inventory_doc", ["warehouse_id"])
    op.create_index(
        "ix_inventory_doc_source_warehouse_id", "inventory_doc", ["source_warehouse_id"]
    )
    op.create_index(
        "ix_inventory_doc_destination_warehouse_id",
        "inventory_doc",
        ["destination_warehouse_id"],
    )
    op.create_index("ix_inventory_doc_status", "inventory_doc", ["status"])

    op.create_table(
        "inventory_doc_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("doc_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=128), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("amount_minor", Money4(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("posted_amount_minor", Money4(), nullable=True),
        sa.ForeignKeyConstraint(
            ["doc_id"], ["inventory_doc.id"], name="fk_inventory_doc_line_doc_id_inventory_doc"
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["batch.id"], name="fk_inventory_doc_line_batch_id_batch"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_inventory_doc_line"),
    )
    op.create_index("ix_inventory_doc_line_doc_id", "inventory_doc_line", ["doc_id"])
    op.create_index("ix_inventory_doc_line_internal_sku", "inventory_doc_line", ["internal_sku"])


def downgrade() -> None:
    op.drop_index("ix_inventory_doc_line_internal_sku", table_name="inventory_doc_line")
    op.drop_index("ix_inventory_doc_line_doc_id", table_name="inventory_doc_line")
    op.drop_table("inventory_doc_line")

    op.drop_index("ix_inventory_doc_status", table_name="inventory_doc")
    op.drop_index("ix_inventory_doc_destination_warehouse_id", table_name="inventory_doc")
    op.drop_index("ix_inventory_doc_source_warehouse_id", table_name="inventory_doc")
    op.drop_index("ix_inventory_doc_warehouse_id", table_name="inventory_doc")
    op.drop_index("ix_inventory_doc_kind", table_name="inventory_doc")
    op.drop_table("inventory_doc")
