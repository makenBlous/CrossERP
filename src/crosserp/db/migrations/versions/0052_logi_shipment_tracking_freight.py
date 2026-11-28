"""新增 shipment、shipment_line、shipment_charge、tracking_event、freight_check 五张物流表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import FxRate, Money4, UtcDateTime

revision: str = "0052_logi_shipment_tracking_freight"
down_revision: str | Sequence[str] | None = "0051_logi_carrier_ratecard"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "shipment",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("carrier_id", sa.Uuid(), nullable=False),
        sa.Column("origin_warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("destination_warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("eta", sa.Date(), nullable=True),
        sa.Column("last_tracking_at", UtcDateTime(), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('planned', 'in_transit', 'arrived', 'closed')",
            name="ck_shipment_status",
        ),
        sa.ForeignKeyConstraint(
            ["carrier_id"], ["carrier.id"], name="fk_shipment_carrier_id_carrier"
        ),
        sa.ForeignKeyConstraint(
            ["origin_warehouse_id"],
            ["warehouse.id"],
            name="fk_shipment_origin_warehouse_id_warehouse",
        ),
        sa.ForeignKeyConstraint(
            ["destination_warehouse_id"],
            ["warehouse.id"],
            name="fk_shipment_destination_warehouse_id_warehouse",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_shipment"),
    )
    op.create_index("ix_shipment_carrier_id", "shipment", ["carrier_id"])
    op.create_index("ix_shipment_origin_warehouse_id", "shipment", ["origin_warehouse_id"])
    op.create_index(
        "ix_shipment_destination_warehouse_id", "shipment", ["destination_warehouse_id"]
    )
    op.create_index("ix_shipment_status", "shipment", ["status"])
    op.create_index("ix_shipment_eta", "shipment", ["eta"])

    op.create_table(
        "shipment_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("shipment_id", sa.Uuid(), nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("internal_sku", sa.String(length=64), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("move_amount_minor", Money4(), nullable=True),
        sa.ForeignKeyConstraint(
            ["shipment_id"], ["shipment.id"], name="fk_shipment_line_shipment_id_shipment"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_shipment_line"),
    )
    op.create_index("ix_shipment_line_shipment_id", "shipment_line", ["shipment_id"])

    op.create_table(
        "shipment_charge",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("shipment_id", sa.Uuid(), nullable=False),
        sa.Column("charge_type", sa.String(length=32), nullable=False),
        sa.Column("amount_minor", Money4(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("fx_rate", FxRate(), nullable=True),
        sa.Column("base_amount_minor", Money4(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "charge_type IN ('freight', 'duty', 'customs', 'port', 'storage', 'accessory')",
            name="ck_shipment_charge_charge_type",
        ),
        sa.ForeignKeyConstraint(
            ["shipment_id"], ["shipment.id"], name="fk_shipment_charge_shipment_id_shipment"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_shipment_charge"),
    )
    op.create_index("ix_shipment_charge_shipment_id", "shipment_charge", ["shipment_id"])

    op.create_table(
        "tracking_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("shipment_id", sa.Uuid(), nullable=False),
        sa.Column("occurred_at", UtcDateTime(), nullable=False),
        sa.Column("status", sa.String(length=64), nullable=False),
        sa.Column("location", sa.String(length=255), nullable=False),
        sa.Column("tags_json", sa.JSON(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["shipment_id"], ["shipment.id"], name="fk_tracking_event_shipment_id_shipment"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_tracking_event"),
    )
    op.create_index("ix_tracking_event_shipment_id", "tracking_event", ["shipment_id"])
    op.create_index("ix_tracking_event_occurred_at", "tracking_event", ["occurred_at"])

    op.create_table(
        "freight_check",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("shipment_id", sa.Uuid(), nullable=False),
        sa.Column("expected_amount", Money4(), nullable=False),
        sa.Column("expected_currency", sa.String(length=8), nullable=False),
        sa.Column("billed_amount", Money4(), nullable=False),
        sa.Column("billed_currency", sa.String(length=8), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("resolution_note", sa.String(length=2000), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('open', 'matched', 'disputed')",
            name="ck_freight_check_status",
        ),
        sa.ForeignKeyConstraint(
            ["shipment_id"], ["shipment.id"], name="fk_freight_check_shipment_id_shipment"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_freight_check"),
        sa.UniqueConstraint("shipment_id", name="uq_freight_check_shipment_id"),
    )
    op.create_index("ix_freight_check_status", "freight_check", ["status"])


def downgrade() -> None:
    op.drop_index("ix_freight_check_status", table_name="freight_check")
    op.drop_table("freight_check")

    op.drop_index("ix_tracking_event_occurred_at", table_name="tracking_event")
    op.drop_index("ix_tracking_event_shipment_id", table_name="tracking_event")
    op.drop_table("tracking_event")

    op.drop_index("ix_shipment_charge_shipment_id", table_name="shipment_charge")
    op.drop_table("shipment_charge")

    op.drop_index("ix_shipment_line_shipment_id", table_name="shipment_line")
    op.drop_table("shipment_line")

    op.drop_index("ix_shipment_eta", table_name="shipment")
    op.drop_index("ix_shipment_status", table_name="shipment")
    op.drop_index("ix_shipment_destination_warehouse_id", table_name="shipment")
    op.drop_index("ix_shipment_origin_warehouse_id", table_name="shipment")
    op.drop_index("ix_shipment_carrier_id", table_name="shipment")
    op.drop_table("shipment")
