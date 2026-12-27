"""Unique group names and separate, structured agent guides."""

import unicodedata
from collections import Counter

import sqlalchemy as sa
from alembic import op

revision = "20261227_0054"
down_revision = "20261221_0053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    for table in ("server_groups", "endpoints"):
        # 0001 builds endpoints from the current ORM on fresh installs.
        if "guide_json" not in {c["name"] for c in sa.inspect(connection).get_columns(table)}:
            op.add_column(table, sa.Column("guide_json", sa.Text(), nullable=False, server_default="{}"))

    # Assign no ambiguous old name to any one member of a collision. Membership,
    # queued jobs and active leases continue to reference their original keys.
    rows = connection.execute(sa.text("SELECT id, display_name FROM server_groups ORDER BY id"))
    names = {}
    for key, raw in rows:
        cleaned = "".join(" " if unicodedata.category(c) in {"Cc", "Cf", "Zp", "Zl"} else c for c in raw)
        names[key] = unicodedata.normalize("NFC", cleaned.strip())[:120] or key[:120]
    counts = Counter(name.casefold() for name in names.values())
    used = set(counts)
    for key, name in names.items():
        if counts[name.casefold()] > 1:
            n = 1
            while True:
                suffix = f" ({n})"
                candidate = name[:120 - len(suffix)] + suffix
                if candidate.casefold() not in used:
                    name = candidate
                    used.add(name.casefold())
                    break
                n += 1
        connection.execute(
            sa.text("UPDATE server_groups SET display_name=:name WHERE id=:key"),
            {"name": name, "key": key},
        )
    op.create_index("uq_server_group_name", "server_groups", ["display_name"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_server_group_name", table_name="server_groups")
    for table in ("server_groups", "endpoints"):
        op.drop_column(table, "guide_json")
