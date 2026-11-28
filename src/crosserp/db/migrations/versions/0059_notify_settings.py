"""新增通知订阅集、通知订阅、通知规则与通知渠道 4 张表, 并播种 5 条默认通知规则。"""

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0059_notify_settings"
down_revision: str | Sequence[str] | None = "0058_inv_demand_and_replenish"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEFAULT_NOTIFY_RULES: tuple[tuple[UUID, str, bool, str], ...] = (
    (
        UUID("00000000-0000-4000-8000-000000005901"),
        "approval.decided",
        True,
        "info",
    ),
    (
        UUID("00000000-0000-4000-8000-000000005902"),
        "inventory_alert.triggered",
        True,
        "warning",
    ),
    (
        UUID("00000000-0000-4000-8000-000000005903"),
        "order_exception.opened",
        True,
        "warning",
    ),
    (
        UUID("00000000-0000-4000-8000-000000005904"),
        "replenishment_plan.ready",
        True,
        "info",
    ),
    (
        UUID("00000000-0000-4000-8000-000000005905"),
        "rfq.sent",
        True,
        "info",
    ),
)


def upgrade() -> None:
    op.create_table(
        "notify_subscription_set",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("list_version", sa.Integer(), nullable=False),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["app_user.id"],
            name="fk_notify_subscription_set_user_id_app_user",
        ),
        sa.PrimaryKeyConstraint("user_id", name="pk_notify_subscription_set"),
    )

    op.create_table(
        "notify_subscription",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "channel IN ('in_app')",
            name="ck_notify_subscription_channel",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["app_user.id"],
            name="fk_notify_subscription_user_id_app_user",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_notify_subscription"),
        sa.UniqueConstraint(
            "user_id",
            "event_type",
            "channel",
            name="uq_notify_subscription_user_event_channel",
        ),
    )
    op.create_index("ix_notify_subscription_user_id", "notify_subscription", ["user_id"])

    op.create_table(
        "notify_rule",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("min_severity", sa.String(length=16), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "min_severity IS NULL OR min_severity IN ('info', 'warning')",
            name="ck_notify_rule_min_severity",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_notify_rule"),
        sa.UniqueConstraint("event_type", name="uq_notify_rule_event_type"),
    )

    rule_table = sa.table(
        "notify_rule",
        sa.column("id", sa.Uuid()),
        sa.column("event_type", sa.String(length=128)),
        sa.column("enabled", sa.Boolean()),
        sa.column("min_severity", sa.String(length=16)),
        sa.column("provenance_json", sa.JSON()),
        sa.column("version", sa.Integer()),
        sa.column("created_at", UtcDateTime()),
        sa.column("updated_at", UtcDateTime()),
    )
    now = datetime(2026, 11, 28, 0, 0, tzinfo=UTC)
    op.bulk_insert(
        rule_table,
        [
            {
                "id": rule_id,
                "event_type": event_type,
                "enabled": enabled,
                "min_severity": min_severity,
                "provenance_json": {"actorType": "system", "actionId": "NotifyRule.seed"},
                "version": 1,
                "created_at": now,
                "updated_at": now,
            }
            for rule_id, event_type, enabled, min_severity in DEFAULT_NOTIFY_RULES
        ],
    )

    op.create_table(
        "notify_channel",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("plugin", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("endpoint_url", sa.String(length=500), nullable=True),
        sa.Column("address", sa.String(length=320), nullable=True),
        sa.Column("app_id", sa.String(length=128), nullable=True),
        sa.Column("secret_digest", sa.String(length=128), nullable=True),
        sa.Column("last_tested_at", UtcDateTime(), nullable=True),
        sa.Column("last_test_delivery", sa.String(length=32), nullable=True),
        sa.Column("provenance_json", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", UtcDateTime(), nullable=False),
        sa.Column("updated_at", UtcDateTime(), nullable=False),
        sa.CheckConstraint(
            "plugin IN ('feishu', 'wecom', 'dingtalk', 'email', 'webhook')",
            name="ck_notify_channel_plugin",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_notify_channel"),
    )
    op.create_index("ix_notify_channel_plugin", "notify_channel", ["plugin"])
    op.create_index("ix_notify_channel_enabled", "notify_channel", ["enabled"])


def downgrade() -> None:
    op.drop_index("ix_notify_channel_enabled", table_name="notify_channel")
    op.drop_index("ix_notify_channel_plugin", table_name="notify_channel")
    op.drop_table("notify_channel")

    op.drop_table("notify_rule")

    op.drop_index("ix_notify_subscription_user_id", table_name="notify_subscription")
    op.drop_table("notify_subscription")

    op.drop_table("notify_subscription_set")
