"""新增 warehouse 主数据表并播种系统唯一在途仓."""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime
from crosserp.inv.warehouse import TRANSIT_WAREHOUSE_ID

revision: str = "0044_inv_warehouse"
down_revision: str | Sequence[str] | None = "0043_iam_warehouse_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "warehouse",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("country", sa.String(length=64), nullable=False),
        sa.Column("owner", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_user.id"], name="fk_warehouse_created_by_app_user"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_warehouse"),
    )
    op.create_index("ix_warehouse_name", "warehouse", ["name"])
    op.create_index("ix_warehouse_kind", "warehouse", ["kind"])
    op.create_index("ix_warehouse_status", "warehouse", ["status"])

    warehouse_table = sa.table(
        "warehouse",
        sa.column("id", sa.Uuid()),
        sa.column("name", sa.String(length=255)),
        sa.column("kind", sa.String(length=32)),
        sa.column("country", sa.String(length=64)),
        sa.column("owner", sa.String(length=64)),
        sa.column("status", sa.String(length=16)),
        sa.column("version", sa.Integer()),
        sa.column("created_by", sa.Uuid()),
        sa.column("created_at", UtcDateTime()),
        sa.column("updated_at", UtcDateTime()),
    )
    now = datetime.now(UTC)
    op.bulk_insert(
        warehouse_table,
        [
            {
                "id": TRANSIT_WAREHOUSE_ID,
                "name": "系统在途仓",
                "kind": "transit",
                "country": "CN",
                "owner": None,
                "status": "active",
                "version": 1,
                "created_by": None,
                "created_at": now,
                "updated_at": now,
            }
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_warehouse_status", table_name="warehouse")
    op.drop_index("ix_warehouse_kind", table_name="warehouse")
    op.drop_index("ix_warehouse_name", table_name="warehouse")
    op.drop_table("warehouse")
