"""Bind queue edits to observed attempts and persist remote acknowledgement."""

import sqlalchemy as sa
from alembic import op

revision = "20261227_0056"
down_revision = "20261227_0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("queue_revision", sa.Integer(), nullable=False, server_default="1"))
    op.add_column("jobs", sa.Column("pending_edit_json", sa.Text()))
    op.add_column("jobs", sa.Column("control_result", sa.String(40)))
    op.add_column("jobs", sa.Column("offline_ready", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("offline_ready")
        batch.drop_column("control_result")
        batch.drop_column("pending_edit_json")
        batch.drop_column("queue_revision")
