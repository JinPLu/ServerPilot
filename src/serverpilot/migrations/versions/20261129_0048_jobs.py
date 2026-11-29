"""Let ServerPilot hold a queue of commands and run each when its cards are free."""
import sqlalchemy as sa
from alembic import op

revision = "20261129_0048"
down_revision = "20261121_0047"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("sequence", sa.Integer(), nullable=False, unique=True),
        sa.Column("batch_id", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.String(128), sa.ForeignKey("actors.id"), nullable=False),
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("task_ref", sa.String(255), nullable=False),
        sa.Column("command", sa.Text(), nullable=False),
        sa.Column("cwd", sa.Text()),
        sa.Column("gpu_min", sa.Integer(), nullable=False),
        sa.Column("gpu_max", sa.Integer(), nullable=False),
        sa.Column("server_group_id", sa.String(128)),
        sa.Column("pinned_endpoint_id", sa.String(128)),
        sa.Column("duration_seconds", sa.Integer()),
        sa.Column("after_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("retries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("lease_id", sa.String(64), sa.ForeignKey("leases.id", ondelete="SET NULL")),
        sa.Column("endpoint_id", sa.String(128)),
        sa.Column("gpu_count", sa.Integer()),
        sa.Column("pid", sa.Integer()),
        sa.Column("boot_id", sa.String(64)),
        sa.Column("start_ticks", sa.BigInteger()),
        sa.Column("log_path", sa.Text()),
        sa.Column("exit_code", sa.Integer()),
        sa.Column("end_reason", sa.String(500)),
        sa.CheckConstraint(
            "state IN ('queued', 'starting', 'running', 'stopping', 'succeeded', 'failed', 'cancelled', 'lost', 'skipped')",
            name="ck_job_state",
        ),
        sa.CheckConstraint("gpu_min >= 1 AND gpu_max >= gpu_min", name="ck_job_gpus"),
    )
    op.create_index("ix_jobs_batch_id", "jobs", ["batch_id"])
    op.create_index("ix_jobs_project_id", "jobs", ["project_id"])
    op.create_index("ix_job_state_sequence", "jobs", ["state", "sequence"])
    op.create_index(
        "uq_active_job_task", "jobs", ["project_id", "task_ref"], unique=True,
        sqlite_where=sa.text("ended_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("jobs")
