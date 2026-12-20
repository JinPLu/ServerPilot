"""Queued jobs run from each server's own queue; the Mac keeps what it last heard."""

import sqlalchemy as sa
from alembic import op

revision = "20261220_0051"
down_revision = "20261212_0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("delivered_hash", sa.String(64)))
    op.add_column("jobs", sa.Column("moving_to", sa.String(128)))
    op.create_table(
        "server_queues",
        sa.Column("endpoint_id", sa.String(128), primary_key=True),
        sa.Column("journal_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("synced_at", sa.DateTime(timezone=True)),
        sa.Column("sync_error", sa.String(500)),
    )


def downgrade() -> None:
    op.drop_table("server_queues")
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_column("moving_to")
        batch_op.drop_column("delivered_hash")
