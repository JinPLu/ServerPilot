from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from serverpilot.database import Database


def test_migration_upgrade_and_downgrade(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'migration.sqlite3'}", root)
    database.migrate()
    assert {
        "endpoints",
        "endpoint_telemetry_current",
        "endpoint_telemetry_snapshots",
        "gpu_devices",
        "telemetry_current",
        "leases",
        "lease_resources",
        "lease_endpoint_commitments",
        "audit_events",
    }.issubset(
        inspect(database.engine).get_table_names()
    )
    gpu_columns = {column["name"] for column in inspect(database.engine).get_columns("gpu_devices")}
    assert {"present", "absent_at", "cuda_ordinal"}.issubset(gpu_columns)
    endpoint_columns = {
        column["name"] for column in inspect(database.engine).get_columns("endpoints")
    }
    lease_columns = {column["name"] for column in inspect(database.engine).get_columns("leases")}
    assert "keepalive_adapter_id" in endpoint_columns
    assert "workspace_path" in endpoint_columns
    assert "server_group_id" in endpoint_columns
    assert "server_groups" in inspect(database.engine).get_table_names()
    assert "kind" in lease_columns
    assert {"task_ref", "purpose", "constraints_json", "duration_seconds"}.issubset(lease_columns)
    assert "request_id" not in lease_columns
    assert "allocation_requests" not in inspect(database.engine).get_table_names()
    expires_at = next(
        column for column in inspect(database.engine).get_columns("leases")
        if column["name"] == "expires_at"
    )
    assert expires_at["nullable"] is True
    endpoint_telemetry_columns = {
        column["name"]
        for column in inspect(database.engine).get_columns("endpoint_telemetry_current")
    }
    assert {
        "cpu_total_ticks",
        "cpu_idle_ticks",
        "cpu_utilization_pct",
        "cpu_usage_usec",
        "cpu_quota_usec",
        "cpu_period_usec",
        "memory_limit_mib",
        "memory_current_mib",
        "cpu_arch",
        "shm_total_mib",
        "shm_available_mib",
        "disks_json",
        "gpu_driver_version",
        "gpu_interconnect",
    }.issubset(endpoint_telemetry_columns)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src" / "serverpilot" / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)
    command.downgrade(config, "base")
    assert "gpu_devices" not in inspect(database.engine).get_table_names()


def test_backup_and_safe_restore_target(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'source.sqlite3'}", root)
    database.migrate()
    backup = database.backup(tmp_path / "backups" / "snapshot.sqlite3")
    restored = Database.restore_to(backup, tmp_path / "restored.sqlite3")
    assert restored.is_file()
    assert "endpoints" in inspect(Database(f"sqlite:///{restored}", root).engine).get_table_names()


def test_backup_atomically_replaces_prior_output_and_refuses_live_database(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "source.sqlite3"
    database = Database(f"sqlite:///{source}", root)
    database.migrate()
    destination = tmp_path / "backups" / "snapshot.sqlite3"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"incomplete prior backup")

    backup = database.backup(destination)

    assert backup == destination.resolve()
    assert "endpoints" in inspect(Database(f"sqlite:///{backup}", root).engine).get_table_names()
    assert list(destination.parent.glob(f".{destination.name}.*.tmp")) == []
    with pytest.raises(ValueError, match="must differ"):
        database.backup(source)


def test_backup_fsyncs_the_copy_through_a_writable_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'source.sqlite3'}", root)
    database.migrate()
    real_fsync = os.fsync
    writable_regular: list[int] = []

    def recording_fsync(descriptor: int) -> None:
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            if os.name == "posix":
                import fcntl

                access = fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE
                assert access != os.O_RDONLY
            writable_regular.append(descriptor)
        real_fsync(descriptor)

    monkeypatch.setattr("serverpilot.database.os.fsync", recording_fsync)
    backup = database.backup(tmp_path / "backups" / "snapshot.sqlite3")

    assert writable_regular
    assert backup.is_file()


def test_migration_upgrades_existing_schema_to_endpoint_telemetry(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'upgrade.sqlite3'}", root)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src" / "serverpilot" / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)

    command.upgrade(config, "20260719_0002")
    assert "telemetry_current" in inspect(database.engine).get_table_names()
    assert "endpoint_telemetry_current" not in inspect(database.engine).get_table_names()

    command.upgrade(config, "head")
    assert "endpoint_telemetry_current" in inspect(database.engine).get_table_names()
    assert "endpoint_telemetry_snapshots" in inspect(database.engine).get_table_names()
    tables = set(inspect(database.engine).get_table_names())
    assert "workload_profiles" not in tables
    assert "scheduler_targets" not in tables
    assert "resource_providers" not in tables
    endpoint_columns = {
        column["name"] for column in inspect(database.engine).get_columns("endpoints")
    }
    assert "owner_project_id" in endpoint_columns
    assert "workspace_path" in endpoint_columns
    assert not {"lifecycle_state", "enabled"} & endpoint_columns
    gpu_columns = {column["name"] for column in inspect(database.engine).get_columns("gpu_devices")}
    assert {"present", "absent_at", "cuda_ordinal"}.issubset(gpu_columns)
    assert "enabled" not in gpu_columns
    assert "lease_endpoint_commitments" in inspect(database.engine).get_table_names()
    with database.engine.connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one() == ScriptDirectory.from_config(config).get_current_head()


def test_workspace_migration_preserves_legacy_endpoints_without_inventing_paths(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'workspace-upgrade.sqlite3'}", root)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src" / "serverpilot" / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)

    command.upgrade(config, "20260812_0021")
    with database.engine.begin() as connection:
        columns = {
            column["name"] for column in inspect(database.engine).get_columns("endpoints")
        }
        if "workspace_path" in columns:
            connection.execute(text("ALTER TABLE endpoints DROP COLUMN workspace_path"))
        connection.execute(
            text(
                """
                INSERT INTO endpoints (
                    id, host, port, ssh_user, observation_profile,
                    keepalive_policy, labels_json, lifecycle_state, enabled,
                    created_at, updated_at
                ) VALUES (
                    'legacy-endpoint', '127.0.0.1', 2222, 'gpu', 'linux-nvidia',
                    'disabled', '[]', 'active', 1,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            )
        )

    command.upgrade(config, "head")
    with database.engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT id, workspace_path, server_group_id FROM endpoints "
                "WHERE id = 'legacy-endpoint'"
            )
        ).one()
        count = connection.execute(text("SELECT COUNT(*) FROM endpoints")).scalar_one()

    assert row.id == "legacy-endpoint"
    assert row.workspace_path is None
    assert row.server_group_id is None
    assert count == 1


def test_keepalive_persistence_migration_changes_only_active_ownership(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'keepalive-upgrade.sqlite3'}", root)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src" / "serverpilot" / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)
    command.upgrade(config, "20260813_0022")

    with database.engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO projects ("
                "id, display_name, weight, concurrency_limit, enabled, created_at, updated_at"
                ") VALUES "
                "('project-a', 'Project A', 1, 1, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP), "
                "('__serverpilot_keepalive__', 'Keepalive', 1, 1, 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO actors (id, display_name, role, enabled, created_at, updated_at) "
                "VALUES ('__serverpilot_keepalive__', 'Keepalive', 'admin', 1, "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO endpoints ("
                "id, host, port, ssh_user, observation_profile, keepalive_policy, "
                "labels_json, lifecycle_state, enabled, created_at, updated_at"
                ") VALUES ('endpoint-a', '127.0.0.1', 22, 'gpu', 'linux-nvidia', "
                "'idle_keepalive', '[]', 'active', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO gpu_devices ("
                "id, endpoint_id, gpu_uuid, gpu_index, name, total_vram_mib, labels_json, "
                "health, enabled, present, first_seen_at, last_seen_at"
                ") VALUES ('gpu-a', 'endpoint-a', 'GPU-a', 0, 'GPU', 80000, '[]', "
                "'OK', 1, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
        for request_id, actor_id, project_id, priority, state in (
            ("active-request", "__serverpilot_keepalive__", "__serverpilot_keepalive__", "keepalive", "ACTIVE"),
            ("released-request", "__serverpilot_keepalive__", "__serverpilot_keepalive__", "keepalive", "RELEASED"),
            ("workload-request", "__serverpilot_keepalive__", "project-a", "normal", "ACTIVE"),
        ):
            connection.execute(
                text(
                    "INSERT INTO allocation_requests ("
                    "id, actor_id, project_id, auto_activate, task_ref, purpose, "
                    "constraints_json, duration_seconds, state, priority_class, created_at, updated_at"
                    ") VALUES (:id, :actor, :project, 0, :id, :id, '{}', 600, :state, "
                    ":priority, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {
                    "id": request_id,
                    "actor": actor_id,
                    "project": project_id,
                    "state": state,
                    "priority": priority,
                },
            )
        for lease_id, request_id, kind, state, expiry in (
            ("active-keeper", "active-request", "keepalive", "ACTIVE", "2026-08-13 12:00:00"),
            ("released-keeper", "released-request", "keepalive", "RELEASED", "2026-08-13 13:00:00"),
            ("active-workload", "workload-request", "workload", "ACTIVE", "2026-08-13 14:00:00"),
        ):
            connection.execute(
                text(
                    "INSERT INTO leases ("
                    "id, request_id, actor_id, project_id, kind, state, issued_at, expires_at, "
                    "last_heartbeat_at, issued_revision"
                    ") VALUES (:id, :request, '__serverpilot_keepalive__', "
                    ":project, :kind, :state, CURRENT_TIMESTAMP, :expiry, CURRENT_TIMESTAMP, 1)"
                ),
                {
                    "id": lease_id,
                    "request": request_id,
                    "project": "project-a" if kind == "workload" else "__serverpilot_keepalive__",
                    "kind": kind,
                    "state": state,
                    "expiry": expiry,
                },
            )
        connection.execute(
            text(
                "INSERT INTO lease_resources (lease_id, gpu_id, active) "
                "VALUES ('active-keeper', 'gpu-a', 1)"
            )
        )

    command.upgrade(config, "head")
    with database.engine.connect() as connection:
        expiries = dict(
            connection.execute(text("SELECT id, expires_at FROM leases")).all()
        )
        current_columns = {
            column["name"] for column in inspect(database.engine).get_columns("keepalive_current")
        }
        migrated_cuda_ordinal = connection.execute(
            text("SELECT cuda_ordinal FROM gpu_devices WHERE id = 'gpu-a'")
        ).scalar_one()
        folded = dict(
            connection.execute(text("SELECT id, task_ref FROM leases")).all()
        )

    assert expiries["active-keeper"] is None
    assert expiries["released-keeper"] is not None
    assert expiries["active-workload"] is not None
    assert {"expected_pid", "expected_boot_id", "expected_process_started_at"}.issubset(
        current_columns
    )
    assert migrated_cuda_ordinal is None
    # The request row each lease was issued from moved onto the lease itself.
    assert folded == {
        "active-keeper": "active-request",
        "released-keeper": "released-request",
        "active-workload": "workload-request",
    }


def test_scheduler_transport_migration_scrubs_legacy_argv_and_disables_target(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'scheduler-upgrade.sqlite3'}", root)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src" / "serverpilot" / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)

    command.upgrade(config, "20260809_0012")
    with database.engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO scheduler_targets (
                    id, display_name, adapter, connection_json, credential_refs_json,
                    capabilities_json, access_hint, enabled, created_at, updated_at
                ) VALUES (
                    :id, :display_name, :adapter, :connection_json, :credential_refs_json,
                    :capabilities_json, :access_hint, :enabled, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            ),
            {
                "id": "legacy-target",
                "display_name": "Legacy target",
                "adapter": "slurm-command",
                "connection_json": json.dumps(
                    {
                        "command_prefix": ["/tmp/legacy-helper", "--site"],
                        "upload": {"ssh_host": "example.test"},
                    }
                ),
                "credential_refs_json": "{}",
                "capabilities_json": "[\"access-status\"]",
                "access_hint": "reconfigure transport",
                "enabled": True,
            },
        )

    command.upgrade(config, "20260827_0032")
    with database.engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT connection_json, enabled, access_status, access_message "
                "FROM scheduler_targets WHERE id = 'legacy-target'"
            )
        ).one()

    migrated = json.loads(row.connection_json)
    assert "command_prefix" not in migrated
    assert migrated["transport_profile"] == "unconfigured"
    assert migrated["inspection_profile"] == "slurm-basic"
    assert migrated["upload"] == {"ssh_host": "example.test"}
    assert not row.enabled
    assert row.access_status == "unconfigured"
    assert "administrator" in row.access_message

    command.upgrade(config, "head")
    assert "scheduler_targets" not in inspect(database.engine).get_table_names()


def test_migration_uses_packaged_scripts_without_project_tree(tmp_path: Path) -> None:
    database = Database(
        f"sqlite:///{tmp_path / 'packaged.sqlite3'}",
        tmp_path / "no-source-release",
    )

    database.migrate()

    inspector = inspect(database.engine)
    assert "endpoint_telemetry_current" in inspector.get_table_names()
    assert "endpoint_telemetry_snapshots" in inspector.get_table_names()
    gpu_columns = {column["name"] for column in inspector.get_columns("gpu_devices")}
    assert {"present", "absent_at"}.issubset(gpu_columns)


def test_server_group_migration_leaves_legacy_storage_group_untouched(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    database = Database(f"sqlite:///{tmp_path / 'server-group-upgrade.sqlite3'}", root)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src" / "serverpilot" / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)

    command.upgrade(config, "20260822_0031")
    with database.engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO endpoints (
                    id, host, port, ssh_user, workspace_path, observation_profile,
                    keepalive_policy, labels_json, storage_group, lifecycle_state, enabled,
                    created_at, updated_at
                ) VALUES (
                    'legacy-storage', '127.0.0.1', 22, 'gpu', '/srv/legacy', 'linux-nvidia',
                    'disabled', '[]', 'old-nfs-tag', 'active', 1,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                )
                """
            )
        )

    command.upgrade(config, "head")
    inspector = inspect(database.engine)
    assert "server_groups" in inspector.get_table_names()
    with database.engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT storage_group, server_group_id FROM endpoints WHERE id = 'legacy-storage'"
            )
        ).one()
        group_count = connection.execute(text("SELECT COUNT(*) FROM server_groups")).scalar_one()

    assert row.storage_group == "old-nfs-tag"
    assert row.server_group_id is None
    assert group_count == 0


def test_provider_migration_preserves_old_release_handle(service, admin, monkeypatch):
    from serverpilot.models import Endpoint
    from serverpilot.plugins import PluginInfo
    from tests.test_provider_allocations import allocation_fact, claim, request

    plugin = PluginInfo(plugin_id="migration-provider", display_name="Migration provider", schema_version=5,
                        capabilities=("observe", "apply", "release"), path=Path("/not-executed"), source="local",
                        release_granularity="allocation", entry_kind="allocation",
                        limits={"lease_ends": "hard_kill_at_time_limit", "max_lease_seconds": 86400,
                                "apply_max_seconds": 40, "queues": False})
    monkeypatch.setattr("serverpilot.plugins.get_plugin", lambda name, **_: plugin if name == plugin.plugin_id else None)
    service._write(lambda session: setattr(session.get(Endpoint, "endpoint-a"), "observation_profile", plugin.plugin_id))
    monkeypatch.setattr("serverpilot.plugins.apply_plugin", lambda *args, **kwargs: allocation_fact(kwargs["request_id"]))
    lease_id = claim(service, admin, data=request())["lease"]["id"]
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src/serverpilot/migrations"))
    config.set_main_option("sqlalchemy.url", service.database.url)
    command.downgrade(config, "20260903_0038")
    with service.database.engine.connect() as connection:
        legacy = json.loads(connection.execute(text("SELECT constraints_json FROM leases WHERE id=:id"), {"id": lease_id}).scalar_one())
        assert legacy["plugin_allocation"]["allocation_ref"] == "901"
    command.upgrade(config, "head")
    with service.database.engine.connect() as connection:
        saved = connection.execute(text("SELECT * FROM resource_allocations WHERE lease_id=:id"), {"id": lease_id}).mappings().one()
        assert saved["allocation_ref"] == "901"
        assert saved["provider_id"] == "migration-provider"
        assert saved["state"] == "unconfirmed"
        assert json.loads(saved["locations_json"]) == []
    calls = []
    monkeypatch.setattr("serverpilot.plugins.release_plugin", lambda *args, **kwargs: calls.append(kwargs) or {"state": "released"})
    service.release_lease(admin, lease_id, reason="migration test", idempotency_key="release-migrated")
    assert calls == [{"allocation_ref": "901"}]


def test_node_migration_preserves_gpu_and_lease_identity(service, admin):
    from tests.helpers import observation
    from tests.test_service import request_data

    service.ingest_observation(observation(count=1))
    claimed = service.create_request(admin, request_data("node-migration"), idempotency_key="node-migration")
    gpu_ids = claimed["lease"]["gpu_ids"]
    lease_id = claimed["lease"]["id"]
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src/serverpilot/migrations"))
    config.set_main_option("sqlalchemy.url", service.database.url)
    command.downgrade(config, "20260908_0039")
    command.upgrade(config, "head")
    with service.database.engine.connect() as connection:
        devices = connection.execute(text("SELECT id,node_id FROM gpu_devices")).all()
        retained = connection.execute(text("SELECT gpu_id FROM lease_resources WHERE lease_id=:id"), {"id": lease_id}).scalars().all()
    assert devices == [(gpu_ids[0], "self")]
    assert retained == gpu_ids


def test_agent_session_migration_keeps_active_leases_claimable(tmp_path: Path) -> None:
    from serverpilot import models

    path = tmp_path / "sessions.sqlite3"
    database = Database(f"sqlite:///{path}", Path(__file__).resolve().parents[1])
    config = Config()
    config.set_main_option("script_location", str(Path(models.__file__).parent / "migrations"))
    config.set_main_option("sqlalchemy.url", database.url)
    command.upgrade(config, "20260908_0040")
    stale = "2026-01-01 00:00:00.000000"
    with sqlite3.connect(path) as connection:
        for lease_id, released in (("live", None), ("done", stale)):
            connection.execute(
                "INSERT INTO leases (id,actor_id,project_id,kind,task_ref,purpose,constraints_json,"
                "duration_seconds,state,issued_at,last_heartbeat_at,released_at,issued_revision,idle_since) "
                "VALUES (?,'agent','agent','workload','t','t','{}',60,'ACTIVE',?,?,?,1,?)",
                (lease_id, stale, stale, released, stale),
            )
    connection.close()
    command.upgrade(config, "head")
    with database.engine.connect() as connection:
        rows = dict(connection.execute(text("SELECT id,last_heartbeat_at FROM leases")).all())
        owners = connection.execute(text("SELECT owner_session_id,idle_since FROM leases WHERE id='live'")).one()
    assert rows["done"].startswith("2026-01-01")
    assert rows["live"] > stale
    assert tuple(owners) == (None, None)
