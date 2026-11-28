"""Stage 5B 税务、费用报销预算与数字孪生核心表 (134 -> 146 表)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import Money4, UtcDateTime

revision: str = "0062_p3_tax_exp_twin"
down_revision: str | Sequence[str] | None = "0061_p3_gl_fin_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        op.create_table(
            "tax_site_config",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("company_id", sa.Uuid(), nullable=True),
            sa.Column("store_id", sa.Uuid(), nullable=False),
            sa.Column("site", sa.String(length=16), nullable=False),
            sa.Column("liability", sa.String(length=32), nullable=False),
            sa.Column("vat_rate_num", sa.BigInteger(), nullable=False),
            sa.Column("vat_rate_den", sa.BigInteger(), nullable=False),
            sa.Column("cn_export_mode", sa.String(length=16), nullable=False),
            sa.Column("effective_from", sa.Date(), nullable=False),
            sa.Column("approved_by", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.CheckConstraint(
                "liability IN ('marketplace_collects', 'seller_self', 'not_applicable')",
                name="ck_tax_site_config_liability",
            ),
            sa.CheckConstraint(
                "cn_export_mode IN ('exempt', 'refund', 'none')",
                name="ck_tax_site_config_cn_export_mode",
            ),
            sa.CheckConstraint(
                "vat_rate_num >= 0 AND vat_rate_den > 0",
                name="ck_tax_site_config_rate_positive",
            ),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_tax_site_config_store_id_store"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_tax_site_config"),
            sa.UniqueConstraint(
                "store_id",
                "site",
                "effective_from",
                name="uq_tax_site_config_store_site_eff",
            ),
        )
        op.create_index("ix_tax_site_config_store_site", "tax_site_config", ["store_id", "site"])

        op.create_table(
            "vat_memo_line",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("settlement_id", sa.Uuid(), nullable=True),
            sa.Column("store_id", sa.Uuid(), nullable=False),
            sa.Column("site", sa.String(length=16), nullable=False),
            sa.Column("period", sa.String(length=7), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("amount_fc", Money4(), nullable=False),
            sa.Column("amount_cny", Money4(), nullable=False),
            sa.Column("source_row_id", sa.BigInteger(), nullable=True),
            sa.Column("note", sa.String(length=256), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["settlement_id"],
                ["settlement.id"],
                name="fk_vat_memo_line_settlement_id_settlement",
            ),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_vat_memo_line_store_id_store"
            ),
            sa.ForeignKeyConstraint(
                ["source_row_id"], ["raw_row.id"], name="fk_vat_memo_line_source_row_id_raw_row"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_vat_memo_line"),
        )
        op.create_index("ix_vat_memo_line_settlement_id", "vat_memo_line", ["settlement_id"])
        op.create_index(
            "ix_vat_memo_line_store_site_period", "vat_memo_line", ["store_id", "site", "period"]
        )

        op.create_table(
            "vat_return",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("store_id", sa.Uuid(), nullable=True),
            sa.Column("country", sa.String(length=16), nullable=False),
            sa.Column("period", sa.String(length=7), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("amount", Money4(), nullable=False),
            sa.Column("platform_collected", sa.Boolean(), nullable=False),
            sa.Column("accrual_only", sa.Boolean(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("voucher_id", sa.Uuid(), nullable=True),
            sa.Column("submitted_by", sa.Uuid(), nullable=True),
            sa.Column("submitted_at", UtcDateTime(), nullable=True),
            sa.Column("details_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_vat_return_store_id_store"
            ),
            sa.ForeignKeyConstraint(
                ["voucher_id"], ["voucher.id"], name="fk_vat_return_voucher_id_voucher"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_vat_return"),
        )
        op.create_index("ix_vat_return_store_id", "vat_return", ["store_id"])
        op.create_index("ix_vat_return_country_period", "vat_return", ["country", "period"])
        op.create_index("ix_vat_return_status", "vat_return", ["status"])

        op.create_table(
            "export_rebate_case",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("case_no", sa.String(length=64), nullable=True),
            sa.Column("store_id", sa.Uuid(), nullable=True),
            sa.Column("purchase_order_id", sa.Uuid(), nullable=True),
            sa.Column("sales_order_id", sa.Uuid(), nullable=True),
            sa.Column("period", sa.String(length=7), nullable=True),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("rebate_amount", Money4(), nullable=False),
            sa.Column("docs_json", sa.JSON(), nullable=False),
            sa.Column("completeness", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("validation_summary_json", sa.JSON(), nullable=False),
            sa.Column("filed_by", sa.Uuid(), nullable=True),
            sa.Column("filed_at", UtcDateTime(), nullable=True),
            sa.Column("filing_ref", sa.String(length=128), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_export_rebate_case_store_id_store"
            ),
            sa.ForeignKeyConstraint(
                ["purchase_order_id"],
                ["purchase_order.id"],
                name="fk_export_rebate_case_purchase_order_id_purchase_order",
            ),
            sa.ForeignKeyConstraint(
                ["sales_order_id"],
                ["sales_order.id"],
                name="fk_export_rebate_case_sales_order_id_sales_order",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_export_rebate_case"),
        )
        op.create_index("ix_export_rebate_case_store_id", "export_rebate_case", ["store_id"])
        op.create_index("ix_export_rebate_case_status", "export_rebate_case", ["status"])
        op.create_index("ix_export_rebate_case_po_id", "export_rebate_case", ["purchase_order_id"])
        op.create_index("ix_export_rebate_case_so_id", "export_rebate_case", ["sales_order_id"])

        op.create_table(
            "expense_policy",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("code", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("category", sa.String(length=64), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("cap_amount", Money4(), nullable=True),
            sa.Column("rules_json", sa.JSON(), nullable=False),
            sa.Column("active", sa.Boolean(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_expense_policy"),
            sa.UniqueConstraint("code", name="uq_expense_policy_code"),
        )
        op.create_index("ix_expense_policy_category", "expense_policy", ["category"])
        op.create_index("ix_expense_policy_active", "expense_policy", ["active"])

        op.create_table(
            "budget",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("department", sa.String(length=64), nullable=False),
            sa.Column("period", sa.String(length=7), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("amount", Money4(), nullable=False),
            sa.Column("used", Money4(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("adjustments_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_budget"),
            sa.UniqueConstraint("department", "period", name="uq_budget_department_period"),
        )
        op.create_index("ix_budget_department_period", "budget", ["department", "period"])
        op.create_index("ix_budget_status", "budget", ["status"])

        op.create_table(
            "expense_claim",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("claim_no", sa.String(length=64), nullable=True),
            sa.Column("employee_id", sa.Uuid(), nullable=False),
            sa.Column("department", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("total", Money4(), nullable=False),
            sa.Column("lines_json", sa.JSON(), nullable=False),
            sa.Column("attachments_json", sa.JSON(), nullable=False),
            sa.Column("budget_id", sa.Uuid(), nullable=True),
            sa.Column("travel_request_id", sa.Uuid(), nullable=True),
            sa.Column("policy_id", sa.Uuid(), nullable=True),
            sa.Column("voucher_id", sa.Uuid(), nullable=True),
            sa.Column("origin", sa.String(length=16), nullable=False),
            sa.Column("paid_by", sa.Uuid(), nullable=True),
            sa.Column("paid_at", UtcDateTime(), nullable=True),
            sa.Column("payment_account", sa.String(length=64), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["employee_id"], ["app_user.id"], name="fk_expense_claim_employee_id_app_user"
            ),
            sa.ForeignKeyConstraint(
                ["budget_id"], ["budget.id"], name="fk_expense_claim_budget_id_budget"
            ),
            sa.ForeignKeyConstraint(
                ["policy_id"],
                ["expense_policy.id"],
                name="fk_expense_claim_policy_id_expense_policy",
            ),
            sa.ForeignKeyConstraint(
                ["voucher_id"], ["voucher.id"], name="fk_expense_claim_voucher_id_voucher"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_expense_claim"),
        )
        op.create_index("ix_expense_claim_employee_id", "expense_claim", ["employee_id"])
        op.create_index("ix_expense_claim_department", "expense_claim", ["department"])
        op.create_index("ix_expense_claim_status", "expense_claim", ["status"])
        op.create_index("ix_expense_claim_budget_id", "expense_claim", ["budget_id"])

        op.create_table(
            "employee_advance",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("loan_no", sa.String(length=64), nullable=True),
            sa.Column("employee_id", sa.Uuid(), nullable=False),
            sa.Column("department", sa.String(length=64), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("amount", Money4(), nullable=False),
            sa.Column("outstanding", Money4(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("reason", sa.String(length=512), nullable=False),
            sa.Column("voucher_id", sa.Uuid(), nullable=True),
            sa.Column("offset_claim_id", sa.Uuid(), nullable=True),
            sa.Column("paid_by", sa.Uuid(), nullable=True),
            sa.Column("paid_at", UtcDateTime(), nullable=True),
            sa.Column("repayments_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["employee_id"], ["app_user.id"], name="fk_employee_advance_employee_id_app_user"
            ),
            sa.ForeignKeyConstraint(
                ["voucher_id"], ["voucher.id"], name="fk_employee_advance_voucher_id_voucher"
            ),
            sa.ForeignKeyConstraint(
                ["offset_claim_id"],
                ["expense_claim.id"],
                name="fk_employee_advance_offset_claim_id_expense_claim",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_employee_advance"),
        )
        op.create_index("ix_employee_advance_employee_id", "employee_advance", ["employee_id"])
        op.create_index("ix_employee_advance_department", "employee_advance", ["department"])
        op.create_index("ix_employee_advance_status", "employee_advance", ["status"])

        op.create_table(
            "travel_request",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("trip_no", sa.String(length=64), nullable=True),
            sa.Column("employee_id", sa.Uuid(), nullable=False),
            sa.Column("department", sa.String(length=64), nullable=False),
            sa.Column("destination", sa.String(length=128), nullable=False),
            sa.Column("purpose", sa.String(length=512), nullable=False),
            sa.Column("start_date", sa.Date(), nullable=True),
            sa.Column("end_date", sa.Date(), nullable=True),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("budget", Money4(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("matched_claim_id", sa.Uuid(), nullable=True),
            sa.Column("suggestions_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["employee_id"], ["app_user.id"], name="fk_travel_request_employee_id_app_user"
            ),
            sa.ForeignKeyConstraint(
                ["matched_claim_id"],
                ["expense_claim.id"],
                name="fk_travel_request_matched_claim_id_expense_claim",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_travel_request"),
        )
        op.create_index("ix_travel_request_employee_id", "travel_request", ["employee_id"])
        op.create_index("ix_travel_request_department", "travel_request", ["department"])
        op.create_index("ix_travel_request_status", "travel_request", ["status"])
        op.create_index(
            "ix_travel_request_matched_claim_id", "travel_request", ["matched_claim_id"]
        )

        op.create_table(
            "twin_snapshot",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("as_of", UtcDateTime(), nullable=False),
            sa.Column("kind", sa.String(length=24), nullable=False),
            sa.Column("hash", sa.String(length=64), nullable=False),
            sa.Column("scope_json", sa.JSON(), nullable=False),
            sa.Column("state_json", sa.JSON(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.CheckConstraint(
                "kind IN ('daily', 'period_close', 'event', 'manual')",
                name="ck_twin_snapshot_kind",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_twin_snapshot"),
        )
        op.create_index("ix_twin_snapshot_kind", "twin_snapshot", ["kind"])
        op.create_index("ix_twin_snapshot_as_of", "twin_snapshot", ["as_of"])

        op.create_table(
            "twin_drift",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("handler", sa.String(length=24), nullable=False),
            sa.Column("agent_attempts", sa.Integer(), nullable=False),
            sa.Column("assignee_user_id", sa.Uuid(), nullable=True),
            sa.Column("money_impact", sa.Boolean(), nullable=False),
            sa.Column("entity_type", sa.String(length=64), nullable=False),
            sa.Column("entity_id", sa.Uuid(), nullable=False),
            sa.Column("store_id", sa.Uuid(), nullable=True),
            sa.Column("warehouse_id", sa.Uuid(), nullable=True),
            sa.Column("field", sa.String(length=64), nullable=False),
            sa.Column("system_value_json", sa.JSON(), nullable=True),
            sa.Column("external_value_json", sa.JSON(), nullable=True),
            sa.Column("external_source", sa.String(length=128), nullable=False),
            sa.Column("detected_at", UtcDateTime(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("correction_ref", sa.String(length=128), nullable=True),
            sa.Column("resolution_note", sa.String(length=2000), nullable=True),
            sa.Column("escalation_json", sa.JSON(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["assignee_user_id"],
                ["app_user.id"],
                name="fk_twin_drift_assignee_user_id_app_user",
            ),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_twin_drift_store_id_store"
            ),
            sa.ForeignKeyConstraint(
                ["warehouse_id"], ["warehouse.id"], name="fk_twin_drift_warehouse_id_warehouse"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_twin_drift"),
        )
        op.create_index("ix_twin_drift_entity", "twin_drift", ["entity_type", "entity_id"])
        op.create_index("ix_twin_drift_status", "twin_drift", ["status"])
        op.create_index("ix_twin_drift_detected_at", "twin_drift", ["detected_at"])

        op.create_table(
            "twin_scenario",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("base_snapshot_id", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("assumptions_json", sa.JSON(), nullable=False),
            sa.Column("simulated_actions_json", sa.JSON(), nullable=False),
            sa.Column("results_json", sa.JSON(), nullable=False),
            sa.Column("promoted_refs_json", sa.JSON(), nullable=False),
            sa.Column("owner_id", sa.Uuid(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.CheckConstraint(
                "status IN ('draft', 'simulated', 'promoted', 'archived')",
                name="ck_twin_scenario_status",
            ),
            sa.ForeignKeyConstraint(
                ["base_snapshot_id"],
                ["twin_snapshot.id"],
                name="fk_twin_scenario_base_snapshot_id_twin_snapshot",
            ),
            sa.ForeignKeyConstraint(
                ["owner_id"], ["app_user.id"], name="fk_twin_scenario_owner_id_app_user"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_twin_scenario"),
        )
        op.create_index("ix_twin_scenario_owner_id", "twin_scenario", ["owner_id"])
        op.create_index("ix_twin_scenario_status", "twin_scenario", ["status"])
        op.create_index("ix_twin_scenario_base_snapshot_id", "twin_scenario", ["base_snapshot_id"])
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))


def downgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        op.drop_index("ix_twin_scenario_base_snapshot_id", table_name="twin_scenario")
        op.drop_index("ix_twin_scenario_status", table_name="twin_scenario")
        op.drop_index("ix_twin_scenario_owner_id", table_name="twin_scenario")
        op.drop_table("twin_scenario")

        op.drop_index("ix_twin_drift_detected_at", table_name="twin_drift")
        op.drop_index("ix_twin_drift_status", table_name="twin_drift")
        op.drop_index("ix_twin_drift_entity", table_name="twin_drift")
        op.drop_table("twin_drift")

        op.drop_index("ix_twin_snapshot_as_of", table_name="twin_snapshot")
        op.drop_index("ix_twin_snapshot_kind", table_name="twin_snapshot")
        op.drop_table("twin_snapshot")

        op.drop_index("ix_travel_request_matched_claim_id", table_name="travel_request")
        op.drop_index("ix_travel_request_status", table_name="travel_request")
        op.drop_index("ix_travel_request_department", table_name="travel_request")
        op.drop_index("ix_travel_request_employee_id", table_name="travel_request")
        op.drop_table("travel_request")

        op.drop_index("ix_employee_advance_status", table_name="employee_advance")
        op.drop_index("ix_employee_advance_department", table_name="employee_advance")
        op.drop_index("ix_employee_advance_employee_id", table_name="employee_advance")
        op.drop_table("employee_advance")

        op.drop_index("ix_expense_claim_budget_id", table_name="expense_claim")
        op.drop_index("ix_expense_claim_status", table_name="expense_claim")
        op.drop_index("ix_expense_claim_department", table_name="expense_claim")
        op.drop_index("ix_expense_claim_employee_id", table_name="expense_claim")
        op.drop_table("expense_claim")

        op.drop_index("ix_budget_status", table_name="budget")
        op.drop_index("ix_budget_department_period", table_name="budget")
        op.drop_table("budget")

        op.drop_index("ix_expense_policy_active", table_name="expense_policy")
        op.drop_index("ix_expense_policy_category", table_name="expense_policy")
        op.drop_table("expense_policy")

        op.drop_index("ix_export_rebate_case_so_id", table_name="export_rebate_case")
        op.drop_index("ix_export_rebate_case_po_id", table_name="export_rebate_case")
        op.drop_index("ix_export_rebate_case_status", table_name="export_rebate_case")
        op.drop_index("ix_export_rebate_case_store_id", table_name="export_rebate_case")
        op.drop_table("export_rebate_case")

        op.drop_index("ix_vat_return_status", table_name="vat_return")
        op.drop_index("ix_vat_return_country_period", table_name="vat_return")
        op.drop_index("ix_vat_return_store_id", table_name="vat_return")
        op.drop_table("vat_return")

        op.drop_index("ix_vat_memo_line_store_site_period", table_name="vat_memo_line")
        op.drop_index("ix_vat_memo_line_settlement_id", table_name="vat_memo_line")
        op.drop_table("vat_memo_line")

        op.drop_index("ix_tax_site_config_store_site", table_name="tax_site_config")
        op.drop_table("tax_site_config")
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))
