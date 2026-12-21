"""Read a page of results in index order and count outcomes without reading commands."""

from alembic import op

revision = "20261221_0052"
down_revision = "20261220_0051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_job_ended_sequence_state", "jobs", ["ended_at", "sequence", "state", "project_id", "actor_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_job_ended_sequence_state", table_name="jobs")
