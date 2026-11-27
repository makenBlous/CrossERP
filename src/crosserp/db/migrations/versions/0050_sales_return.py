"""新增 sales_return 与 sales_return_line 表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0050_sales_return"
down_revision: str | Sequence[str] | None = "0049_sales_order_and_exc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sales_return",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("store_id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("disposition", sa.String(length=32), nullable=True),
        sa.Column("disposed_at", UtcDateTime(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["order_id"], ["sales_order.id"], name="fk_sales_return_order_id_sales_order"
        ),
        sa.ForeignKeyConstraint(["store_id"], ["store.id"], name="fk_sales_return_store_id_store"),
        sa.ForeignKeyConstraint(
            ["warehouse_id"], ["warehouse.id"], name="fk_sales_return_warehouse_id_warehouse"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.id"], name="fk_sales_return_created_by_app_user"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_sales_return"),
    )
    op.create_index("ix_sales_return_order_id", "sales_return", ["order_id"])
    op.create_index("ix_sales_return_store_id", "sales_return", ["store_id"])
    op.create_index("ix_sales_return_warehouse_id", "sales_return", ["warehouse_id"])
    op.create_index("ix_sales_return_status", "sales_return", ["status"])

    op.create_table(
        "sales_return_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("return_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=128), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["return_id"], ["sales_return.id"], name="fk_sales_return_line_return_id_sales_return"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_sales_return_line"),
    )
    op.create_index("ix_sales_return_line_return_id", "sales_return_line", ["return_id"])
    op.create_index("ix_sales_return_line_internal_sku", "sales_return_line", ["internal_sku"])


def downgrade() -> None:
    op.drop_index("ix_sales_return_line_internal_sku", table_name="sales_return_line")
    op.drop_index("ix_sales_return_line_return_id", table_name="sales_return_line")
    op.drop_table("sales_return_line")

    op.drop_index("ix_sales_return_status", table_name="sales_return")
    op.drop_index("ix_sales_return_warehouse_id", table_name="sales_return")
    op.drop_index("ix_sales_return_store_id", table_name="sales_return")
    op.drop_index("ix_sales_return_order_id", table_name="sales_return")
    op.drop_table("sales_return")
