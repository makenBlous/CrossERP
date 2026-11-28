"""新增自定义报表定义与运行记录 2 张表 (118 -> 120 张业务表)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0060_dash_reports"
down_revision: str | Sequence[str] | None = "0059_notify_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "report",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("source_entity", sa.String(length=64), nullable=False),
        sa.Column("columns_json", sa.JSON(), nullable=False),
        sa.Column("filters_json", sa.JSON(), nullable=False),
        sa.Column("group_by", sa.String(length=64), nullable=True),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["app_user.id"],
            name="fk_report_owner_id_app_user",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_report"),
    )
    op.create_index("ix_report_owner_id", "report", ["owner_id"])
    op.create_index("ix_report_source_entity", "report", ["source_entity"])

    op.create_table(
        "report_run",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("report_id", sa.Uuid(), nullable=False),
        sa.Column("run_by", sa.Uuid(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("contains_sensitive", sa.Boolean(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["report_id"],
            ["report.id"],
            name="fk_report_run_report_id_report",
        ),
        sa.ForeignKeyConstraint(
            ["run_by"],
            ["app_user.id"],
            name="fk_report_run_run_by_app_user",
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["file_object.id"],
            name="fk_report_run_file_id_file_object",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_report_run"),
    )
    op.create_index("ix_report_run_report_id", "report_run", ["report_id"])
    op.create_index("ix_report_run_run_by", "report_run", ["run_by"])
    op.create_index("ix_report_run_file_id", "report_run", ["file_id"])


def downgrade() -> None:
    op.drop_index("ix_report_run_file_id", table_name="report_run")
    op.drop_index("ix_report_run_run_by", table_name="report_run")
    op.drop_index("ix_report_run_report_id", table_name="report_run")
    op.drop_table("report_run")

    op.drop_index("ix_report_source_entity", table_name="report")
    op.drop_index("ix_report_owner_id", table_name="report")
    op.drop_table("report")
