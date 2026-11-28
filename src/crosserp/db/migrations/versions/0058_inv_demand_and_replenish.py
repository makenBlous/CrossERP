"""新增需求因子、补货计划与补货计划行 3 张表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0058_inv_demand_and_replenish"
down_revision: str | Sequence[str] | None = "0057_proc_receipt_return_score_statement"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "demand_factor",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.String(length=80), nullable=False),
        sa.Column("scope_kind", sa.String(length=16), nullable=False),
        sa.Column("scope_target", sa.String(length=64), nullable=False),
        sa.Column("multiplier", sa.String(length=32), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("proposed_by", sa.Uuid(), nullable=False),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("approved_at", UtcDateTime(), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "scope_kind IN ('sku', 'warehouse', 'store')",
            name="ck_demand_factor_scope_kind",
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'approved')",
            name="ck_demand_factor_status",
        ),
        sa.ForeignKeyConstraint(
            ["proposed_by"],
            ["app_user.id"],
            name="fk_demand_factor_proposed_by_app_user",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by"],
            ["app_user.id"],
            name="fk_demand_factor_approved_by_app_user",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_demand_factor"),
    )
    op.create_index("ix_demand_factor_status", "demand_factor", ["status"])
    op.create_index("ix_demand_factor_scope", "demand_factor", ["scope_kind", "scope_target"])
    op.create_index("ix_demand_factor_valid", "demand_factor", ["valid_from", "valid_to"])

    op.create_table(
        "replenishment_plan",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("horizon_days", sa.Integer(), nullable=False),
        sa.Column("warehouse_ids_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('running', 'ready', 'superseded')",
            name="ck_replenishment_plan_status",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job.id"],
            name="fk_replenishment_plan_job_id_job",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["app_user.id"],
            name="fk_replenishment_plan_created_by_app_user",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_replenishment_plan"),
    )
    op.create_index("ix_replenishment_plan_status", "replenishment_plan", ["status"])
    op.create_index("ix_replenishment_plan_created_at", "replenishment_plan", ["created_at"])
    op.create_index("ix_replenishment_plan_input_hash", "replenishment_plan", ["input_hash"])

    op.create_table(
        "replenishment_plan_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("internal_sku", sa.String(length=64), nullable=False),
        sa.Column("daily_scaled", sa.Integer(), nullable=False),
        sa.Column("safety_days", sa.Integer(), nullable=False),
        sa.Column("lead_time_days", sa.Integer(), nullable=False),
        sa.Column("available", sa.Integer(), nullable=False),
        sa.Column("in_transit_qty", sa.Integer(), nullable=False),
        sa.Column("open_po_qty", sa.Integer(), nullable=False),
        sa.Column("safety_stock", sa.Integer(), nullable=False),
        sa.Column("demand_factor_id", sa.Uuid(), nullable=True),
        sa.Column("multiplier", sa.String(length=32), nullable=False),
        sa.Column("suggested_qty", sa.Integer(), nullable=False),
        sa.Column("rounded_qty", sa.Integer(), nullable=False),
        sa.Column("frozen", sa.Boolean(), nullable=False),
        sa.Column("converted_po_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["replenishment_plan.id"],
            name="fk_replenishment_plan_line_plan_id_replenishment_plan",
        ),
        sa.ForeignKeyConstraint(
            ["warehouse_id"],
            ["warehouse.id"],
            name="fk_replenishment_plan_line_warehouse_id_warehouse",
        ),
        sa.ForeignKeyConstraint(
            ["demand_factor_id"],
            ["demand_factor.id"],
            name="fk_replenishment_plan_line_demand_factor_id_demand_factor",
        ),
        sa.ForeignKeyConstraint(
            ["converted_po_id"],
            ["purchase_order.id"],
            name="fk_replenishment_plan_line_converted_po_id_purchase_order",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_replenishment_plan_line"),
        sa.UniqueConstraint(
            "plan_id",
            "warehouse_id",
            "internal_sku",
            name="uq_replenishment_plan_line_plan_wh_sku",
        ),
    )
    op.create_index("ix_replenishment_plan_line_plan_id", "replenishment_plan_line", ["plan_id"])
    op.create_index(
        "ix_replenishment_plan_line_warehouse_id", "replenishment_plan_line", ["warehouse_id"]
    )
    op.create_index(
        "ix_replenishment_plan_line_internal_sku", "replenishment_plan_line", ["internal_sku"]
    )


def downgrade() -> None:
    op.drop_index("ix_replenishment_plan_line_internal_sku", table_name="replenishment_plan_line")
    op.drop_index("ix_replenishment_plan_line_warehouse_id", table_name="replenishment_plan_line")
    op.drop_index("ix_replenishment_plan_line_plan_id", table_name="replenishment_plan_line")
    op.drop_table("replenishment_plan_line")

    op.drop_index("ix_replenishment_plan_input_hash", table_name="replenishment_plan")
    op.drop_index("ix_replenishment_plan_created_at", table_name="replenishment_plan")
    op.drop_index("ix_replenishment_plan_status", table_name="replenishment_plan")
    op.drop_table("replenishment_plan")

    op.drop_index("ix_demand_factor_valid", table_name="demand_factor")
    op.drop_index("ix_demand_factor_scope", table_name="demand_factor")
    op.drop_index("ix_demand_factor_status", table_name="demand_factor")
    op.drop_table("demand_factor")
