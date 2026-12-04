"""Store job-reported progress alongside queued job state."""

import sqlalchemy as sa
from alembic import op

revision = "20261204_0049"
down_revision = "20261129_0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("reported_progress", sa.Float()))
    op.add_column("jobs", sa.Column("reported_progress_text", sa.String(120)))


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch_op:
        batch_op.drop_column("reported_progress_text")
        batch_op.drop_column("reported_progress")
