"""Stage 8B 知识库与新人上手及平台集成外部账套核心表 (159 -> 174 表)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0064_p4_kb_integrations"
down_revision: str | Sequence[str] | None = "0063_p4_agent_core"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        op.create_table(
            "kb_space",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("code", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("visibility", sa.String(length=24), nullable=False),
            sa.Column("sensitivity", sa.String(length=16), nullable=False),
            sa.Column("reviewer_user_ids_json", sa.JSON(), nullable=False),
            sa.Column("acl_json", sa.JSON(), nullable=False),
            sa.Column("members_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_kb_space"),
            sa.UniqueConstraint("code", name="uq_kb_space_code"),
        )

        op.create_table(
            "kb_folder",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("space_id", sa.Uuid(), nullable=False),
            sa.Column("parent_id", sa.Uuid(), nullable=True),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("sort_order", sa.Integer(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["space_id"], ["kb_space.id"], name="fk_kb_folder_space_id_kb_space"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_kb_folder"),
        )
        op.create_index("ix_kb_folder_space_id", "kb_folder", ["space_id"])

        op.create_table(
            "kb_page",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("space_id", sa.Uuid(), nullable=False),
            sa.Column("folder_id", sa.Uuid(), nullable=True),
            sa.Column("slug", sa.String(length=128), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("current_version_no", sa.Integer(), nullable=False),
            sa.Column("content_md", sa.Text(), nullable=False),
            sa.Column("entity_type", sa.String(length=64), nullable=True),
            sa.Column("entity_id", sa.String(length=128), nullable=True),
            sa.Column("expires_at", UtcDateTime(), nullable=True),
            sa.Column("sources_json", sa.JSON(), nullable=False),
            sa.Column("tags_json", sa.JSON(), nullable=False),
            sa.Column("attachments_json", sa.JSON(), nullable=False),
            sa.Column("approval_id", sa.Uuid(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["space_id"], ["kb_space.id"], name="fk_kb_page_space_id_kb_space"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_kb_page"),
        )
        op.create_index("ix_kb_page_space_status", "kb_page", ["space_id", "status"])
        op.create_index("ix_kb_page_entity", "kb_page", ["entity_type", "entity_id"])

        op.create_table(
            "kb_page_version",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("page_id", sa.Uuid(), nullable=False),
            sa.Column("version_no", sa.Integer(), nullable=False),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("content_md", sa.Text(), nullable=False),
            sa.Column("change_note", sa.String(length=512), nullable=True),
            sa.Column("sources_json", sa.JSON(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["page_id"], ["kb_page.id"], name="fk_kb_page_version_page_id_kb_page"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_kb_page_version"),
            sa.UniqueConstraint("page_id", "version_no", name="uq_kb_page_version_no"),
        )

        op.create_table(
            "kb_review",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("page_id", sa.Uuid(), nullable=False),
            sa.Column("version_no", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("reviewer_user_id", sa.Uuid(), nullable=True),
            sa.Column("submitted_by", sa.Uuid(), nullable=False),
            sa.Column("decision_note", sa.String(length=512), nullable=True),
            sa.Column("decided_at", UtcDateTime(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["page_id"], ["kb_page.id"], name="fk_kb_review_page_id_kb_page"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_kb_review"),
        )
        op.create_index("ix_kb_review_page_id", "kb_review", ["page_id"])
        op.create_index("ix_kb_review_status", "kb_review", ["status"])

        op.create_table(
            "kb_qa_pair",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("space_id", sa.Uuid(), nullable=False),
            sa.Column("question", sa.String(length=512), nullable=False),
            sa.Column("answer_md", sa.Text(), nullable=False),
            sa.Column("page_id", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["space_id"], ["kb_space.id"], name="fk_kb_qa_pair_space_id_kb_space"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_kb_qa_pair"),
        )
        op.create_index("ix_kb_qa_pair_space_status", "kb_qa_pair", ["space_id", "status"])

        op.create_table(
            "kb_compile_run",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("space_id", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("compiled_count", sa.Integer(), nullable=False),
            sa.Column("rule_entries_json", sa.JSON(), nullable=False),
            sa.Column("triggered_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("finished_at", UtcDateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id", name="pk_kb_compile_run"),
        )
        op.create_index("ix_kb_compile_run_space_id", "kb_compile_run", ["space_id"])

        op.create_table(
            "kb_lint_finding",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("space_id", sa.Uuid(), nullable=False),
            sa.Column("page_id", sa.Uuid(), nullable=True),
            sa.Column("finding_kind", sa.String(length=32), nullable=False),
            sa.Column("severity", sa.String(length=16), nullable=False),
            sa.Column("message", sa.String(length=512), nullable=False),
            sa.Column("entity_ref_json", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("dismissed_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["space_id"], ["kb_space.id"], name="fk_kb_lint_finding_space_id_kb_space"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_kb_lint_finding"),
        )
        op.create_index(
            "ix_kb_lint_finding_space_status", "kb_lint_finding", ["space_id", "status"]
        )

        op.create_table(
            "personal_file_record",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("employee_user_id", sa.Uuid(), nullable=False),
            sa.Column("file_id", sa.Uuid(), nullable=True),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("category", sa.String(length=32), nullable=False),
            sa.Column("file_name", sa.String(length=255), nullable=False),
            sa.Column("sha256", sa.String(length=64), nullable=False),
            sa.Column("size_bytes", sa.BigInteger(), nullable=False),
            sa.Column("uploaded_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["employee_user_id"],
                ["app_user.id"],
                name="fk_personal_file_record_employee_id_app_user",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_personal_file_record"),
        )
        op.create_index(
            "ix_personal_file_employee_id", "personal_file_record", ["employee_user_id"]
        )

        op.create_table(
            "onboarding_checklist",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("role_slug", sa.String(length=64), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=True),
            sa.Column("title", sa.String(length=128), nullable=False),
            sa.Column("items_json", sa.JSON(), nullable=False),
            sa.Column("progress_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("updated_by", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_onboarding_checklist"),
        )
        op.create_index("ix_onboarding_checklist_role", "onboarding_checklist", ["role_slug"])
        op.create_index("ix_onboarding_checklist_user_id", "onboarding_checklist", ["user_id"])

        op.create_table(
            "platform_auth",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("platform", sa.String(length=32), nullable=False),
            sa.Column("display_name", sa.String(length=128), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("account_alias", sa.String(length=128), nullable=True),
            sa.Column("masked_credential", sa.String(length=64), nullable=True),
            sa.Column("credential_ciphertext", sa.Text(), nullable=True),
            sa.Column("key_version", sa.String(length=16), nullable=True),
            sa.Column("scopes_json", sa.JSON(), nullable=False),
            sa.Column("connected_by", sa.Uuid(), nullable=True),
            sa.Column("connected_at", UtcDateTime(), nullable=True),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_platform_auth"),
            sa.UniqueConstraint("platform", name="uq_platform_auth_platform"),
        )

        op.create_table(
            "integration_import_staging",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("batch_id", sa.Uuid(), nullable=True),
            sa.Column("platform", sa.String(length=32), nullable=False),
            sa.Column("connector_id", sa.String(length=64), nullable=False),
            sa.Column("file_name", sa.String(length=255), nullable=False),
            sa.Column("file_sha256", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("preview_json", sa.JSON(), nullable=False),
            sa.Column("counts_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_integration_import_staging"),
        )
        op.create_index(
            "ix_integration_import_staging_batch_id",
            "integration_import_staging",
            ["batch_id"],
        )
        op.create_index(
            "ix_integration_import_staging_status", "integration_import_staging", ["status"]
        )

        op.create_table(
            "integration_sync_job",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("platform", sa.String(length=32), nullable=False),
            sa.Column("sync_kind", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("summary_json", sa.JSON(), nullable=False),
            sa.Column("triggered_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("finished_at", UtcDateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id", name="pk_integration_sync_job"),
        )
        op.create_index("ix_integration_sync_job_platform", "integration_sync_job", ["platform"])

        op.create_table(
            "ledger_target_config",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("target", sa.String(length=32), nullable=False),
            sa.Column("display_name", sa.String(length=128), nullable=False),
            sa.Column("mode", sa.String(length=24), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("config_json", sa.JSON(), nullable=False),
            sa.Column("secret_ciphertext", sa.Text(), nullable=True),
            sa.Column("masked_secret", sa.String(length=64), nullable=True),
            sa.Column("has_secret", sa.Boolean(), nullable=False),
            sa.Column("last_test_at", UtcDateTime(), nullable=True),
            sa.Column("last_test_ok", sa.Boolean(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("updated_by", sa.Uuid(), nullable=True),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_ledger_target_config"),
            sa.UniqueConstraint("target", name="uq_ledger_target_config_target"),
        )

        op.create_table(
            "integration_log",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("category", sa.String(length=32), nullable=False),
            sa.Column("target_key", sa.String(length=64), nullable=False),
            sa.Column("level", sa.String(length=16), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("message", sa.String(length=512), nullable=False),
            sa.Column("detail_json", sa.JSON(), nullable=False),
            sa.Column("actor_user_id", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_integration_log"),
        )
        op.create_index(
            "ix_integration_log_category", "integration_log", ["category", "created_at"]
        )
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))


def downgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        op.drop_index("ix_integration_log_category", table_name="integration_log")
        op.drop_table("integration_log")

        op.drop_table("ledger_target_config")

        op.drop_index("ix_integration_sync_job_platform", table_name="integration_sync_job")
        op.drop_table("integration_sync_job")

        op.drop_index(
            "ix_integration_import_staging_status", table_name="integration_import_staging"
        )
        op.drop_index(
            "ix_integration_import_staging_batch_id", table_name="integration_import_staging"
        )
        op.drop_table("integration_import_staging")

        op.drop_table("platform_auth")

        op.drop_index("ix_onboarding_checklist_user_id", table_name="onboarding_checklist")
        op.drop_index("ix_onboarding_checklist_role", table_name="onboarding_checklist")
        op.drop_table("onboarding_checklist")

        op.drop_index("ix_personal_file_employee_id", table_name="personal_file_record")
        op.drop_table("personal_file_record")

        op.drop_index("ix_kb_lint_finding_space_status", table_name="kb_lint_finding")
        op.drop_table("kb_lint_finding")

        op.drop_index("ix_kb_compile_run_space_id", table_name="kb_compile_run")
        op.drop_table("kb_compile_run")

        op.drop_index("ix_kb_qa_pair_space_status", table_name="kb_qa_pair")
        op.drop_table("kb_qa_pair")

        op.drop_index("ix_kb_review_status", table_name="kb_review")
        op.drop_index("ix_kb_review_page_id", table_name="kb_review")
        op.drop_table("kb_review")

        op.drop_table("kb_page_version")

        op.drop_index("ix_kb_page_entity", table_name="kb_page")
        op.drop_index("ix_kb_page_space_status", table_name="kb_page")
        op.drop_table("kb_page")

        op.drop_index("ix_kb_folder_space_id", table_name="kb_folder")
        op.drop_table("kb_folder")

        op.drop_table("kb_space")
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))
