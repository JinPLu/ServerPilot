from __future__ import annotations

import json
import os
import plistlib
import re
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from serverpilot import API_CAPABILITIES, __version__, cli, daemon, mcp_server
from serverpilot.daemon import (
    DaemonConfig,
    DaemonError,
    MacOSDaemonManager,
    daemon_instance_id,
    probe_live,
    probe_ready,
    render_launch_agent,
    resolve_daemon_config,
)

pytestmark = pytest.mark.skipif(
    os.name != "posix",
    reason="the managed daemon is a macOS LaunchAgent and needs os.getuid and fcntl locks",
)


def desktop_swift_source(project_root: Path) -> str:
    """Every Swift file the app is built from, concatenated.

    These checks are about what the app's code does, not about which file it
    lives in. Naming one file made them break the moment the largest one was
    split by screen, which is a refactor they have no stake in.
    """

    sources = sorted((project_root / "desktop").glob("*.swift"))
    assert sources, "no desktop Swift sources found"
    return "\n".join(path.read_text(encoding="utf-8") for path in sources)


def _config(tmp_path: Path) -> DaemonConfig:
    executable = tmp_path / "bin" / "serverpilot"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    data_dir = tmp_path / "Application Support" / "ServerPilot"
    return DaemonConfig(
        base_url="http://127.0.0.1:8787",
        host="127.0.0.1",
        port=8787,
        data_dir=data_dir,
        database_path=data_dir / "state/serverpilot.sqlite3",
        inventory_path=data_dir / "inventory.yaml",
        plist_path=tmp_path / "Library/LaunchAgents/local.serverpilot.daemon.plist",
        log_dir=tmp_path / "Library/Logs/ServerPilot",
        lock_path=data_dir / "daemon.ensure.lock",
        executable=executable,
    )


def test_resolve_daemon_config_uses_application_support_and_the_one_installed_executable(
    tmp_path: Path,
) -> None:
    executable = tmp_path / ".local/share/uv/tools/serverpilot/bin/serverpilot"
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)

    config = resolve_daemon_config(
        {
            "HOME": str(tmp_path),
            "SERVERPILOT_URL": "http://127.0.0.1:8787",
            "SERVERPILOT_DATA_DIR": str(tmp_path / "ignored-data"),
            "SERVERPILOT_DATABASE_PATH": str(tmp_path / "ignored.sqlite3"),
            "SERVERPILOT_INVENTORY": str(tmp_path / "ignored.yaml"),
        }
    )

    assert config.data_dir == tmp_path / "Library/Application Support/ServerPilot"
    assert config.database_path == config.data_dir / "state/serverpilot.sqlite3"
    assert config.inventory_path == config.data_dir / "inventory.yaml"
    assert config.executable == executable.resolve()


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8787",
        "http://10.20.0.10:8787",
        "http://127.0.0.1:8787/api",
        "http://user:secret@127.0.0.1:8787",
    ],
)
def test_resolve_daemon_config_rejects_non_loopback_or_ambiguous_urls(
    tmp_path: Path,
    url: str,
) -> None:
    with pytest.raises(DaemonError):
        resolve_daemon_config(
            {
                "HOME": str(tmp_path),
                "SERVERPILOT_URL": url,
            }
        )


def test_launch_agent_owns_one_loopback_server_and_preserves_paths(tmp_path: Path) -> None:
    config = _config(tmp_path)
    payload = plistlib.loads(render_launch_agent(config))

    assert payload["Label"] == "local.serverpilot.daemon"
    assert payload["WorkingDirectory"] == str(config.data_dir)
    assert payload["RunAtLoad"] is True
    assert payload["KeepAlive"] == {"SuccessfulExit": False}
    assert payload["ProcessType"] == "Standard"
    arguments = payload["ProgramArguments"]
    assert arguments[0] == str(config.executable)
    assert arguments[1:] == [
        "serve",
        "--db",
        str(config.database_path),
        "--inventory",
        str(config.inventory_path),
        "--host",
        "127.0.0.1",
        "--port",
        "8787",
        "--daemon-instance-id",
        daemon_instance_id(config),
    ]


def test_ready_probe_requires_exact_daemon_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    payload = {
        "status": "ready",
        "database_ready": True,
        "inventory_readable": True,
        "single_writer": True,
        "daemon_instance_id": "some-other-process",
    }
    monkeypatch.setattr(daemon, "_probe_json", lambda *_args, **_kwargs: payload)

    with pytest.raises(DaemonError, match="not the installed"):
        probe_ready(config)

    payload["daemon_instance_id"] = daemon_instance_id(config)
    assert probe_ready(config) == payload


def test_expected_capabilities_track_the_public_api_surface() -> None:
    assert frozenset(API_CAPABILITIES) == daemon.EXPECTED_CAPABILITIES
    assert "server_group_crud" in daemon.EXPECTED_CAPABILITIES


def test_live_probe_rejects_daemon_missing_current_runtime_capability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "capabilities": ["instant_claims"],
        },
    )

    with pytest.raises(DaemonError, match="incompatible ServerPilot service"):
        probe_live(config)


def test_live_probe_requires_recent_telemetry_average_capability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    capabilities = sorted(daemon.EXPECTED_CAPABILITIES - {"telemetry_recent_averages"})
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "capabilities": capabilities,
        },
    )

    with pytest.raises(DaemonError, match="incompatible ServerPilot service"):
        probe_live(config)


def test_live_probe_requires_endpoint_delete_capability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    capabilities = sorted(daemon.EXPECTED_CAPABILITIES - {"endpoint_delete"})
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "capabilities": capabilities,
        },
    )

    with pytest.raises(DaemonError, match="incompatible ServerPilot service"):
        probe_live(config)


def test_live_probe_rejects_stale_release_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "version": "1.9.0",
            "capabilities": sorted(daemon.EXPECTED_CAPABILITIES),
        },
    )

    with pytest.raises(DaemonError, match="running ServerPilot 1.9.0"):
        probe_live(config)


def test_ensure_restarts_when_daemon_only_missing_endpoint_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    config.plist_path.parent.mkdir(parents=True)
    config.plist_path.write_bytes(b"plist")
    manager = MacOSDaemonManager(config)
    capabilities = sorted(daemon.EXPECTED_CAPABILITIES - {"endpoint_delete"})
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "capabilities": capabilities,
        },
    )
    started: list[bool] = []
    monkeypatch.setattr(manager, "_loaded", lambda: True)
    monkeypatch.setattr(manager, "_bootout_legacy_if_loaded", lambda: None)
    monkeypatch.setattr(manager, "_install_locked", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(manager, "start", lambda **_kwargs: started.append(True))
    monkeypatch.setattr(manager, "status", lambda: {"restarted": True})

    result = manager.ensure()

    assert started == [True]
    assert result["restarted"] is True


def test_ensure_restarts_when_running_version_does_not_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    config.plist_path.parent.mkdir(parents=True)
    config.plist_path.write_bytes(b"plist")
    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "version": "1.9.0",
            "capabilities": sorted(daemon.EXPECTED_CAPABILITIES),
        },
    )
    started: list[bool] = []
    monkeypatch.setattr(manager, "_loaded", lambda: True)
    monkeypatch.setattr(manager, "_bootout_legacy_if_loaded", lambda: None)
    monkeypatch.setattr(manager, "_install_locked", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(manager, "start", lambda **_kwargs: started.append(True))
    monkeypatch.setattr(manager, "status", lambda: {"restarted": True})

    result = manager.ensure()

    assert started == [True]
    assert result["restarted"] is True


def test_install_migrates_inventory_and_database_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    source_root = tmp_path / "source"
    (source_root / "configs").mkdir(parents=True)
    (source_root / "state").mkdir()
    inventory_text = "schema_version: 1\nprojects: []\nendpoints: []\n"
    (source_root / "configs/inventory.yaml").write_text(
        inventory_text,
        encoding="utf-8",
    )
    with sqlite3.connect(source_root / "state/serverpilot.sqlite3") as connection:
        connection.execute("CREATE TABLE proof (value TEXT NOT NULL)")
        connection.execute("INSERT INTO proof VALUES ('preserved')")

    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(manager, "_loaded", lambda: False)

    first = manager.install(source_root, start=False)
    second = manager.install(source_root, start=False)

    assert first["migrated_inventory"] is True
    assert first["migrated_database"] is True
    assert second["migrated_inventory"] is False
    assert second["migrated_database"] is False
    with sqlite3.connect(config.database_path) as connection:
        assert connection.execute("SELECT value FROM proof").fetchone() == ("preserved",)
    assert config.inventory_path.read_text(encoding="utf-8") == inventory_text
    assert config.plist_path.is_file()


def test_install_migrates_legacy_application_support_without_removing_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    legacy_root = config.data_dir.parent / "GPU Broker"
    (legacy_root / "state").mkdir(parents=True)
    inventory_text = "schema_version: 1\nprojects: []\nendpoints: []\n"
    legacy_inventory = legacy_root / "inventory.yaml"
    legacy_inventory.write_text(inventory_text, encoding="utf-8")
    legacy_database = legacy_root / "state/gpu-broker.sqlite3"
    with sqlite3.connect(legacy_database) as connection:
        connection.execute("CREATE TABLE proof (value TEXT NOT NULL)")
        connection.execute("INSERT INTO proof VALUES ('legacy-preserved')")

    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(manager, "_loaded", lambda: False)

    result = manager.install(start=False)

    assert result["migrated_inventory"] is True
    assert result["migrated_database"] is True
    assert legacy_inventory.read_text(encoding="utf-8") == inventory_text
    assert legacy_database.is_file()
    with sqlite3.connect(config.database_path) as connection:
        assert connection.execute("SELECT value FROM proof").fetchone() == (
            "legacy-preserved",
        )


def test_install_boots_out_exact_legacy_launchd_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    source_root = tmp_path / "source"
    (source_root / "configs").mkdir(parents=True)
    (source_root / "configs/inventory.yaml").write_text(
        "schema_version: 1\nprojects: []\nendpoints: []\n",
        encoding="utf-8",
    )
    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(manager, "_loaded", lambda: False)
    calls: list[tuple[str, ...]] = []
    legacy_loaded = True

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_launchctl(*arguments: str, **_kwargs: object) -> Result:
        nonlocal legacy_loaded
        calls.append(arguments)
        if arguments == ("print", manager.legacy_service_target):
            result = Result()
            result.returncode = 0 if legacy_loaded else 1
            return result
        if arguments == ("bootout", manager.legacy_service_target):
            legacy_loaded = False
        return Result()

    monkeypatch.setattr(manager, "_launchctl", fake_launchctl)

    manager.install(source_root, start=False)

    assert ("bootout", f"gui/{daemon.os.getuid()}/local.gpu-broker.daemon") in calls


def test_invalid_inventory_is_never_published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    source_root = tmp_path / "source"
    (source_root / "configs").mkdir(parents=True)
    (source_root / "configs/inventory.yaml").write_text("projects: [", encoding="utf-8")
    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(manager, "_loaded", lambda: False)

    with pytest.raises(DaemonError, match="inventory is invalid"):
        manager.install(source_root, start=False)

    assert not config.inventory_path.exists()


def test_ensure_is_noop_when_compatible_service_is_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    manager = MacOSDaemonManager(config)
    calls: list[tuple[str, ...]] = []
    legacy_loaded = True

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_launchctl(*arguments: str, **_kwargs: object) -> Result:
        nonlocal legacy_loaded
        calls.append(arguments)
        result = Result()
        if arguments == ("print", manager.legacy_service_target):
            result.returncode = 0 if legacy_loaded else 1
        elif arguments == ("bootout", manager.legacy_service_target):
            legacy_loaded = False
        return result

    monkeypatch.setattr(manager, "_launchctl", fake_launchctl)
    monkeypatch.setattr(
        daemon,
        "probe_live",
        lambda _config: {
            "status": "live",
            "schema_version": "v1",
            "version": __version__,
            "capabilities": list(daemon.EXPECTED_CAPABILITIES),
        },
    )
    monkeypatch.setattr(
        daemon,
        "probe_ready",
        lambda _config: {
            "status": "ready",
            "database_ready": True,
            "inventory_readable": True,
            "single_writer": True,
            "daemon_instance_id": daemon_instance_id(config),
            "process_id": 4242,
        },
    )
    monkeypatch.setattr(manager, "_loaded", lambda: True)
    monkeypatch.setattr(manager, "_launchd_pid", lambda: 4242)
    monkeypatch.setattr(
        manager,
        "start",
        lambda: pytest.fail("healthy ensure must not restart the daemon"),
    )

    result = manager.ensure()

    assert result["live"] is True
    assert result["ready"] is True
    assert not config.lock_path.exists()
    assert ("bootout", f"gui/{daemon.os.getuid()}/local.gpu-broker.daemon") in calls


def test_ensure_rejects_matching_identity_from_non_launchd_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(
        daemon,
        "probe_live",
        lambda _config: {
            "status": "live",
            "schema_version": "v1",
            "capabilities": ["instant_claims", "endpoint_conflict_cleanup"],
        },
    )
    monkeypatch.setattr(
        daemon,
        "probe_ready",
        lambda _config: {
            "status": "ready",
            "database_ready": True,
            "inventory_readable": True,
            "single_writer": True,
            "daemon_instance_id": daemon_instance_id(config),
            "process_id": 9001,
        },
    )
    monkeypatch.setattr(manager, "_launchd_pid", lambda: None)
    monkeypatch.setattr(manager, "_loaded", lambda: False)

    with pytest.raises(DaemonError, match="not served by"):
        manager.ensure()


def test_probe_owned_ready_accepts_direct_pyinstaller_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    manager = MacOSDaemonManager(config)
    ready = {
        "status": "ready",
        "database_ready": True,
        "inventory_readable": True,
        "single_writer": True,
        "daemon_instance_id": daemon_instance_id(config),
        "process_id": 9001,
    }
    monkeypatch.setattr(daemon, "probe_live", lambda _config: {"status": "live"})
    monkeypatch.setattr(daemon, "probe_ready", lambda _config: ready)
    monkeypatch.setattr(manager, "_launchd_pid", lambda: 4242)
    monkeypatch.setattr(manager, "_parent_process_id", lambda process_id: 4242)

    assert manager._probe_owned_ready() == ready


def test_probe_owned_ready_rejects_unrelated_child_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(daemon, "probe_live", lambda _config: {"status": "live"})
    monkeypatch.setattr(
        daemon,
        "probe_ready",
        lambda _config: {
            "status": "ready",
            "database_ready": True,
            "inventory_readable": True,
            "single_writer": True,
            "daemon_instance_id": daemon_instance_id(config),
            "process_id": 9001,
        },
    )
    monkeypatch.setattr(manager, "_launchd_pid", lambda: 4242)
    monkeypatch.setattr(manager, "_parent_process_id", lambda process_id: 8123)

    with pytest.raises(DaemonError, match="not served by"):
        manager._probe_owned_ready()


def _message(output: str) -> str:
    """Reduce a Click error box to its words.

    Rich styles an option name from the inside, so with colour enabled the raw
    output holds escapes between the two dashes of `--db`. Those have to be
    removed rather than replaced by a space, or the sentence reads `- -db`. The
    box also wraps the message to a terminal width that differs between a
    developer's terminal and CI, so its borders become separators.
    """

    plain = re.sub(r"\x1b\[[0-9;]*m", "", output)
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", plain).split())


def test_serve_rejects_daemon_identity_for_alternate_paths(tmp_path: Path) -> None:
    config = _config(tmp_path)
    alternate_inventory = tmp_path / "alternate.yaml"
    alternate_inventory.write_text(
        "schema_version: 1\nprojects: []\nendpoints: []\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(
        cli.app,
        [
            "serve",
            "--db",
            str(tmp_path / "alternate.sqlite3"),
            "--inventory",
            str(alternate_inventory),
            "--daemon-instance-id",
            daemon_instance_id(config),
        ],
    )

    assert result.exit_code == 2
    assert "does not match --db and --inventory" in _message(result.output)


def test_ensure_rejects_foreign_service_without_owned_launch_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(
        daemon,
        "probe_live",
        lambda _config: {
            "status": "live",
            "schema_version": "v1",
            "capabilities": ["instant_claims"],
        },
    )
    monkeypatch.setattr(
        daemon,
        "probe_ready",
        lambda _config: (_ for _ in ()).throw(
            DaemonError("not the installed daemon")
        ),
    )
    monkeypatch.setattr(manager, "_loaded", lambda: False)

    with pytest.raises(DaemonError, match="not the installed daemon"):
        manager.ensure()


def test_start_does_not_kick_the_job_launchd_just_spawned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RunAtLoad already started it, and launchd throttles a respawn.

    Killing the process bootstrap just spawned costs the throttle interval,
    ten seconds during which the app has no daemon to talk to. That was the
    difference between a three-second and a twenty-one-second cold start.
    """

    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    config.plist_path.parent.mkdir(parents=True)
    config.plist_path.write_bytes(b"plist")
    manager = MacOSDaemonManager(config)
    calls: list[tuple[str, ...]] = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_launchctl(*arguments: str, **_kwargs: object) -> Result:
        calls.append(arguments)
        return Result()

    monkeypatch.setattr(manager, "_launchctl", fake_launchctl)
    monkeypatch.setattr(manager, "_loaded", lambda: False)
    monkeypatch.setattr(manager, "_probe_owned_ready", lambda: {"status": "ready"})

    manager.start()

    assert [arguments[0] for arguments in calls] == ["bootstrap"]


def test_start_restarts_a_loaded_daemon_that_stopped_answering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forced restart is still the recovery path for a hung daemon."""

    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    config.plist_path.parent.mkdir(parents=True)
    config.plist_path.write_bytes(b"plist")
    manager = MacOSDaemonManager(config)
    calls: list[tuple[str, ...]] = []

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_launchctl(*arguments: str, **_kwargs: object) -> Result:
        calls.append(arguments)
        return Result()

    probes = iter([DaemonError("not answering"), {"status": "ready"}])

    def fake_probe() -> dict[str, object] | None:
        outcome = next(probes)
        if isinstance(outcome, DaemonError):
            raise outcome
        return outcome

    monkeypatch.setattr(manager, "_launchctl", fake_launchctl)
    monkeypatch.setattr(manager, "_loaded", lambda: True)
    monkeypatch.setattr(manager, "_probe_owned_ready", fake_probe)

    manager.start()

    assert ("kickstart", "-k", manager.service_target) in calls
    assert not any(arguments[0] == "bootstrap" for arguments in calls)


def test_uninstall_preserves_plist_when_launchctl_cannot_unload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "darwin")
    config = _config(tmp_path)
    config.plist_path.parent.mkdir(parents=True)
    config.plist_path.write_bytes(render_launch_agent(config))
    manager = MacOSDaemonManager(config)
    monkeypatch.setattr(manager, "_loaded", lambda: True)

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "operation failed"

    monkeypatch.setattr(manager, "_launchctl", lambda *_args, **_kwargs: Failed())
    ticks = iter((0.0, 4.0))
    monkeypatch.setattr(daemon.time, "monotonic", lambda: next(ticks))

    with pytest.raises(DaemonError, match="did not unload"):
        manager.uninstall()

    assert config.plist_path.is_file()


def test_mcp_builds_its_rest_client_for_the_calling_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class FakeClient:
        pass

    monkeypatch.setattr(
        mcp_server,
        "ensure_broker_ready_for_mcp",
        lambda: calls.append("ensure"),
    )
    monkeypatch.setattr(
        mcp_server.BrokerClient,
        "from_env",
        lambda *, actor=None: calls.append(f"client:{actor}") or FakeClient(),
    )

    assert isinstance(mcp_server._session_client("agent-a"), FakeClient)
    assert calls == ["client:agent-a"]


def test_macos_gui_no_longer_owns_or_terminates_server_process() -> None:
    source = desktop_swift_source(Path(__file__).resolve().parents[1])

    assert '"daemon", "ensure", "--source-root"' in source
    health_check = source.split("private func healthCheck", maxsplit=1)[1].split(
        "private func ensureDaemon", maxsplit=1
    )[0]
    assert 'info.capabilities.contains("endpoint_delete")' in health_check
    assert "危险操作" in source
    assert "从 ServerPilot 移除…" in source
    assert "onRemoved()" in source
    launch_body = source.split(
        "func applicationDidFinishLaunching", maxsplit=1
    )[1].split("func applicationShouldTerminate", maxsplit=1)[0]
    assert "ensureDaemon()" in launch_body
    assert "connectOrStartServer()" not in launch_body
    for forbidden in (
        "serverProcess",
        "process.terminate()",
        '"serve", "--db"',
        "startServer(executable:",
    ):
        assert forbidden not in source


def test_macos_gui_uses_installed_cli_not_bundled_runtime() -> None:
    source = desktop_swift_source(Path(__file__).resolve().parents[1])
    build_script = (
        Path(__file__).resolve().parents[1] / "desktop" / "build-macos-app.sh"
    ).read_text(encoding="utf-8")
    verify_script = (
        Path(__file__).resolve().parents[1] / "desktop" / "verify-macos-app.sh"
    ).read_text(encoding="utf-8")

    assert "ServerPilotRuntime" not in source
    assert "SERVERPILOT_DAEMON_EXECUTABLE" not in source
    assert 'environment["SERVERPILOT_CLI"]' in source
    assert "uv tool install --force ." in source
    assert 'appendingPathComponent("configs/inventory.yaml")' in source
    assert "pyinstaller" not in build_script
    assert "ServerPilotRuntime" not in build_script
    assert "DESKTOP_FIXTURES" not in build_script
    assert "UserNotifications" not in build_script
    assert "local.gpu-broker.desktop" not in build_script
    assert "Fixtures" not in build_script
    assert "ServerPilotRuntime" in verify_script
    assert "must not bundle ServerPilotRuntime" in verify_script
    assert "must not bundle Fixtures" in verify_script
    backend_entry = (
        Path(__file__).resolve().parents[1] / "desktop" / "backend_main.py"
    )
    assert not backend_entry.exists()


def test_macos_gui_defaults_to_low_composition_surfaces() -> None:
    project_root = Path(__file__).resolve().parents[1]
    window_source = desktop_swift_source(project_root)
    support_source = (project_root / "desktop" / "AppSupport.swift").read_text(
        encoding="utf-8"
    )

    launch_body = window_source.split(
        "func applicationDidFinishLaunching", maxsplit=1
    )[1].split("func applicationShouldTerminate", maxsplit=1)[0]
    assert "createdWindow.backgroundColor = .windowBackgroundColor" in launch_body
    assert "createdWindow.isOpaque = true" in launch_body
    assert "createdWindow.appearance = NSAppearance(named: .aqua)" not in launch_body

    ambient_body = support_source.split("struct AmbientBackground", maxsplit=1)[
        1
    ].split("struct SoftButtonStyle", maxsplit=1)[0]
    for forbidden in ("Image(", ".blur(", ".blendMode(", ".regularMaterial"):
        assert forbidden not in ambient_body
    assert "DesignTokens.page" in ambient_body

    sidebar_body = window_source.split("struct AppSidebar", maxsplit=1)[
        1
    ].split("struct SidebarSelection", maxsplit=1)[0]
    toolbar_body = window_source.split("struct AppToolbar", maxsplit=1)[
        1
    ].split("struct NoticeBanner", maxsplit=1)[0]
    # The sidebar is the system's own column, so its material is the OS's; anything
    # carrying data stays opaque and legible.
    assert "NavigationSplitView(columnVisibility: .constant(.all))" in window_source
    assert "VisualEffect" not in sidebar_body
    assert "VisualEffect" not in toolbar_body
    assert ".regularMaterial" not in sidebar_body
    assert ".regularMaterial" not in toolbar_body
    assert "DESKTOP_FIXTURES" not in window_source
    assert "SERVERPILOT_DESKTOP_FIXTURE" not in window_source
    assert "static let interaction = Color(nsColor: .controlAccentColor)" in support_source
    assert "static let cpu = mutedInk" in support_source
    assert "static let memory = mutedInk" in support_source
    assert "static let gpu = mutedInk" in support_source
    assert "static let network = mutedInk" in support_source
    for forbidden_accent in (".systemTeal", ".systemIndigo", ".systemBlue"):
        assert forbidden_accent not in support_source

    resources_body = window_source.split(
        "struct ResourcesDashboard", maxsplit=1
    )[1].split("struct FilterChip", maxsplit=1)[0]
    assert ".regularMaterial" not in resources_body
    # Each group is its own card, not a stack of white bands.
    assert "background(DesignTokens.surface)" not in resources_body
    assert ".fill(DesignTokens.surface)" in resources_body


def test_macos_resource_split_preserves_readable_endpoint_rows_when_narrow() -> None:
    project_root = Path(__file__).resolve().parents[1]
    dashboard_source = desktop_swift_source(project_root)

    # The endpoint list is a table, because the page's job is comparing four
    # pressures across machines and only a column lets the eye do that.  Narrow
    # widths fold columns from the right instead of dropping to a compact row
    # variant, and the address lane keeps a floor no tier may cross.
    table_layout = dashboard_source.split(
        "enum EndpointTableLayout", maxsplit=1
    )[1].split("struct EndpointTableDivider", maxsplit=1)[0]
    assert "static let addressLane: CGFloat = 200" in table_layout
    assert "static func tier(width: CGFloat, columns: Set<EndpointColumn>) -> Tier" in table_layout
    for tier in ("case wide", "case medium", "case compact"):
        assert tier in table_layout, tier
    # Folding is allowed only for the two columns whose facts are also in the
    # tooltip and the detail sheet.  A metric column goes only if a person hides it.
    assert "var showsGPUModel: Bool" in table_layout
    assert "var showsAssignment: Bool" in table_layout
    assert "showsPressure" not in table_layout
    assert "widths.append(pressureWidth)" in table_layout

    assert "EndpointTableLayout.tier(" in dashboard_source
    assert "LazyVStack(spacing: EndpointTableLayout.groupSpacing)" in dashboard_source
    # One scroller for the fleet: a group is as long as it is, and the table
    # fills the window.  A cap per group left half a window empty beside a list
    # that had to be scrolled.
    assert "sectionRowCount" not in dashboard_source
    assert "group-scroll-" not in dashboard_source

    # Every metric the header sorts by is drawn the same way in the row: a
    # percentage and a bar.  A number without a bar cannot be compared down a
    # column, and four metrics drawn two ways read as two classes of fact.
    header_body = dashboard_source.split(
        "struct EndpointTableHeader", maxsplit=1
    )[1].split("struct TablePressureCell", maxsplit=1)[0]
    for key in (
        ".id",
        ".assignment",
        ".gpuModel",
        ".availableGPU",
        ".gpuUtilization",
        ".gpuMemory",
        ".cpuLoad",
        ".memory",
    ):
        assert f"header({key}," in header_body, key
    # Sortable headers used to be unnamed to assistive technology.
    assert 'accessibilityLabel("按\\(key.label)排序")' in header_body

    row_body = dashboard_source.split(
        "struct EndpointTableRow", maxsplit=1
    )[1].split("struct PressureMeter", maxsplit=1)[0]
    for label in (
        'label: "GPU 利用率"',
        'label: "显存占用率"',
        'label: "CPU 负载"',
        'label: "内存占用率"',
    ):
        assert label in row_body, label
    assert row_body.count("TablePressureCell(") == 4
    # The demotion that left CPU and memory as bare numbers must not come back.
    assert "emphasised" not in dashboard_source

    # Static hardware inventory, peak temperature and the remote workspace path
    # are detail-sheet facts, not row facts.  They are asserted absent from the
    # row and present in the sheet so the split cannot drift back by accident.
    detail_body = dashboard_source.split(
        "struct ServerDetailSheet", maxsplit=1
    )[1].split("struct GPUMemoryGlyph", maxsplit=1)[0]
    for fact in ("CPU 核数", "内存总量", "最高温度", "远端工作区"):
        assert fact in detail_body, fact
        assert fact not in row_body, fact
    # The split runs both ways: a fact already carried by the row must not be
    # restated in the sheet.  A host card that repeats the row's load and model
    # makes the reader compare the same number against itself.
    for repeated in ("CPU 负载", "内存占用率", "GPU 型号"):
        assert repeated not in detail_body, repeated
    # Absolute VRAM is not lost by leaving the host card; it belongs to the card
    # of the GPU it describes, next to that GPU's ring and percentage.
    gpu_grid_body = dashboard_source.split(
        "struct ServerGPUMemoryStatusGrid", maxsplit=1
    )[1].split("struct GPUDetailSheet", maxsplit=1)[0]
    assert "memoryLabel" in gpu_grid_body
    assert "显存合计" not in dashboard_source
    # A row prints two lines, so everything it drops stays reachable
    # through the hover tooltip.  Bulk removal borrows the hover text to say
    # what a click does there; outside that mode the row tooltip is the help.
    assert "private var tooltip: String" in row_body
    assert ".help(removalMark == nil ? tooltip :" in row_body


def test_macos_task_page_lists_leases_without_claiming_a_tasks_own_telemetry() -> None:
    project_root = Path(__file__).resolve().parents[1]
    usage_source = (
        project_root / "desktop" / "ResourceUsageDashboard.swift"
    ).read_text(encoding="utf-8")
    window_source = desktop_swift_source(project_root)

    assert "ResourceUsageDashboard(store: store)" in window_source
    assert "ClaimSheet" not in window_source
    assert "LeaseReassignmentSheet" not in window_source
    # The page reads leases and the job queue, nothing older.
    assert "store.snapshot.leases" in usage_source
    assert "store.snapshot.jobs" in usage_source
    assert "LaneTimeline(store: store" in usage_source
    assert "snapshot.requests" not in usage_source
    assert "snapshot.resourceClaims" not in usage_source
    # A held task with nothing running is what a person can act on, so it leads.
    assert usage_source.index('section("需要留意"') < usage_source.index('section("运行中的任务"')
    assert '$0.runtimeState != "RUNNING"' in usage_source
    # The line belongs to the server: nothing measures one task's own share.
    assert "所在服务器" in usage_source
    assert "endpoint.cpuLoadFraction" not in usage_source
    assert "endpoint.memoryFraction" not in usage_source
    assert "归还" in usage_source
    assert "改派" not in usage_source


def test_product_copy_is_anchored_on_one_user_with_projects_and_agents() -> None:
    project_root = Path(__file__).resolve().parents[1]
    # The Chinese README carries the copy the Chinese UI is written against;
    # README.md is the English entry point for the repository.
    readme = (project_root / "README.zh-CN.md").read_text(encoding="utf-8")
    window_source = desktop_swift_source(project_root)
    usage_source = (
        project_root / "desktop" / "ResourceUsageDashboard.swift"
    ).read_text(encoding="utf-8")

    assert "一个本机用户，管理多台服务器与协作 Agent" in readme
    assert "| 核心价值 | ServerPilot 提供什么 |\n| --- | --- |" in readme
    for product_value in (
        "统一资源事实",
        "Agent 三步闭环",
        "人类实时监控",
        "逐卡空闲占卡",
    ):
        assert product_value in readme
    assert "| --- | --- | --- |" not in readme
    assert 'SidebarSelection(title: "任务"' in window_source
    desktop_copy = window_source + usage_source
    for retired_copy in ("共享 GPU 工作区", "协作安排", "当前操作者"):
        assert retired_copy not in desktop_copy


def test_resource_ownership_fixture_covers_all_resource_usage_dimensions() -> None:
    project_root = Path(__file__).resolve().parents[1]
    fixture = json.loads(
        (project_root / "desktop" / "Fixtures" / "resource-ownership.json").read_text(
            encoding="utf-8"
        )
    )["data"]["current"]
    for removed in (
        "resource_claims",
        "resource_providers",
        "allocatable_units",
        "scheduler_targets",
        "scheduler_jobs",
        "scheduler_transfers",
        "workload_profiles",
        "resource_plan_evaluations",
        "resource_run_actuals",
    ):
        assert removed not in fixture
    leases = fixture["leases"]
    assert {lease["project_id"] for lease in leases} == {"vision-lab"}
    assert {lease["task_ref"] for lease in leases} >= {"train-resnet"}
    assert {lease["actor_id"] for lease in leases} >= {"agent-trainer"}
    assert "requests" not in fixture
    assert any(endpoint["id"] == "cpu-node-01" for endpoint in fixture["endpoints"])
    gpu_endpoint = next(
        endpoint for endpoint in fixture["endpoints"] if endpoint["id"] == "gpu-node-01"
    )
    assert gpu_endpoint["host"] == "10.20.0.21"
    assert gpu_endpoint["port"] == 2222


def _manager_for_ensure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, answers, launchd_pid):  # type: ignore[no-untyped-def]
    from serverpilot.daemon import MacOSDaemonManager

    plist = tmp_path / "agent.plist"
    plist.write_text("x")
    manager = MacOSDaemonManager.__new__(MacOSDaemonManager)
    manager.config = SimpleNamespace(label="local.test", plist_path=plist, data_dir=tmp_path, lock_path=tmp_path / "lock", base_url="http://x")
    manager.kicks = []
    script = iter(answers)

    def probe():  # type: ignore[no-untyped-def]
        answer = next(script)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(manager, "_probe_owned_ready", probe)
    monkeypatch.setattr(manager, "_launchd_pid", lambda: launchd_pid)
    monkeypatch.setattr(manager, "_loaded", lambda: True)
    monkeypatch.setattr(manager, "_bootout_legacy_if_loaded", lambda: None)
    monkeypatch.setattr(manager, "status", lambda: {"ready": True})
    monkeypatch.setattr(manager, "_install_locked", lambda *args, **kwargs: {})
    monkeypatch.setattr(manager, "_launchctl", lambda *args, **kwargs: manager.kicks.append(args))
    monkeypatch.setattr("serverpilot.daemon.time.sleep", lambda _seconds: None)
    return manager


def test_connecting_never_kills_a_daemon_that_is_only_slow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every MCP client ensures as it connects, so a kill here cascades."""

    manager = _manager_for_ensure(
        monkeypatch, tmp_path, answers=[None, None, None, {"process_id": 1}], launchd_pid=4242
    )
    assert manager.ensure() == {"ready": True}
    assert manager.kicks == []


def test_a_slow_daemon_is_reported_rather_than_restarted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from serverpilot.daemon import DaemonError

    manager = _manager_for_ensure(monkeypatch, tmp_path, answers=iter(lambda: None, 1), launchd_pid=4242)
    with pytest.raises(DaemonError):
        manager.ensure(timeout_seconds=0.01)
    assert manager.kicks == []


def test_a_loaded_job_with_no_process_is_still_restarted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _manager_for_ensure(
        monkeypatch, tmp_path, answers=[None, None, None, {"process_id": 1}], launchd_pid=None
    )
    assert manager.ensure() == {"ready": True}
    assert [args[0] for args in manager.kicks] == ["kickstart"]


def test_a_stale_daemon_is_still_replaced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from serverpilot.daemon import DaemonError

    stale = DaemonError("control plane is 4.0.0")
    manager = _manager_for_ensure(
        monkeypatch, tmp_path, answers=[stale, stale, stale, {"process_id": 1}], launchd_pid=4242
    )
    assert manager.ensure() == {"ready": True}
    assert [args[0] for args in manager.kicks] == ["kickstart"]


def test_macos_overview_summary_stays_side_by_side() -> None:
    project_root = Path(__file__).resolve().parents[1]
    overview = (project_root / "desktop/OverviewScreen.swift").read_text(encoding="utf-8")

    # Measuring whether the three cards fit read a long alert's full length,
    # however it truncated, and stacked them into most of the window.
    body = overview.split("var body: some View", maxsplit=1)[1].split("ForEach(fleets)", maxsplit=1)[0]
    assert "ViewThatFits" not in body
    assert "VStack(spacing: 12)" not in body


def test_macos_interface_type_goes_through_typography() -> None:
    project_root = Path(__file__).resolve().parents[1]

    # A size chosen at a call site is how a page ends up with six of them.
    for path in sorted((project_root / "desktop").glob("*.swift")):
        source = path.read_text(encoding="utf-8")
        if path.name == "AppSupport.swift":
            # The ramp itself, and the comment above it that names what not to do.
            source = source.split("/// The one card shape in the app.", maxsplit=1)[1]
            source = source.split("enum Typography", maxsplit=1)[0] + source.split(
                "/// Republishes when the system accessibility", maxsplit=1
            )[1]
        for forbidden in (".font(.", ".font(Font.", "font(.callout", ".system(size:"):
            assert forbidden not in source, f"{path.name}: {forbidden}"


def test_macos_a_click_leaves_no_focus_ring() -> None:
    project_root = Path(__file__).resolve().parents[1]

    # A forced .focusable() makes a click take keyboard focus, so a header that
    # spans its column wore a ring the column's width.  Buttons join Tab order
    # when the system's Keyboard navigation is on, as in every other Mac app.
    for path in sorted((project_root / "desktop").glob("*.swift")):
        source = path.read_text(encoding="utf-8")
        for forbidden in (".focusable()", ".focusEffectDisabled()"):
            assert forbidden not in source, f"{path.name}: {forbidden}"
