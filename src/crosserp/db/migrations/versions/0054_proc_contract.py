"""新增 purchase_contract 采购合同表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0054_proc_contract"
down_revision: str | Sequence[str] | None = "0053_proc_supplier"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "purchase_contract",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("supplier_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'active', 'expired')",
            name="ck_purchase_contract_status",
        ),
        sa.ForeignKeyConstraint(
            ["supplier_id"],
            ["supplier.id"],
            name="fk_purchase_contract_supplier_id_supplier",
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["file_object.id"],
            name="fk_purchase_contract_file_id_file_object",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_purchase_contract"),
    )
    op.create_index("ix_purchase_contract_supplier_id", "purchase_contract", ["supplier_id"])
    op.create_index("ix_purchase_contract_status", "purchase_contract", ["status"])
    op.create_index("ix_purchase_contract_valid_to", "purchase_contract", ["valid_to"])


def downgrade() -> None:
    op.drop_index("ix_purchase_contract_valid_to", table_name="purchase_contract")
    op.drop_index("ix_purchase_contract_status", table_name="purchase_contract")
    op.drop_index("ix_purchase_contract_supplier_id", table_name="purchase_contract")
    op.drop_table("purchase_contract")
