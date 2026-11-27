"""新增 carrier 与 rate_card 表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0051_logi_carrier_ratecard"
down_revision: str | Sequence[str] | None = "0050_sales_return"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "carrier",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint("status IN ('active', 'inactive')", name="ck_carrier_status"),
        sa.PrimaryKeyConstraint("id", name="pk_carrier"),
    )
    op.create_index("ix_carrier_status", "carrier", ["status"])
    op.create_index("ix_carrier_name", "carrier", ["name"])

    op.create_table(
        "rate_card",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("carrier_id", sa.Uuid(), nullable=False),
        sa.Column("charge_basis", sa.String(length=32), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("zone", sa.String(length=64), nullable=False),
        sa.Column("bands_json", sa.JSON(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "charge_basis IN ('chargeable_weight', 'actual_weight', 'volume', 'qty')",
            name="ck_rate_card_charge_basis",
        ),
        sa.ForeignKeyConstraint(
            ["carrier_id"], ["carrier.id"], name="fk_rate_card_carrier_id_carrier"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_rate_card"),
    )
    op.create_index("ix_rate_card_carrier_zone", "rate_card", ["carrier_id", "zone"])


def downgrade() -> None:
    op.drop_index("ix_rate_card_carrier_zone", table_name="rate_card")
    op.drop_table("rate_card")

    op.drop_index("ix_carrier_name", table_name="carrier")
    op.drop_index("ix_carrier_status", table_name="carrier")
    op.drop_table("carrier")
