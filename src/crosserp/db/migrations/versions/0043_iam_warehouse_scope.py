"""新增用户仓库授权表与智能体仓库收窄表。"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from crosserp.db.types import UtcDateTime

revision: str = "0043_iam_warehouse_scope"
down_revision: str | Sequence[str] | None = "0028_role_template_scopes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_warehouse_grant",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.Column("granted_by", sa.Uuid(), nullable=False),
        sa.Column("granted_at", UtcDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"], name="fk_user_warehouse_grant_user_id_app_user"
        ),
        sa.ForeignKeyConstraint(
            ["granted_by"], ["app_user.id"], name="fk_user_warehouse_grant_granted_by_app_user"
        ),
        sa.PrimaryKeyConstraint("user_id", "warehouse_id", name="pk_user_warehouse_grant"),
    )
    op.create_table(
        "agent_warehouse_scope",
        sa.Column("agent_id", sa.String(length=128), nullable=False),
        sa.Column("warehouse_id", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint("agent_id", "warehouse_id", name="pk_agent_warehouse_scope"),
    )


def downgrade() -> None:
    op.drop_table("agent_warehouse_scope")
    op.drop_table("user_warehouse_grant")
