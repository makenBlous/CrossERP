"""Stage 10 人事薪资、CRM、行政、广告与 IM 审批核心表 (174 -> 201 表)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import FxRate, Money4, UtcDateTime

revision: str = "0065_p5_hr_office_crm_ads_im"
down_revision: str | Sequence[str] | None = "0064_p4_kb_integrations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        op.create_table(
            "hr_department",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("code", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("parent_id", sa.Uuid(), nullable=True),
            sa.Column("head_user_id", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_hr_department"),
            sa.UniqueConstraint("code", name="uq_hr_department_code"),
        )
        op.create_index("ix_hr_department_parent_id", "hr_department", ["parent_id"])
        op.create_index("ix_hr_department_status", "hr_department", ["status"])

        op.create_table(
            "hr_employee",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("employee_no", sa.String(length=64), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=True),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("department_id", sa.Uuid(), nullable=True),
            sa.Column("department_code", sa.String(length=64), nullable=False),
            sa.Column("position", sa.String(length=128), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("manager_user_id", sa.Uuid(), nullable=True),
            sa.Column("employment_status", sa.String(length=24), nullable=False),
            sa.Column("hire_date", sa.Date(), nullable=True),
            sa.Column("offboard_date", sa.Date(), nullable=True),
            sa.Column("base_salary_amount", Money4(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("id_number", sa.String(length=128), nullable=False),
            sa.Column("bank_account", sa.String(length=128), nullable=False),
            sa.Column("leave_balance_days", sa.Integer(), nullable=False),
            sa.Column("contract_meta_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["department_id"],
                ["hr_department.id"],
                name="fk_hr_employee_department_id_hr_department",
            ),
            sa.ForeignKeyConstraint(
                ["user_id"], ["app_user.id"], name="fk_hr_employee_user_id_app_user"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_hr_employee"),
            sa.UniqueConstraint("employee_no", name="uq_hr_employee_employee_no"),
        )
        op.create_index("ix_hr_employee_user_id", "hr_employee", ["user_id"])
        op.create_index("ix_hr_employee_department_id", "hr_employee", ["department_id"])
        op.create_index("ix_hr_employee_department_code", "hr_employee", ["department_code"])
        op.create_index("ix_hr_employee_status", "hr_employee", ["employment_status"])

        op.create_table(
            "hr_attendance_record",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("employee_id", sa.Uuid(), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=True),
            sa.Column("department_code", sa.String(length=64), nullable=False),
            sa.Column("work_date", sa.Date(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("check_in_at", UtcDateTime(), nullable=True),
            sa.Column("check_out_at", UtcDateTime(), nullable=True),
            sa.Column("late_minutes", sa.Integer(), nullable=False),
            sa.Column("overtime_minutes", sa.Integer(), nullable=False),
            sa.Column("import_batch_id", sa.Uuid(), nullable=True),
            sa.Column("source_file", sa.String(length=255), nullable=True),
            sa.Column("row_no", sa.Integer(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["employee_id"],
                ["hr_employee.id"],
                name="fk_hr_attendance_record_employee_id_hr_employee",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_hr_attendance_record"),
            sa.UniqueConstraint("employee_id", "work_date", name="uq_hr_attendance_emp_date"),
        )
        op.create_index("ix_hr_attendance_user_id", "hr_attendance_record", ["user_id"])
        op.create_index(
            "ix_hr_attendance_dept_date",
            "hr_attendance_record",
            ["department_code", "work_date"],
        )

        op.create_table(
            "hr_leave_request",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("employee_id", sa.Uuid(), nullable=False),
            sa.Column("employee_user_id", sa.Uuid(), nullable=True),
            sa.Column("department_code", sa.String(length=64), nullable=False),
            sa.Column("leave_type", sa.String(length=32), nullable=False),
            sa.Column("start_date", sa.Date(), nullable=False),
            sa.Column("end_date", sa.Date(), nullable=False),
            sa.Column("leave_days", sa.Integer(), nullable=False),
            sa.Column("reason", sa.String(length=512), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("approval_id", sa.Uuid(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["employee_id"],
                ["hr_employee.id"],
                name="fk_hr_leave_request_employee_id_hr_employee",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_hr_leave_request"),
        )
        op.create_index("ix_hr_leave_request_employee_id", "hr_leave_request", ["employee_id"])
        op.create_index("ix_hr_leave_request_user_id", "hr_leave_request", ["employee_user_id"])
        op.create_index("ix_hr_leave_request_dept", "hr_leave_request", ["department_code"])
        op.create_index("ix_hr_leave_request_status", "hr_leave_request", ["status"])

        op.create_table(
            "hr_payroll_rule",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("city", sa.String(length=64), nullable=False),
            sa.Column("rule_version", sa.Integer(), nullable=False),
            sa.Column("effective_from", sa.Date(), nullable=False),
            sa.Column("pension_rate", FxRate(), nullable=False),
            sa.Column("medical_rate", FxRate(), nullable=False),
            sa.Column("unemployment_rate", FxRate(), nullable=False),
            sa.Column("housing_fund_rate", FxRate(), nullable=False),
            sa.Column("base_min_amount", Money4(), nullable=False),
            sa.Column("base_max_amount", Money4(), nullable=False),
            sa.Column("tax_threshold_amount", Money4(), nullable=False),
            sa.Column("verified", sa.Boolean(), nullable=False),
            sa.Column("verified_by", sa.Uuid(), nullable=True),
            sa.Column("verified_at", UtcDateTime(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_hr_payroll_rule"),
        )
        op.create_index("ix_hr_payroll_rule_city_status", "hr_payroll_rule", ["city", "status"])

        op.create_table(
            "hr_tax_deduction",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("employee_id", sa.Uuid(), nullable=False),
            sa.Column("employee_user_id", sa.Uuid(), nullable=True),
            sa.Column("department_code", sa.String(length=64), nullable=False),
            sa.Column("category", sa.String(length=64), nullable=False),
            sa.Column("monthly_amount", Money4(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("effective_from", sa.Date(), nullable=False),
            sa.Column("effective_to", sa.Date(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["employee_id"],
                ["hr_employee.id"],
                name="fk_hr_tax_deduction_employee_id_hr_employee",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_hr_tax_deduction"),
        )
        op.create_index("ix_hr_tax_deduction_employee_id", "hr_tax_deduction", ["employee_id"])
        op.create_index("ix_hr_tax_deduction_user_id", "hr_tax_deduction", ["employee_user_id"])

        op.create_table(
            "hr_payroll_run",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("period", sa.String(length=7), nullable=False),
            sa.Column("rule_id", sa.Uuid(), nullable=False),
            sa.Column("rule_version", sa.Integer(), nullable=False),
            sa.Column("input_hash", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("employee_count", sa.Integer(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("gross_amount", Money4(), nullable=False),
            sa.Column("net_amount", Money4(), nullable=False),
            sa.Column("tax_amount", Money4(), nullable=False),
            sa.Column("review_reason", sa.String(length=512), nullable=True),
            sa.Column("reviewed_by", sa.Uuid(), nullable=True),
            sa.Column("reviewed_at", UtcDateTime(), nullable=True),
            sa.Column("submitted_by", sa.Uuid(), nullable=True),
            sa.Column("submitted_at", UtcDateTime(), nullable=True),
            sa.Column("approval_id", sa.Uuid(), nullable=True),
            sa.Column("voucher_id", sa.Uuid(), nullable=True),
            sa.Column("published_by", sa.Uuid(), nullable=True),
            sa.Column("published_at", UtcDateTime(), nullable=True),
            sa.Column("adjustments_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["rule_id"],
                ["hr_payroll_rule.id"],
                name="fk_hr_payroll_run_rule_id_hr_payroll_rule",
            ),
            sa.ForeignKeyConstraint(
                ["voucher_id"], ["voucher.id"], name="fk_hr_payroll_run_voucher_id_voucher"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_hr_payroll_run"),
        )
        op.create_index("ix_hr_payroll_run_period", "hr_payroll_run", ["period"])
        op.create_index("ix_hr_payroll_run_status", "hr_payroll_run", ["status"])

        op.create_table(
            "hr_payslip",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("payroll_run_id", sa.Uuid(), nullable=False),
            sa.Column("employee_id", sa.Uuid(), nullable=False),
            sa.Column("employee_user_id", sa.Uuid(), nullable=True),
            sa.Column("department_code", sa.String(length=64), nullable=False),
            sa.Column("period", sa.String(length=7), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("gross_amount", Money4(), nullable=False),
            sa.Column("social_personal_amount", Money4(), nullable=False),
            sa.Column("housing_fund_personal_amount", Money4(), nullable=False),
            sa.Column("taxable_cumulative_amount", Money4(), nullable=False),
            sa.Column("tax_amount", Money4(), nullable=False),
            sa.Column("net_amount", Money4(), nullable=False),
            sa.Column("rule_version", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("adjustment_reason", sa.String(length=512), nullable=True),
            sa.Column("published_at", UtcDateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["employee_id"], ["hr_employee.id"], name="fk_hr_payslip_employee_id_hr_employee"
            ),
            sa.ForeignKeyConstraint(
                ["payroll_run_id"],
                ["hr_payroll_run.id"],
                name="fk_hr_payslip_payroll_run_id_hr_payroll_run",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_hr_payslip"),
            sa.UniqueConstraint("payroll_run_id", "employee_id", name="uq_hr_payslip_run_emp"),
        )
        op.create_index("ix_hr_payslip_user_id", "hr_payslip", ["employee_user_id"])
        op.create_index("ix_hr_payslip_period", "hr_payslip", ["period"])

        op.create_table(
            "crm_customer",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("kind", sa.String(length=32), nullable=False),
            sa.Column("country", sa.String(length=32), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("owner_user_id", sa.Uuid(), nullable=True),
            sa.Column("website", sa.String(length=255), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("phone", sa.String(length=64), nullable=False),
            sa.Column("note", sa.String(length=512), nullable=False),
            sa.Column("tags_json", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_crm_customer"),
        )
        op.create_index("ix_crm_customer_status", "crm_customer", ["status"])
        op.create_index("ix_crm_customer_owner", "crm_customer", ["owner_user_id"])

        op.create_table(
            "crm_contact",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("customer_id", sa.Uuid(), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("title", sa.String(length=128), nullable=False),
            sa.Column("phone", sa.String(length=64), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("is_primary", sa.Boolean(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["customer_id"],
                ["crm_customer.id"],
                name="fk_crm_contact_customer_id_crm_customer",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_crm_contact"),
        )
        op.create_index("ix_crm_contact_customer_id", "crm_contact", ["customer_id"])

        op.create_table(
            "crm_lead",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("company", sa.String(length=128), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("phone", sa.String(length=64), nullable=False),
            sa.Column("source", sa.String(length=64), nullable=False),
            sa.Column("owner_user_id", sa.Uuid(), nullable=True),
            sa.Column("stage", sa.String(length=24), nullable=False),
            sa.Column("customer_id", sa.Uuid(), nullable=True),
            sa.Column("contact_id", sa.Uuid(), nullable=True),
            sa.Column("opportunity_id", sa.Uuid(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["contact_id"], ["crm_contact.id"], name="fk_crm_lead_contact_id_crm_contact"
            ),
            sa.ForeignKeyConstraint(
                ["customer_id"], ["crm_customer.id"], name="fk_crm_lead_customer_id_crm_customer"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_crm_lead"),
        )
        op.create_index("ix_crm_lead_stage", "crm_lead", ["stage"])
        op.create_index("ix_crm_lead_owner", "crm_lead", ["owner_user_id"])

        op.create_table(
            "crm_opportunity",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("customer_id", sa.Uuid(), nullable=False),
            sa.Column("lead_id", sa.Uuid(), nullable=True),
            sa.Column("store_id", sa.Uuid(), nullable=True),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("expected_amount", Money4(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("internal_sku", sa.String(length=64), nullable=True),
            sa.Column("qty", sa.Integer(), nullable=False),
            sa.Column("stage", sa.String(length=24), nullable=False),
            sa.Column("lose_reason", sa.String(length=512), nullable=True),
            sa.Column("sales_order_id", sa.Uuid(), nullable=True),
            sa.Column("owner_user_id", sa.Uuid(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["customer_id"],
                ["crm_customer.id"],
                name="fk_crm_opportunity_customer_id_crm_customer",
            ),
            sa.ForeignKeyConstraint(
                ["sales_order_id"],
                ["sales_order.id"],
                name="fk_crm_opportunity_sales_order_id_sales_order",
            ),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_crm_opportunity_store_id_store"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_crm_opportunity"),
        )
        op.create_index("ix_crm_opportunity_customer_id", "crm_opportunity", ["customer_id"])
        op.create_index("ix_crm_opportunity_store_id", "crm_opportunity", ["store_id"])
        op.create_index("ix_crm_opportunity_stage", "crm_opportunity", ["stage"])
        op.create_index("ix_crm_opportunity_sales_order_id", "crm_opportunity", ["sales_order_id"])

        op.create_table(
            "crm_activity",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("customer_id", sa.Uuid(), nullable=True),
            sa.Column("lead_id", sa.Uuid(), nullable=True),
            sa.Column("opportunity_id", sa.Uuid(), nullable=True),
            sa.Column("kind", sa.String(length=32), nullable=False),
            sa.Column("subject", sa.String(length=255), nullable=False),
            sa.Column("scheduled_at", UtcDateTime(), nullable=False),
            sa.Column("owner_user_id", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("note", sa.String(length=512), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["customer_id"],
                ["crm_customer.id"],
                name="fk_crm_activity_customer_id_crm_customer",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_crm_activity"),
        )
        op.create_index("ix_crm_activity_customer_id", "crm_activity", ["customer_id"])
        op.create_index("ix_crm_activity_scheduled_at", "crm_activity", ["scheduled_at"])

        op.create_table(
            "crm_ticket",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("customer_id", sa.Uuid(), nullable=True),
            sa.Column("sales_order_id", sa.Uuid(), nullable=True),
            sa.Column("subject", sa.String(length=255), nullable=False),
            sa.Column("category", sa.String(length=64), nullable=False),
            sa.Column("priority", sa.String(length=16), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("replies_json", sa.JSON(), nullable=False),
            sa.Column("assignee_user_id", sa.Uuid(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["customer_id"],
                ["crm_customer.id"],
                name="fk_crm_ticket_customer_id_crm_customer",
            ),
            sa.ForeignKeyConstraint(
                ["sales_order_id"],
                ["sales_order.id"],
                name="fk_crm_ticket_sales_order_id_sales_order",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_crm_ticket"),
        )
        op.create_index("ix_crm_ticket_customer_id", "crm_ticket", ["customer_id"])
        op.create_index("ix_crm_ticket_status", "crm_ticket", ["status"])

        op.create_table(
            "crm_customer_review",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("store_id", sa.Uuid(), nullable=True),
            sa.Column("listing_id", sa.Uuid(), nullable=True),
            sa.Column("internal_sku", sa.String(length=64), nullable=True),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("author", sa.String(length=128), nullable=False),
            sa.Column("rating", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("content", sa.String(length=1000), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("reviewed_at", UtcDateTime(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["listing_id"],
                ["listing.id"],
                name="fk_crm_customer_review_listing_id_listing",
            ),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_crm_customer_review_store_id_store"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_crm_customer_review"),
        )
        op.create_index("ix_crm_customer_review_store_id", "crm_customer_review", ["store_id"])
        op.create_index("ix_crm_customer_review_listing_id", "crm_customer_review", ["listing_id"])

        op.create_table(
            "office_contract",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("contract_no", sa.String(length=64), nullable=True),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("counterparty", sa.String(length=128), nullable=False),
            sa.Column("effective_from", sa.Date(), nullable=True),
            sa.Column("expires_at", sa.Date(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("contract_amount", Money4(), nullable=False),
            sa.Column("owner_employee_id", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("note", sa.String(length=512), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_office_contract"),
        )
        op.create_index("ix_office_contract_status", "office_contract", ["status"])
        op.create_index("ix_office_contract_expires_at", "office_contract", ["expires_at"])

        op.create_table(
            "office_asset",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("asset_code", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("category", sa.String(length=64), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("purchase_amount", Money4(), nullable=False),
            sa.Column("salvage_amount", Money4(), nullable=False),
            sa.Column("accumulated_depreciation_amount", Money4(), nullable=False),
            sa.Column("monthly_depreciation_amount", Money4(), nullable=False),
            sa.Column("useful_life_months", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("holder_employee_id", sa.Uuid(), nullable=True),
            sa.Column("checked_out_at", UtcDateTime(), nullable=True),
            sa.Column("dispose_voucher_id", sa.Uuid(), nullable=True),
            sa.Column("approval_id", sa.Uuid(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["dispose_voucher_id"],
                ["voucher.id"],
                name="fk_office_asset_dispose_voucher_id_voucher",
            ),
            sa.ForeignKeyConstraint(
                ["holder_employee_id"],
                ["hr_employee.id"],
                name="fk_office_asset_holder_employee_id_hr_employee",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_office_asset"),
            sa.UniqueConstraint("asset_code", name="uq_office_asset_asset_code"),
        )
        op.create_index("ix_office_asset_status", "office_asset", ["status"])
        op.create_index("ix_office_asset_holder", "office_asset", ["holder_employee_id"])

        op.create_table(
            "office_depreciation_run",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("period", sa.String(length=7), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("asset_count", sa.Integer(), nullable=False),
            sa.Column("depreciation_amount", Money4(), nullable=False),
            sa.Column("voucher_id", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("details_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["voucher_id"],
                ["voucher.id"],
                name="fk_office_depreciation_run_voucher_id_voucher",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_office_depreciation_run"),
        )
        op.create_index("ix_office_depreciation_run_period", "office_depreciation_run", ["period"])

        op.create_table(
            "office_announcement",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("audience", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("published_by", sa.Uuid(), nullable=True),
            sa.Column("published_at", UtcDateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_office_announcement"),
        )
        op.create_index("ix_office_announcement_status", "office_announcement", ["status"])

        op.create_table(
            "office_supply",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("code", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("unit", sa.String(length=24), nullable=False),
            sa.Column("on_hand_qty", sa.Integer(), nullable=False),
            sa.Column("safety_qty", sa.Integer(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_office_supply"),
            sa.UniqueConstraint("code", name="uq_office_supply_code"),
        )

        op.create_table(
            "office_supply_request",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("supply_id", sa.Uuid(), nullable=False),
            sa.Column("requester_user_id", sa.Uuid(), nullable=False),
            sa.Column("requested_qty", sa.Integer(), nullable=False),
            sa.Column("reason", sa.String(length=512), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["requester_user_id"],
                ["app_user.id"],
                name="fk_office_supply_request_requester_user_id_app_user",
            ),
            sa.ForeignKeyConstraint(
                ["supply_id"],
                ["office_supply.id"],
                name="fk_office_supply_request_supply_id_office_supply",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_office_supply_request"),
        )
        op.create_index(
            "ix_office_supply_request_supply_id", "office_supply_request", ["supply_id"]
        )
        op.create_index(
            "ix_office_supply_request_requester", "office_supply_request", ["requester_user_id"]
        )
        op.create_index("ix_office_supply_request_status", "office_supply_request", ["status"])

        op.create_table(
            "ad_campaign",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("store_id", sa.Uuid(), nullable=False),
            sa.Column("campaign_code", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("platform", sa.String(length=32), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("spend_amount", Money4(), nullable=False),
            sa.Column("sales_revenue_amount", Money4(), nullable=False),
            sa.Column("impressions", sa.BigInteger(), nullable=False),
            sa.Column("clicks", sa.BigInteger(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_ad_campaign_store_id_store"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_ad_campaign"),
            sa.UniqueConstraint("store_id", "campaign_code", name="uq_ad_campaign_store_code"),
        )
        op.create_index("ix_ad_campaign_store_id", "ad_campaign", ["store_id"])
        op.create_index("ix_ad_campaign_status", "ad_campaign", ["status"])

        op.create_table(
            "ad_spend_daily",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("campaign_id", sa.Uuid(), nullable=False),
            sa.Column("store_id", sa.Uuid(), nullable=False),
            sa.Column("import_batch_id", sa.Uuid(), nullable=True),
            sa.Column("spend_date", sa.Date(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("spend_amount", Money4(), nullable=False),
            sa.Column("sales_revenue_amount", Money4(), nullable=False),
            sa.Column("impressions", sa.BigInteger(), nullable=False),
            sa.Column("clicks", sa.BigInteger(), nullable=False),
            sa.Column("source_file", sa.String(length=255), nullable=True),
            sa.Column("row_no", sa.Integer(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["campaign_id"],
                ["ad_campaign.id"],
                name="fk_ad_spend_daily_campaign_id_ad_campaign",
            ),
            sa.ForeignKeyConstraint(
                ["import_batch_id"],
                ["import_batch.id"],
                name="fk_ad_spend_daily_import_batch_id_import_batch",
            ),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_ad_spend_daily_store_id_store"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_ad_spend_daily"),
        )
        op.create_index(
            "ix_ad_spend_daily_campaign_date", "ad_spend_daily", ["campaign_id", "spend_date"]
        )
        op.create_index("ix_ad_spend_daily_store_id", "ad_spend_daily", ["store_id"])
        op.create_index("ix_ad_spend_daily_batch_id", "ad_spend_daily", ["import_batch_id"])

        op.create_table(
            "ad_allocation",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("campaign_id", sa.Uuid(), nullable=False),
            sa.Column("store_id", sa.Uuid(), nullable=False),
            sa.Column("period", sa.String(length=7), nullable=False),
            sa.Column("internal_sku", sa.String(length=64), nullable=False),
            sa.Column("ratio", FxRate(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("allocated_spend_amount", Money4(), nullable=False),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["campaign_id"],
                ["ad_campaign.id"],
                name="fk_ad_allocation_campaign_id_ad_campaign",
            ),
            sa.ForeignKeyConstraint(
                ["store_id"], ["store.id"], name="fk_ad_allocation_store_id_store"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_ad_allocation"),
            sa.UniqueConstraint(
                "campaign_id",
                "period",
                "internal_sku",
                name="uq_ad_allocation_camp_period_sku",
            ),
        )
        op.create_index("ix_ad_allocation_store_id", "ad_allocation", ["store_id"])
        op.create_index("ix_ad_allocation_period", "ad_allocation", ["period"])

        op.create_table(
            "im_binding",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=False),
            sa.Column("channel", sa.String(length=32), nullable=False),
            sa.Column("external_user_id", sa.String(length=128), nullable=True),
            sa.Column("oauth_state", sa.String(length=128), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("bound_at", UtcDateTime(), nullable=True),
            sa.Column("unbound_at", UtcDateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.ForeignKeyConstraint(
                ["user_id"], ["app_user.id"], name="fk_im_binding_user_id_app_user"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_im_binding"),
            sa.UniqueConstraint("user_id", "channel", name="uq_im_binding_user_channel"),
        )
        op.create_index("ix_im_binding_channel_ext", "im_binding", ["channel", "external_user_id"])
        op.create_index("ix_im_binding_state", "im_binding", ["oauth_state"])

        op.create_table(
            "im_approval_setting",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("setting_key", sa.String(length=32), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("allowed_types_json", sa.JSON(), nullable=False),
            sa.Column("channels_json", sa.JSON(), nullable=False),
            sa.Column("card_ttl_minutes", sa.Integer(), nullable=False),
            sa.Column("currency", sa.String(length=8), nullable=False),
            sa.Column("web_only_threshold_amount", Money4(), nullable=False),
            sa.Column("callback_secrets_ciphertext", sa.Text(), nullable=True),
            sa.Column("masked_callback_secrets_json", sa.JSON(), nullable=False),
            sa.Column("key_version", sa.String(length=16), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("updated_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.Column("provenance_json", sa.JSON(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_im_approval_setting"),
            sa.UniqueConstraint("setting_key", name="uq_im_approval_setting_setting_key"),
        )

        op.create_table(
            "im_callback_replay",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("channel", sa.String(length=32), nullable=False),
            sa.Column("nonce", sa.String(length=128), nullable=False),
            sa.Column("approval_id", sa.Uuid(), nullable=True),
            sa.Column("external_user_id", sa.String(length=128), nullable=True),
            sa.Column("decision", sa.String(length=24), nullable=False),
            sa.Column("payload_hash", sa.String(length=64), nullable=False),
            sa.Column("received_at", UtcDateTime(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_im_callback_replay"),
            sa.UniqueConstraint("channel", "nonce", name="uq_im_callback_channel_nonce"),
        )
        op.create_index("ix_im_callback_replay_approval_id", "im_callback_replay", ["approval_id"])
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))


def downgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        op.drop_index("ix_im_callback_replay_approval_id", table_name="im_callback_replay")
        op.drop_table("im_callback_replay")

        op.drop_table("im_approval_setting")

        op.drop_index("ix_im_binding_state", table_name="im_binding")
        op.drop_index("ix_im_binding_channel_ext", table_name="im_binding")
        op.drop_table("im_binding")

        op.drop_index("ix_ad_allocation_period", table_name="ad_allocation")
        op.drop_index("ix_ad_allocation_store_id", table_name="ad_allocation")
        op.drop_table("ad_allocation")

        op.drop_index("ix_ad_spend_daily_batch_id", table_name="ad_spend_daily")
        op.drop_index("ix_ad_spend_daily_store_id", table_name="ad_spend_daily")
        op.drop_index("ix_ad_spend_daily_campaign_date", table_name="ad_spend_daily")
        op.drop_table("ad_spend_daily")

        op.drop_index("ix_ad_campaign_status", table_name="ad_campaign")
        op.drop_index("ix_ad_campaign_store_id", table_name="ad_campaign")
        op.drop_table("ad_campaign")

        op.drop_index("ix_office_supply_request_status", table_name="office_supply_request")
        op.drop_index("ix_office_supply_request_requester", table_name="office_supply_request")
        op.drop_index("ix_office_supply_request_supply_id", table_name="office_supply_request")
        op.drop_table("office_supply_request")

        op.drop_table("office_supply")

        op.drop_index("ix_office_announcement_status", table_name="office_announcement")
        op.drop_table("office_announcement")

        op.drop_index("ix_office_depreciation_run_period", table_name="office_depreciation_run")
        op.drop_table("office_depreciation_run")

        op.drop_index("ix_office_asset_holder", table_name="office_asset")
        op.drop_index("ix_office_asset_status", table_name="office_asset")
        op.drop_table("office_asset")

        op.drop_index("ix_office_contract_expires_at", table_name="office_contract")
        op.drop_index("ix_office_contract_status", table_name="office_contract")
        op.drop_table("office_contract")

        op.drop_index("ix_crm_customer_review_listing_id", table_name="crm_customer_review")
        op.drop_index("ix_crm_customer_review_store_id", table_name="crm_customer_review")
        op.drop_table("crm_customer_review")

        op.drop_index("ix_crm_ticket_status", table_name="crm_ticket")
        op.drop_index("ix_crm_ticket_customer_id", table_name="crm_ticket")
        op.drop_table("crm_ticket")

        op.drop_index("ix_crm_activity_scheduled_at", table_name="crm_activity")
        op.drop_index("ix_crm_activity_customer_id", table_name="crm_activity")
        op.drop_table("crm_activity")

        op.drop_index("ix_crm_opportunity_sales_order_id", table_name="crm_opportunity")
        op.drop_index("ix_crm_opportunity_stage", table_name="crm_opportunity")
        op.drop_index("ix_crm_opportunity_store_id", table_name="crm_opportunity")
        op.drop_index("ix_crm_opportunity_customer_id", table_name="crm_opportunity")
        op.drop_table("crm_opportunity")

        op.drop_index("ix_crm_lead_owner", table_name="crm_lead")
        op.drop_index("ix_crm_lead_stage", table_name="crm_lead")
        op.drop_table("crm_lead")

        op.drop_index("ix_crm_contact_customer_id", table_name="crm_contact")
        op.drop_table("crm_contact")

        op.drop_index("ix_crm_customer_owner", table_name="crm_customer")
        op.drop_index("ix_crm_customer_status", table_name="crm_customer")
        op.drop_table("crm_customer")

        op.drop_index("ix_hr_payslip_period", table_name="hr_payslip")
        op.drop_index("ix_hr_payslip_user_id", table_name="hr_payslip")
        op.drop_table("hr_payslip")

        op.drop_index("ix_hr_payroll_run_status", table_name="hr_payroll_run")
        op.drop_index("ix_hr_payroll_run_period", table_name="hr_payroll_run")
        op.drop_table("hr_payroll_run")

        op.drop_index("ix_hr_tax_deduction_user_id", table_name="hr_tax_deduction")
        op.drop_index("ix_hr_tax_deduction_employee_id", table_name="hr_tax_deduction")
        op.drop_table("hr_tax_deduction")

        op.drop_index("ix_hr_payroll_rule_city_status", table_name="hr_payroll_rule")
        op.drop_table("hr_payroll_rule")

        op.drop_index("ix_hr_leave_request_status", table_name="hr_leave_request")
        op.drop_index("ix_hr_leave_request_dept", table_name="hr_leave_request")
        op.drop_index("ix_hr_leave_request_user_id", table_name="hr_leave_request")
        op.drop_index("ix_hr_leave_request_employee_id", table_name="hr_leave_request")
        op.drop_table("hr_leave_request")

        op.drop_index("ix_hr_attendance_dept_date", table_name="hr_attendance_record")
        op.drop_index("ix_hr_attendance_user_id", table_name="hr_attendance_record")
        op.drop_table("hr_attendance_record")

        op.drop_index("ix_hr_employee_status", table_name="hr_employee")
        op.drop_index("ix_hr_employee_department_code", table_name="hr_employee")
        op.drop_index("ix_hr_employee_department_id", table_name="hr_employee")
        op.drop_index("ix_hr_employee_user_id", table_name="hr_employee")
        op.drop_table("hr_employee")

        op.drop_index("ix_hr_department_status", table_name="hr_department")
        op.drop_index("ix_hr_department_parent_id", table_name="hr_department")
        op.drop_table("hr_department")
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))
