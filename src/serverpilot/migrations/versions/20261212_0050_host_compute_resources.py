"""Store host architecture, /dev/shm, filesystem availability, and GPU metadata."""

import sqlalchemy as sa
from alembic import op

revision = "20261212_0050"
down_revision = "20261204_0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("endpoint_telemetry_current", sa.Column("cpu_arch", sa.String(32)))
    op.add_column("endpoint_telemetry_current", sa.Column("shm_total_mib", sa.Integer()))
    op.add_column("endpoint_telemetry_current", sa.Column("shm_available_mib", sa.Integer()))
    op.add_column("endpoint_telemetry_current", sa.Column("disks_json", sa.Text()))
    op.add_column("endpoint_telemetry_current", sa.Column("gpu_driver_version", sa.String(40)))
    op.add_column("endpoint_telemetry_current", sa.Column("gpu_interconnect", sa.String(16)))


def downgrade() -> None:
    with op.batch_alter_table("endpoint_telemetry_current") as batch_op:
        batch_op.drop_column("gpu_interconnect")
        batch_op.drop_column("gpu_driver_version")
        batch_op.drop_column("disks_json")
        batch_op.drop_column("shm_available_mib")
        batch_op.drop_column("shm_total_mib")
        batch_op.drop_column("cpu_arch")
