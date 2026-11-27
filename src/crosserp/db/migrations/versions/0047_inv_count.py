"""新增 stock_count 与 stock_count_line 表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0047_inv_count"
down_revision: str | Sequence[str] | None = "0046_inv_doc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "stock_count",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("note", sa.String(length=2000), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("posted_at", UtcDateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["warehouse_id"], ["warehouse.id"], name="fk_stock_count_warehouse_id_warehouse"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.id"], name="fk_stock_count_created_by_app_user"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_stock_count"),
    )
    op.create_index("ix_stock_count_warehouse_id", "stock_count", ["warehouse_id"])
    op.create_index("ix_stock_count_status", "stock_count", ["status"])

    op.create_table(
        "stock_count_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("count_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=128), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("book_qty", sa.Integer(), nullable=False),
        sa.Column("count_qty", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["count_id"], ["stock_count.id"], name="fk_stock_count_line_count_id_stock_count"
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["batch.id"], name="fk_stock_count_line_batch_id_batch"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_stock_count_line"),
    )
    op.create_index("ix_stock_count_line_count_id", "stock_count_line", ["count_id"])
    op.create_index("ix_stock_count_line_internal_sku", "stock_count_line", ["internal_sku"])


def downgrade() -> None:
    op.drop_index("ix_stock_count_line_internal_sku", table_name="stock_count_line")
    op.drop_index("ix_stock_count_line_count_id", table_name="stock_count_line")
    op.drop_table("stock_count_line")

    op.drop_index("ix_stock_count_status", table_name="stock_count")
    op.drop_index("ix_stock_count_warehouse_id", table_name="stock_count")
    op.drop_table("stock_count")
