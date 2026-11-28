"""P3 总账、资金、成本与期初核心表及 voucher/settlement/issue 扩展 (120 -> 134 表)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import Money4, UtcDateTime

revision: str = "0061_p3_gl_fin_core"
down_revision: str | Sequence[str] | None = "0060_dash_reports"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        with op.batch_alter_table("voucher", schema=None) as batch_op:
            batch_op.alter_column("store_id", existing_type=sa.Uuid(), nullable=True)
            batch_op.add_column(sa.Column("voucher_no", sa.String(length=64), nullable=True))
            batch_op.add_column(
                sa.Column("docstatus", sa.Integer(), nullable=False, server_default="0")
            )
            batch_op.add_column(
                sa.Column("origin", sa.String(length=16), nullable=False, server_default="human")
            )
            batch_op.add_column(sa.Column("on_behalf_of", sa.Uuid(), nullable=True))
            batch_op.add_column(sa.Column("reverses_voucher_id", sa.Uuid(), nullable=True))
            batch_op.add_column(sa.Column("reversed_by_voucher_id", sa.Uuid(), nullable=True))
            batch_op.add_column(sa.Column("replaces_voucher_id", sa.Uuid(), nullable=True))
            batch_op.add_column(sa.Column("adjusts_voucher_id", sa.Uuid(), nullable=True))
            batch_op.add_column(sa.Column("company_id", sa.Uuid(), nullable=True))
            batch_op.add_column(sa.Column("provenance_json", sa.JSON(), nullable=True))
            batch_op.add_column(sa.Column("updated_at", UtcDateTime(), nullable=True))
            batch_op.create_unique_constraint("uq_voucher_voucher_no", ["voucher_no"])

        with op.batch_alter_table("settlement", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column("source", sa.String(length=16), nullable=False, server_default="file")
            )
            batch_op.add_column(
                sa.Column("status", sa.String(length=24), nullable=False, server_default="imported")
            )
            batch_op.add_column(sa.Column("voucher_id", sa.Uuid(), nullable=True))

        with op.batch_alter_table("issue", schema=None) as batch_op:
            batch_op.add_column(sa.Column("tags_json", sa.JSON(), nullable=True))
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))

    op.create_table(
        "fx_rate_daily",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("rate_date", sa.Date(), nullable=False),
        sa.Column("from_ccy", sa.String(length=8), nullable=False),
        sa.Column("to_ccy", sa.String(length=8), nullable=False),
        sa.Column("rate_num", sa.BigInteger(), nullable=False),
        sa.Column("rate_den", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=True),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint("rate_num > 0 AND rate_den > 0", name="ck_fx_rate_daily_positive"),
        sa.PrimaryKeyConstraint("id", name="pk_fx_rate_daily"),
        sa.UniqueConstraint("rate_date", "from_ccy", "to_ccy", name="uq_fx_rate_daily_date_ccy"),
    )
    op.create_index("ix_fx_rate_daily_rate_date", "fx_rate_daily", ["rate_date"])

    op.create_table(
        "settlement_split_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("settlement_id", sa.Uuid(), nullable=False),
        sa.Column("bucket", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("amount_fc", Money4(), nullable=False),
        sa.Column("amount_cny", Money4(), nullable=False),
        sa.Column("rate_text", sa.String(length=32), nullable=False),
        sa.Column("fee_map_id", sa.Uuid(), nullable=True),
        sa.Column("raw_row_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["settlement_id"],
            ["settlement.id"],
            name="fk_settlement_split_line_settlement_id_settlement",
        ),
        sa.ForeignKeyConstraint(
            ["raw_row_id"],
            ["raw_row.id"],
            name="fk_settlement_split_line_raw_row_id_raw_row",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_settlement_split_line"),
    )
    op.create_index(
        "ix_settlement_split_line_settlement_id", "settlement_split_line", ["settlement_id"]
    )
    op.create_index("ix_settlement_split_line_bucket", "settlement_split_line", ["bucket"])

    op.create_table(
        "cash_transaction",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("store_id", sa.Uuid(), nullable=True),
        sa.Column("account_id", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("amount", Money4(), nullable=False),
        sa.Column("base_amount", Money4(), nullable=False),
        sa.Column("value_date", sa.Date(), nullable=False),
        sa.Column("counterparty", sa.String(length=128), nullable=False),
        sa.Column("reference_no", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("matched_ref", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["store_id"],
            ["store.id"],
            name="fk_cash_transaction_store_id_store",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_cash_transaction"),
    )
    op.create_index("ix_cash_transaction_store_id", "cash_transaction", ["store_id"])
    op.create_index("ix_cash_transaction_value_date", "cash_transaction", ["value_date"])
    op.create_index("ix_cash_transaction_status", "cash_transaction", ["status"])

    op.create_table(
        "clearing",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("store_id", sa.Uuid(), nullable=True),
        sa.Column("settlement_id", sa.Uuid(), nullable=True),
        sa.Column("cash_txn_id", sa.Uuid(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("amount", Money4(), nullable=False),
        sa.Column("bank_charge", Money4(), nullable=False),
        sa.Column("fx_diff", Money4(), nullable=False),
        sa.Column("rule_id", sa.String(length=64), nullable=True),
        sa.Column("queue_status", sa.String(length=24), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("items_json", sa.JSON(), nullable=False),
        sa.Column("voucher_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["store_id"],
            ["store.id"],
            name="fk_clearing_store_id_store",
        ),
        sa.ForeignKeyConstraint(
            ["settlement_id"],
            ["settlement.id"],
            name="fk_clearing_settlement_id_settlement",
        ),
        sa.ForeignKeyConstraint(
            ["cash_txn_id"],
            ["cash_transaction.id"],
            name="fk_clearing_cash_txn_id_cash_transaction",
        ),
        sa.ForeignKeyConstraint(
            ["voucher_id"],
            ["voucher.id"],
            name="fk_clearing_voucher_id_voucher",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_clearing"),
    )
    op.create_index("ix_clearing_store_id", "clearing", ["store_id"])
    op.create_index("ix_clearing_settlement_id", "clearing", ["settlement_id"])
    op.create_index("ix_clearing_status", "clearing", ["status"])

    op.create_table(
        "accounting_period",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("period", sa.String(length=7), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("checklist_json", sa.JSON(), nullable=False),
        sa.Column("closed_by", sa.Uuid(), nullable=True),
        sa.Column("closed_at", UtcDateTime(), nullable=True),
        sa.Column("closing_voucher_id", sa.Uuid(), nullable=True),
        sa.Column("reopen_request_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.CheckConstraint(
            "status IN ('open', 'closing', 'closed', 'reopen_requested', 'reopened')",
            name="ck_accounting_period_status",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_accounting_period"),
        sa.UniqueConstraint("period", name="uq_accounting_period_period"),
    )
    op.create_index("ix_accounting_period_status", "accounting_period", ["status"])

    op.create_table(
        "period_reopen_request",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("period", sa.String(length=7), nullable=False),
        sa.Column("reason", sa.String(length=2000), nullable=False),
        sa.Column("impact_text", sa.String(length=2000), nullable=False),
        sa.Column("affected_voucher_ids_json", sa.JSON(), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=False),
        sa.Column("closed_by_snapshot", sa.Uuid(), nullable=True),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("reversal_voucher_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_period_reopen_request"),
    )
    op.create_index("ix_period_reopen_request_period", "period_reopen_request", ["period"])
    op.create_index("ix_period_reopen_request_status", "period_reopen_request", ["status"])

    op.create_table(
        "cogs_run",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("store_id", sa.Uuid(), nullable=True),
        sa.Column("period", sa.String(length=7), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("voucher_id", sa.Uuid(), nullable=True),
        sa.Column("total_cost", Money4(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("lines_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["store_id"], ["store.id"], name="fk_cogs_run_store_id_store"),
        sa.ForeignKeyConstraint(
            ["voucher_id"], ["voucher.id"], name="fk_cogs_run_voucher_id_voucher"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_cogs_run"),
    )
    op.create_index("ix_cogs_run_store_period", "cogs_run", ["store_id", "period"])
    op.create_index("ix_cogs_run_status", "cogs_run", ["status"])

    op.create_table(
        "fx_revaluation",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("period", sa.String(length=7), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("base_currency", sa.String(length=8), nullable=False),
        sa.Column("base_cny", Money4(), nullable=False),
        sa.Column("revalued_cny", Money4(), nullable=False),
        sa.Column("diff_cny", Money4(), nullable=False),
        sa.Column("rate_text", sa.String(length=32), nullable=False),
        sa.Column("reversal_policy", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("voucher_id", sa.Uuid(), nullable=True),
        sa.Column("reversal_voucher_id", sa.Uuid(), nullable=True),
        sa.Column("details_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["voucher_id"], ["voucher.id"], name="fk_fx_revaluation_voucher_id_voucher"
        ),
        sa.ForeignKeyConstraint(
            ["reversal_voucher_id"],
            ["voucher.id"],
            name="fk_fx_revaluation_reversal_voucher_id_voucher",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_fx_revaluation"),
    )
    op.create_index("ix_fx_revaluation_period", "fx_revaluation", ["period"])
    op.create_index("ix_fx_revaluation_status", "fx_revaluation", ["status"])

    op.create_table(
        "landed_cost_voucher",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("shipment_id", sa.Uuid(), nullable=False),
        sa.Column("store_id", sa.Uuid(), nullable=True),
        sa.Column("period", sa.String(length=7), nullable=False),
        sa.Column("basis", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("docstatus", sa.Integer(), nullable=False),
        sa.Column("total_cost", Money4(), nullable=False),
        sa.Column("tail_difference", Money4(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("voucher_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["shipment_id"],
            ["shipment.id"],
            name="fk_landed_cost_voucher_shipment_id_shipment",
        ),
        sa.ForeignKeyConstraint(
            ["store_id"], ["store.id"], name="fk_landed_cost_voucher_store_id_store"
        ),
        sa.ForeignKeyConstraint(
            ["voucher_id"], ["voucher.id"], name="fk_landed_cost_voucher_voucher_id_voucher"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_landed_cost_voucher"),
    )
    op.create_index("ix_landed_cost_voucher_shipment_id", "landed_cost_voucher", ["shipment_id"])
    op.create_index("ix_landed_cost_voucher_period", "landed_cost_voucher", ["period"])
    op.create_index("ix_landed_cost_voucher_status", "landed_cost_voucher", ["status"])

    op.create_table(
        "landed_cost_charge",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("lcv_id", sa.Uuid(), nullable=False),
        sa.Column("charge_type", sa.String(length=32), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("amount_fc", Money4(), nullable=False),
        sa.Column("rate_text", sa.String(length=32), nullable=False),
        sa.Column("amount_cny", Money4(), nullable=False),
        sa.Column("basis", sa.String(length=32), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["lcv_id"],
            ["landed_cost_voucher.id"],
            name="fk_landed_cost_charge_lcv_id_landed_cost_voucher",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_landed_cost_charge"),
    )
    op.create_index("ix_landed_cost_charge_lcv_id", "landed_cost_charge", ["lcv_id"])

    op.create_table(
        "landed_cost_allocation",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("lcv_id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("internal_sku", sa.String(length=64), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("weight", sa.BigInteger(), nullable=False),
        sa.Column("qty_total", sa.Integer(), nullable=False),
        sa.Column("qty_sold", sa.Integer(), nullable=False),
        sa.Column("qty_on_hand", sa.Integer(), nullable=False),
        sa.Column("amount", Money4(), nullable=False),
        sa.Column("to_stock", Money4(), nullable=False),
        sa.Column("to_cogs", Money4(), nullable=False),
        sa.Column("tail_flag", sa.Boolean(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["lcv_id"],
            ["landed_cost_voucher.id"],
            name="fk_landed_cost_allocation_lcv_id_landed_cost_voucher",
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["batch.id"], name="fk_landed_cost_allocation_batch_id_batch"
        ),
        sa.ForeignKeyConstraint(
            ["warehouse_id"],
            ["warehouse.id"],
            name="fk_landed_cost_allocation_warehouse_id_warehouse",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_landed_cost_allocation"),
    )
    op.create_index("ix_landed_cost_allocation_lcv_id", "landed_cost_allocation", ["lcv_id"])
    op.create_index(
        "ix_landed_cost_allocation_warehouse_sku",
        "landed_cost_allocation",
        ["warehouse_id", "internal_sku"],
    )

    op.create_table(
        "opening_batch",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("as_of", sa.Date(), nullable=False),
        sa.Column("period", sa.String(length=7), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("trial_debit", Money4(), nullable=False),
        sa.Column("trial_credit", Money4(), nullable=False),
        sa.Column("stock_total", Money4(), nullable=False),
        sa.Column("source_batch_id", sa.Uuid(), nullable=True),
        sa.Column("voucher_id", sa.Uuid(), nullable=True),
        sa.Column("approved_by", sa.Uuid(), nullable=True),
        sa.Column("balances_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["source_batch_id"],
            ["import_batch.id"],
            name="fk_opening_batch_source_batch_id_import_batch",
        ),
        sa.ForeignKeyConstraint(
            ["voucher_id"], ["voucher.id"], name="fk_opening_batch_voucher_id_voucher"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_opening_batch"),
    )
    op.create_index("ix_opening_batch_period", "opening_batch", ["period"])
    op.create_index("ix_opening_batch_status", "opening_batch", ["status"])

    op.create_table(
        "opening_stock_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("internal_sku", sa.String(length=64), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("amount", Money4(), nullable=False),
        sa.Column("lot_no", sa.String(length=64), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["opening_batch.id"],
            name="fk_opening_stock_line_batch_id_opening_batch",
        ),
        sa.ForeignKeyConstraint(
            ["warehouse_id"],
            ["warehouse.id"],
            name="fk_opening_stock_line_warehouse_id_warehouse",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_opening_stock_line"),
    )
    op.create_index("ix_opening_stock_line_batch_id", "opening_stock_line", ["batch_id"])

    op.create_table(
        "opening_invoice_line",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("store_id", sa.Uuid(), nullable=True),
        sa.Column("side", sa.String(length=8), nullable=False),
        sa.Column("partner_ref", sa.String(length=128), nullable=False),
        sa.Column("doc_no", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("amount_fc", Money4(), nullable=False),
        sa.Column("amount_cny", Money4(), nullable=False),
        sa.Column("due_on", sa.Date(), nullable=True),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint("side IN ('ar', 'ap')", name="ck_opening_invoice_line_side"),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["opening_batch.id"],
            name="fk_opening_invoice_line_batch_id_opening_batch",
        ),
        sa.ForeignKeyConstraint(
            ["store_id"], ["store.id"], name="fk_opening_invoice_line_store_id_store"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_opening_invoice_line"),
    )
    op.create_index("ix_opening_invoice_line_batch_id", "opening_invoice_line", ["batch_id"])


def downgrade() -> None:
    op.drop_index("ix_opening_invoice_line_batch_id", table_name="opening_invoice_line")
    op.drop_table("opening_invoice_line")

    op.drop_index("ix_opening_stock_line_batch_id", table_name="opening_stock_line")
    op.drop_table("opening_stock_line")

    op.drop_index("ix_opening_batch_status", table_name="opening_batch")
    op.drop_index("ix_opening_batch_period", table_name="opening_batch")
    op.drop_table("opening_batch")

    op.drop_index("ix_landed_cost_allocation_warehouse_sku", table_name="landed_cost_allocation")
    op.drop_index("ix_landed_cost_allocation_lcv_id", table_name="landed_cost_allocation")
    op.drop_table("landed_cost_allocation")

    op.drop_index("ix_landed_cost_charge_lcv_id", table_name="landed_cost_charge")
    op.drop_table("landed_cost_charge")

    op.drop_index("ix_landed_cost_voucher_status", table_name="landed_cost_voucher")
    op.drop_index("ix_landed_cost_voucher_period", table_name="landed_cost_voucher")
    op.drop_index("ix_landed_cost_voucher_shipment_id", table_name="landed_cost_voucher")
    op.drop_table("landed_cost_voucher")

    op.drop_index("ix_fx_revaluation_status", table_name="fx_revaluation")
    op.drop_index("ix_fx_revaluation_period", table_name="fx_revaluation")
    op.drop_table("fx_revaluation")

    op.drop_index("ix_cogs_run_status", table_name="cogs_run")
    op.drop_index("ix_cogs_run_store_period", table_name="cogs_run")
    op.drop_table("cogs_run")

    op.drop_index("ix_period_reopen_request_status", table_name="period_reopen_request")
    op.drop_index("ix_period_reopen_request_period", table_name="period_reopen_request")
    op.drop_table("period_reopen_request")

    op.drop_index("ix_accounting_period_status", table_name="accounting_period")
    op.drop_table("accounting_period")

    op.drop_index("ix_clearing_status", table_name="clearing")
    op.drop_index("ix_clearing_settlement_id", table_name="clearing")
    op.drop_index("ix_clearing_store_id", table_name="clearing")
    op.drop_table("clearing")

    op.drop_index("ix_cash_transaction_status", table_name="cash_transaction")
    op.drop_index("ix_cash_transaction_value_date", table_name="cash_transaction")
    op.drop_index("ix_cash_transaction_store_id", table_name="cash_transaction")
    op.drop_table("cash_transaction")

    op.drop_index("ix_settlement_split_line_bucket", table_name="settlement_split_line")
    op.drop_index("ix_settlement_split_line_settlement_id", table_name="settlement_split_line")
    op.drop_table("settlement_split_line")

    op.drop_index("ix_fx_rate_daily_rate_date", table_name="fx_rate_daily")
    op.drop_table("fx_rate_daily")

    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        with op.batch_alter_table("issue", schema=None) as batch_op:
            batch_op.drop_column("tags_json")

        with op.batch_alter_table("settlement", schema=None) as batch_op:
            batch_op.drop_column("voucher_id")
            batch_op.drop_column("status")
            batch_op.drop_column("source")

        with op.batch_alter_table("voucher", schema=None) as batch_op:
            batch_op.drop_constraint("uq_voucher_voucher_no", type_="unique")
            batch_op.drop_column("updated_at")
            batch_op.drop_column("provenance_json")
            batch_op.drop_column("company_id")
            batch_op.drop_column("adjusts_voucher_id")
            batch_op.drop_column("replaces_voucher_id")
            batch_op.drop_column("reversed_by_voucher_id")
            batch_op.drop_column("reverses_voucher_id")
            batch_op.drop_column("on_behalf_of")
            batch_op.drop_column("origin")
            batch_op.drop_column("docstatus")
            batch_op.drop_column("voucher_no")
            batch_op.alter_column("store_id", existing_type=sa.Uuid(), nullable=False)
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))
