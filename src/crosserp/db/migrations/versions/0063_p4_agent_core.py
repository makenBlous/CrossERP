"""Stage 8A 智能体中心核心表与 delegation 扩展列 (146 -> 159 表)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0063_p4_agent_core"
down_revision: str | Sequence[str] | None = "0062_p3_tax_exp_twin"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        with op.batch_alter_table("delegation") as batch_op:
            batch_op.add_column(sa.Column("thread_id", sa.String(length=64), nullable=True))
            batch_op.add_column(
                sa.Column("permissions_epoch", sa.Integer(), server_default="0", nullable=False)
            )
            batch_op.add_column(
                sa.Column("max_autonomy", sa.String(length=8), server_default="L1", nullable=False)
            )
            batch_op.add_column(sa.Column("last_seen_at", UtcDateTime(), nullable=True))
            batch_op.add_column(sa.Column("updated_at", UtcDateTime(), nullable=True))

        op.create_table(
            "model_config",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("config_key", sa.String(length=32), nullable=False),
            sa.Column("base_url", sa.String(length=512), nullable=False),
            sa.Column("model", sa.String(length=128), nullable=False),
            sa.Column("api_key_ciphertext", sa.Text(), nullable=True),
            sa.Column("masked_api_key", sa.String(length=64), nullable=True),
            sa.Column("key_version", sa.String(length=16), nullable=True),
            sa.Column("temperature_text", sa.String(length=16), nullable=True),
            sa.Column("max_tokens", sa.Integer(), nullable=True),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("last_test_at", UtcDateTime(), nullable=True),
            sa.Column("last_test_ok", sa.Boolean(), nullable=True),
            sa.Column("updated_by", sa.Uuid(), nullable=True),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_model_config"),
            sa.UniqueConstraint("config_key", name="uq_model_config_config_key"),
        )

        op.create_table(
            "autonomy_policy",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("action_pattern", sa.String(length=128), nullable=False),
            sa.Column("module", sa.String(length=32), nullable=False),
            sa.Column("configured_level", sa.String(length=8), nullable=False),
            sa.Column("hard_cap_level", sa.String(length=8), nullable=False),
            sa.Column("requires_human_confirm", sa.Boolean(), nullable=False),
            sa.Column("description", sa.String(length=255), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("updated_by", sa.Uuid(), nullable=True),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_autonomy_policy"),
            sa.UniqueConstraint("action_pattern", name="uq_autonomy_policy_action_pattern"),
        )
        op.create_index("ix_autonomy_policy_module", "autonomy_policy", ["module"])

        op.create_table(
            "agent_definition",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("code", sa.String(length=64), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("role_kind", sa.String(length=32), nullable=False),
            sa.Column("description", sa.String(length=512), nullable=False),
            sa.Column("model_override", sa.String(length=128), nullable=True),
            sa.Column("prompt_version_id", sa.Uuid(), nullable=True),
            sa.Column("kb_space_ids_json", sa.JSON(), nullable=False),
            sa.Column("tool_ids_json", sa.JSON(), nullable=False),
            sa.Column("max_autonomy", sa.String(length=8), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_agent_definition"),
            sa.UniqueConstraint("code", name="uq_agent_definition_code"),
        )

        op.create_table(
            "agent_tool_reg",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("kind", sa.String(length=16), nullable=False),
            sa.Column("execution_mode", sa.String(length=24), nullable=False),
            sa.Column("side_effect", sa.String(length=16), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("allowed_roles_json", sa.JSON(), nullable=False),
            sa.Column("rate_limit_per_minute", sa.Integer(), nullable=False),
            sa.Column("max_autonomy_level", sa.String(length=8), nullable=False),
            sa.Column("config_ref", sa.String(length=128), nullable=True),
            sa.Column("secret_ciphertext", sa.Text(), nullable=True),
            sa.Column("mcp_server_id", sa.Uuid(), nullable=True),
            sa.Column("last_test_at", UtcDateTime(), nullable=True),
            sa.Column("last_test_ok", sa.Boolean(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_agent_tool_reg"),
            sa.UniqueConstraint("name", name="uq_agent_tool_reg_name"),
        )
        op.create_index("ix_agent_tool_reg_mcp_server_id", "agent_tool_reg", ["mcp_server_id"])

        op.create_table(
            "mcp_server",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("transport", sa.String(length=24), nullable=False),
            sa.Column("endpoint_url", sa.String(length=512), nullable=False),
            sa.Column("auth_ciphertext", sa.Text(), nullable=True),
            sa.Column("masked_auth", sa.String(length=64), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("imported_tools_json", sa.JSON(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_mcp_server"),
            sa.UniqueConstraint("name", name="uq_mcp_server_name"),
        )

        op.create_table(
            "agent_thread",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=False),
            sa.Column("agent_definition_id", sa.Uuid(), nullable=True),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("page_context_json", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("last_message_at", UtcDateTime(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["user_id"], ["app_user.id"], name="fk_agent_thread_user_id_app_user"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_agent_thread"),
        )
        op.create_index("ix_agent_thread_user_id", "agent_thread", ["user_id"])

        op.create_table(
            "agent_message",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("thread_id", sa.Uuid(), nullable=False),
            sa.Column("role", sa.String(length=16), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("run_id", sa.Uuid(), nullable=True),
            sa.Column("tool_calls_json", sa.JSON(), nullable=False),
            sa.Column("citations_json", sa.JSON(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["thread_id"], ["agent_thread.id"], name="fk_agent_message_thread_id_agent_thread"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_agent_message"),
        )
        op.create_index("ix_agent_message_thread_id", "agent_message", ["thread_id", "created_at"])

        op.create_table(
            "agent_run",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("thread_id", sa.Uuid(), nullable=True),
            sa.Column("user_id", sa.Uuid(), nullable=False),
            sa.Column("delegation_id", sa.Uuid(), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("question", sa.Text(), nullable=False),
            sa.Column("answer", sa.Text(), nullable=True),
            sa.Column("initiator_json", sa.JSON(), nullable=False),
            sa.Column("page_context_json", sa.JSON(), nullable=False),
            sa.Column("error_code", sa.String(length=64), nullable=True),
            sa.Column("error_message", sa.String(length=512), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("started_at", UtcDateTime(), nullable=False),
            sa.Column("finished_at", UtcDateTime(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["user_id"], ["app_user.id"], name="fk_agent_run_user_id_app_user"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_agent_run"),
        )
        op.create_index("ix_agent_run_user_id", "agent_run", ["user_id"])
        op.create_index("ix_agent_run_thread_id", "agent_run", ["thread_id"])
        op.create_index("ix_agent_run_status", "agent_run", ["status"])

        op.create_table(
            "agent_run_step",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("run_id", sa.Uuid(), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("step_kind", sa.String(length=32), nullable=False),
            sa.Column("tool_name", sa.String(length=128), nullable=True),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("input_json", sa.JSON(), nullable=False),
            sa.Column("output_json", sa.JSON(), nullable=False),
            sa.Column("latency_ms", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["run_id"], ["agent_run.id"], name="fk_agent_run_step_run_id_agent_run"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_agent_run_step"),
        )
        op.create_index("ix_agent_run_step_run_id", "agent_run_step", ["run_id", "seq"])

        op.create_table(
            "agent_checkpoint",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("thread_id", sa.Uuid(), nullable=False),
            sa.Column("run_id", sa.Uuid(), nullable=True),
            sa.Column("step_seq", sa.Integer(), nullable=False),
            sa.Column("state_json", sa.JSON(), nullable=False),
            sa.Column("expected_version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["thread_id"],
                ["agent_thread.id"],
                name="fk_agent_checkpoint_thread_id_agent_thread",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_agent_checkpoint"),
        )
        op.create_index(
            "ix_agent_checkpoint_thread_id", "agent_checkpoint", ["thread_id", "step_seq"]
        )
        op.create_index("ix_agent_checkpoint_run_id", "agent_checkpoint", ["run_id"])

        op.create_table(
            "agent_suggestion",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("agent_run_id", sa.Uuid(), nullable=True),
            sa.Column("kind", sa.String(length=64), nullable=False),
            sa.Column("module", sa.String(length=32), nullable=False),
            sa.Column("autonomy_level", sa.String(length=8), nullable=False),
            sa.Column("confidence", sa.String(length=16), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("payload_json", sa.JSON(), nullable=False),
            sa.Column("evidence_json", sa.JSON(), nullable=False),
            sa.Column("on_behalf_of", sa.Uuid(), nullable=False),
            sa.Column("approval_id", sa.Uuid(), nullable=True),
            sa.Column("undo_id", sa.Uuid(), nullable=True),
            sa.Column("undo_deadline", UtcDateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["on_behalf_of"],
                ["app_user.id"],
                name="fk_agent_suggestion_on_behalf_of_app_user",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_agent_suggestion"),
        )
        op.create_index("ix_agent_suggestion_run_id", "agent_suggestion", ["agent_run_id"])
        op.create_index("ix_agent_suggestion_behalf", "agent_suggestion", ["on_behalf_of"])
        op.create_index("ix_agent_suggestion_status", "agent_suggestion", ["status"])

        op.create_table(
            "agent_task",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("task_kind", sa.String(length=32), nullable=False),
            sa.Column("schedule_cron", sa.String(length=64), nullable=True),
            sa.Column("agent_definition_id", sa.Uuid(), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("config_json", sa.JSON(), nullable=False),
            sa.Column("last_run_at", UtcDateTime(), nullable=True),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("created_by", sa.Uuid(), nullable=False),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id", name="pk_agent_task"),
        )
        op.create_index("ix_agent_task_status", "agent_task", ["status"])

        op.create_table(
            "agent_inbox_item",
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=False),
            sa.Column("file_id", sa.Uuid(), nullable=True),
            sa.Column("file_name", sa.String(length=255), nullable=False),
            sa.Column("doc_kind", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False),
            sa.Column("extracted_json", sa.JSON(), nullable=False),
            sa.Column("suggestion_id", sa.Uuid(), nullable=True),
            sa.Column("created_at", UtcDateTime(), nullable=False),
            sa.Column("updated_at", UtcDateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["user_id"], ["app_user.id"], name="fk_agent_inbox_item_user_id_app_user"
            ),
            sa.PrimaryKeyConstraint("id", name="pk_agent_inbox_item"),
        )
        op.create_index("ix_agent_inbox_item_user_id", "agent_inbox_item", ["user_id"])
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))


def downgrade() -> None:
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    if sqlite:
        connection.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        op.drop_index("ix_agent_inbox_item_user_id", table_name="agent_inbox_item")
        op.drop_table("agent_inbox_item")

        op.drop_index("ix_agent_task_status", table_name="agent_task")
        op.drop_table("agent_task")

        op.drop_index("ix_agent_suggestion_status", table_name="agent_suggestion")
        op.drop_index("ix_agent_suggestion_behalf", table_name="agent_suggestion")
        op.drop_index("ix_agent_suggestion_run_id", table_name="agent_suggestion")
        op.drop_table("agent_suggestion")

        op.drop_index("ix_agent_checkpoint_run_id", table_name="agent_checkpoint")
        op.drop_index("ix_agent_checkpoint_thread_id", table_name="agent_checkpoint")
        op.drop_table("agent_checkpoint")

        op.drop_index("ix_agent_run_step_run_id", table_name="agent_run_step")
        op.drop_table("agent_run_step")

        op.drop_index("ix_agent_run_status", table_name="agent_run")
        op.drop_index("ix_agent_run_thread_id", table_name="agent_run")
        op.drop_index("ix_agent_run_user_id", table_name="agent_run")
        op.drop_table("agent_run")

        op.drop_index("ix_agent_message_thread_id", table_name="agent_message")
        op.drop_table("agent_message")

        op.drop_index("ix_agent_thread_user_id", table_name="agent_thread")
        op.drop_table("agent_thread")

        op.drop_table("mcp_server")

        op.drop_index("ix_agent_tool_reg_mcp_server_id", table_name="agent_tool_reg")
        op.drop_table("agent_tool_reg")

        op.drop_table("agent_definition")

        op.drop_index("ix_autonomy_policy_module", table_name="autonomy_policy")
        op.drop_table("autonomy_policy")

        op.drop_table("model_config")

        with op.batch_alter_table("delegation") as batch_op:
            batch_op.drop_column("updated_at")
            batch_op.drop_column("last_seen_at")
            batch_op.drop_column("max_autonomy")
            batch_op.drop_column("permissions_epoch")
            batch_op.drop_column("thread_id")
    finally:
        if sqlite:
            connection.execute(sa.text("PRAGMA foreign_keys=ON"))
