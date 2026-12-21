"""Remember an operator's return before sending the first process signal."""

import sqlalchemy as sa
from alembic import op

revision = "20261221_0053"
down_revision = "20261221_0052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "operator_returns",
        sa.Column("lease_id", sa.String(64), sa.ForeignKey("leases.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("actor_id", sa.String(128), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("key", sa.String(255), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("recover_after", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("actor_id", "key", name="uq_operator_return_request"),
    )


def downgrade() -> None:
    op.drop_table("operator_returns")
