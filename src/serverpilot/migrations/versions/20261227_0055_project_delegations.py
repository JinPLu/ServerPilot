"""Track project limits and offline queue budgets until confirmed."""

import sqlalchemy as sa
from alembic import op

revision = "20261227_0055"
down_revision = "20261227_0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project_delegations",
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("group_ids_json", sa.Text(), nullable=False),
        sa.Column("max_gpus", sa.Integer()),
        sa.Column("allow_queue", sa.Boolean(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
    )
    op.add_column("jobs", sa.Column("authorized_once", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("server_queues", sa.Column("limits_json", sa.Text(), nullable=False, server_default="{}"))
    op.add_column("server_queues", sa.Column("limits_version", sa.String(32)))


def downgrade() -> None:
    op.drop_column("server_queues", "limits_version")
    op.drop_column("server_queues", "limits_json")
    op.drop_column("jobs", "authorized_once")
    op.drop_table("project_delegations")
