"""新增 rfq、rfq_line、rfq_quote 与 notification 表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0056_proc_rfq_and_notification"
down_revision: str | Sequence[str] | None = "0055_proc_po"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "rfq",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("delivery", sa.String(length=32), nullable=False),
        sa.Column("due_at", sa.Date(), nullable=False),
        sa.Column("supplier_ids_json", sa.JSON(), nullable=False),
        sa.Column("awarded_supplier_id", sa.Uuid(), nullable=True),
        sa.Column("awarded_po_id", sa.Uuid(), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'sent', 'quoted', 'awarded')",
            name="ck_rfq_status",
        ),
        sa.CheckConstraint(
            "delivery IN ('not_applicable', 'not_sent')",
            name="ck_rfq_delivery",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_rfq"),
    )
    op.create_index("ix_rfq_status", "rfq", ["status"])
    op.create_index("ix_rfq_due_at", "rfq", ["due_at"])

    op.create_table(
        "rfq_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("rfq_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=64), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["rfq_id"],
            ["rfq.id"],
            name="fk_rfq_line_rfq_id_rfq",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_rfq_line"),
    )
    op.create_index("ix_rfq_line_rfq_id", "rfq_line", ["rfq_id"])

    op.create_table(
        "rfq_quote",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("rfq_id", sa.Uuid(), nullable=False),
        sa.Column("supplier_id", sa.Uuid(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("lines_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["rfq_id"],
            ["rfq.id"],
            name="fk_rfq_quote_rfq_id_rfq",
        ),
        sa.ForeignKeyConstraint(
            ["supplier_id"],
            ["supplier.id"],
            name="fk_rfq_quote_supplier_id_supplier",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_rfq_quote"),
        sa.UniqueConstraint("rfq_id", "supplier_id", name="uq_rfq_quote_rfq_supplier"),
    )
    op.create_index("ix_rfq_quote_rfq_id", "rfq_quote", ["rfq_id"])

    op.create_table(
        "notification",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("recipient_user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("ref_entity", sa.String(length=64), nullable=True),
        sa.Column("ref_id", sa.String(length=64), nullable=True),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("read_at", UtcDateTime(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('inventory_alert', 'order_exception', 'approval', 'shipment', "
            "'rfq_recorded', 'channel_test', 'replenishment')",
            name="ck_notification_kind",
        ),
        sa.CheckConstraint(
            "status IN ('unread', 'read')",
            name="ck_notification_status",
        ),
        sa.ForeignKeyConstraint(
            ["recipient_user_id"],
            ["app_user.id"],
            name="fk_notification_recipient_user_id_app_user",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_notification"),
    )
    op.create_index(
        "ix_notification_recipient_status_created",
        "notification",
        ["recipient_user_id", "status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_notification_recipient_status_created", table_name="notification")
    op.drop_table("notification")

    op.drop_index("ix_rfq_quote_rfq_id", table_name="rfq_quote")
    op.drop_table("rfq_quote")

    op.drop_index("ix_rfq_line_rfq_id", table_name="rfq_line")
    op.drop_table("rfq_line")

    op.drop_index("ix_rfq_due_at", table_name="rfq")
    op.drop_index("ix_rfq_status", table_name="rfq")
    op.drop_table("rfq")
