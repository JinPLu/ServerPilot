"""Human tables and Agent JSON CLI, all operational commands routed through REST."""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Annotated, Any

import typer
import uvicorn

from serverpilot import __version__
from serverpilot.agent_contract import (
    generated_agent_files,
    install_policy,
    policy_destination,
    render_agent_policy,
    render_policy_block,
    source_checkout_root,
)
from serverpilot.api import create_app
from serverpilot.client import BrokerClient, BrokerClientError
from serverpilot.collector import SSHCollector
from serverpilot.config import ProjectConfig, Settings, load_inventory
from serverpilot.daemon import (
    DaemonError,
    MacOSDaemonManager,
    daemon_instance_id_for_paths,
    format_status,
    resolve_daemon_config,
)
from serverpilot.database import Database
from serverpilot.importer import import_servers_files, write_inventory
from serverpilot.keepalive_install import install_keepalive_helper, render_keepalive_wrapper
from serverpilot.logging_setup import configure_logging
from serverpilot.mcp_entry import (
    CLAUDE_ALLOW_RULE,
    MCP_CLIENTS,
    MCP_SERVER_NAME,
    MCPEntryUnavailable,
    allow_in_claude,
    claude_settings_path,
    mcp_registration,
    mcp_server_entry,
    resolve_mcp_command,
)
from serverpilot.service import BrokerError, BrokerService

app = typer.Typer(
    no_args_is_help=True,
    help="Single-user GPU/CPU coordination across projects and agents.",
)


@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    version: Annotated[
        bool, typer.Option("--version", help="Print the installed version and exit.")
    ] = False,
) -> None:
    if version:
        typer.echo(__version__)
        raise typer.Exit
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit


endpoint_app = typer.Typer(no_args_is_help=True)
gpu_app = typer.Typer(no_args_is_help=True)
lease_app = typer.Typer(
    no_args_is_help=True,
    help="Update cooperative lease state; never start or stop workloads.",
)
collect_app = typer.Typer(no_args_is_help=True)
daemon_app = typer.Typer(
    no_args_is_help=True,
    help="Manage the macOS user daemon; data is preserved when the daemon stops.",
)
app.add_typer(endpoint_app, name="endpoint")
app.add_typer(gpu_app, name="gpu")
app.add_typer(lease_app, name="lease")
plugin_app = typer.Typer(no_args_is_help=True, help="Discover and install local server plugins.")
keepalive_app = typer.Typer(
    no_args_is_help=True,
    help="Install, inspect, or stop remote keepalive helpers.",
)
mcp_app = typer.Typer(
    no_args_is_help=True,
    help="Register this installation's MCP server with an agent client.",
)
app.add_typer(collect_app, name="collect")
app.add_typer(daemon_app, name="daemon")
app.add_typer(plugin_app, name="plugin")
app.add_typer(keepalive_app, name="keepalive")
app.add_typer(mcp_app, name="mcp")


def _database_url(value: str) -> str:
    if value.startswith("sqlite:///"):
        return value
    return f"sqlite:///{Path(value).expanduser().resolve()}"


def _print(value: Any, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(value, ensure_ascii=False, indent=2, default=str))
        return
    data = value.get("data", value) if isinstance(value, dict) else value
    if isinstance(data, list):
        if not data:
            typer.echo("(empty)")
            return
        if all(isinstance(item, dict) for item in data):
            keys = list(dict.fromkeys(key for item in data for key in item))
            keys = [key for key in keys if not isinstance(data[0].get(key), (dict, list))][:8]
            widths = {key: min(36, max(len(key), *(len(str(item.get(key, ""))) for item in data))) for key in keys}
            typer.echo("  ".join(key.ljust(widths[key]) for key in keys))
            typer.echo("  ".join("-" * widths[key] for key in keys))
            for item in data:
                typer.echo("  ".join(str(item.get(key, ""))[: widths[key]].ljust(widths[key]) for key in keys))
            return
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _client(url: str | None, actor: str | None) -> BrokerClient:
    try:
        return BrokerClient.from_env(url=url, actor=actor)
    except BrokerClientError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _call(operation):  # type: ignore[no-untyped-def]
    try:
        return operation()
    except BrokerClientError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc


def _idempotency_key(value: str | None) -> str:
    return secrets.token_hex(16) if value is None else value


@app.command("init")
def init(
    db: Annotated[str, typer.Option("--db", help="SQLite path or sqlite:/// URL")] = "state/serverpilot.sqlite3",
    inventory: Annotated[Path, typer.Option("--inventory", exists=True)] = Path("configs/inventory.yaml"),
) -> None:
    """Create or migrate local state. No application key is required."""

    service = BrokerService(Database(_database_url(db), Path.cwd()), load_inventory(inventory))
    service.initialize()
    typer.echo(f"initialized {db}")


@app.command("backup")
def backup(
    db: Annotated[str, typer.Option("--db")] = "state/serverpilot.sqlite3",
    output: Annotated[Path, typer.Option("--output")] = Path("state/backups/serverpilot.sqlite3"),
) -> None:
    """Create a local SQLite backup after a WAL checkpoint; no remote resource is touched."""

    database = Database(_database_url(db), Path.cwd())
    typer.echo(str(database.backup(output)))


@app.command("restore")
def restore(
    source: Annotated[Path, typer.Option("--from", exists=True, readable=True)],
    target: Annotated[Path, typer.Option("--to")],
) -> None:
    """Validate and copy a backup to a new target; never overwrite a live DB."""

    typer.echo(str(Database.restore_to(source, target)))


@app.command("serve")
def serve(
    db: Annotated[str, typer.Option("--db")] = "state/serverpilot.sqlite3",
    inventory: Annotated[Path, typer.Option("--inventory", exists=True)] = Path("configs/inventory.yaml"),
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", min=1, max=65535)] = 8787,
    daemon_instance_id: Annotated[str | None, typer.Option("--daemon-instance-id")] = None,
) -> None:
    """Run the loopback-only FastAPI server; remote deployment requires separate approval."""

    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise typer.BadParameter("non-loopback bind requires an approved production deployment")
    if daemon_instance_id is not None:
        if db.startswith("sqlite:///"):
            database_path = Path(db.removeprefix("sqlite:///")).expanduser().resolve()
        elif "://" in db:
            raise typer.BadParameter(
                "--daemon-instance-id requires a local SQLite database path"
            )
        else:
            database_path = Path(db).expanduser().resolve()
        expected_instance_id = daemon_instance_id_for_paths(
            database_path,
            inventory.expanduser().resolve(),
        )
        if daemon_instance_id != expected_instance_id:
            raise typer.BadParameter(
                "--daemon-instance-id does not match --db and --inventory"
            )
        daemon_instance_id = expected_instance_id
    settings = Settings(
        database_url=_database_url(db),
        inventory_path=inventory,
        project_root=Path.cwd(),
        bind_host=host,
        bind_port=port,
        daemon_instance_id=daemon_instance_id,
    )
    configure_logging(resolve_daemon_config().log_dir)
    uvicorn.run(
        create_app(settings),
        host=host,
        port=port,
        log_level="warning",
        access_log=False,
        loop="asyncio",
        http="h11",
        ws="none",
    )


def _daemon_call(operation):  # type: ignore[no-untyped-def]
    try:
        return operation()
    except DaemonError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc


@daemon_app.command("install")
def daemon_install(
    source_root: Annotated[
        Path | None,
        typer.Option(
            "--source-root",
            exists=True,
            file_okay=False,
            help="Existing serverpilot project whose inventory/state should be migrated once.",
        ),
    ] = None,
    start: Annotated[bool, typer.Option("--start/--no-start")] = True,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Install the macOS user LaunchAgent and preserve/migrate existing local state."""

    result = _daemon_call(
        lambda: MacOSDaemonManager().install(source_root=source_root, start=start)
    )
    typer.echo(format_status(result, as_json=as_json))


@daemon_app.command("ensure")
def daemon_ensure(
    source_root: Annotated[
        Path | None,
        typer.Option(
            "--source-root",
            exists=True,
            file_okay=False,
            help="Existing serverpilot project to migrate when no daemon data exists yet.",
        ),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Ensure the macOS user daemon is installed, running, and ready."""

    result = _daemon_call(lambda: MacOSDaemonManager().ensure(source_root=source_root))
    typer.echo(format_status(result, as_json=as_json))


@daemon_app.command("status")
def daemon_status(
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Report daemon installation, launchd, health, and canonical data paths."""

    result = _daemon_call(lambda: MacOSDaemonManager().status())
    typer.echo(format_status(result, as_json=as_json))


@daemon_app.command("start")
def daemon_start() -> None:
    """Start the installed macOS user daemon."""

    _daemon_call(lambda: MacOSDaemonManager().start())
    typer.echo("started")


@daemon_app.command("stop")
def daemon_stop() -> None:
    """Stop the macOS user daemon without deleting state or its installation."""

    _daemon_call(lambda: MacOSDaemonManager().stop())
    typer.echo("stopped")


@daemon_app.command("reclaim")
def daemon_reclaim(
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Stop a ServerPilot service that holds the daemon port without launchd owning it."""

    result = _daemon_call(lambda: MacOSDaemonManager().reclaim())
    typer.echo(format_status(result, as_json=as_json))


@daemon_app.command("uninstall")
def daemon_uninstall(
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Remove the LaunchAgent while preserving inventory, database, and logs."""

    result = _daemon_call(lambda: MacOSDaemonManager().uninstall())
    typer.echo(format_status(result, as_json=as_json))


@app.command("status")
def status(
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON")]=False,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")]=None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")]=None,
) -> None:
    _print(_call(lambda: _client(url, actor).snapshot()), as_json)


@app.command("state")
def state(
    minimum_snapshot_revision: Annotated[
        int | None,
        typer.Option("--minimum-snapshot-revision", min=0, help="Wait for at least this revision."),
    ] = None,
    timeout_seconds: Annotated[
        float,
        typer.Option("--timeout-seconds", min=0, max=300),
    ] = 0,
    poll_interval_seconds: Annotated[
        float,
        typer.Option("--poll-interval-seconds", min=0.05, max=10),
    ] = 0.25,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable JSON")] = True,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")] = None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")] = None,
) -> None:
    """Return the canonical control-plane state envelope."""

    _print(
        _call(
            lambda: _client(url, actor).control_plane_state(
                minimum_snapshot_revision=minimum_snapshot_revision,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
            )
        ),
        as_json,
    )


@endpoint_app.command("list")
def endpoint_list(
    as_json: Annotated[bool, typer.Option("--json")]=False,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")]=None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")]=None,
) -> None:
    _print(_call(lambda: _client(url, actor).endpoints()), as_json)


@endpoint_app.command("add")
def endpoint_add(
    host: str,
    workspace: Annotated[str, typer.Option("--workspace", help="Working directory on the host.")],
    project: Annotated[str, typer.Option("--project")],
    port: Annotated[int, typer.Option("--port")] = 22,
    user: Annotated[str, typer.Option("--user")] = "root",
    alias: Annotated[str | None, typer.Option("--alias")] = None,
    group: Annotated[str | None, typer.Option("--group", help="Server group; a grouped host is reached only through it.")] = None,
    profile: Annotated[str, typer.Option("--profile", help="linux, or a plugin id from `serverpilot plugin list`.")] = "linux",
    label: Annotated[list[str] | None, typer.Option("--label")] = None,
    endpoint_id: Annotated[str | None, typer.Option("--id")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")] = None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")] = None,
) -> None:
    """Register a host, then observe it once and report what came back."""

    generated = "server-" + re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")[:96] + f"-p{port}"
    _print(_call(lambda: _client(url, actor).post("/api/v2/endpoints", {
        "id": endpoint_id or generated, "host": host, "port": port, "ssh_user": user,
        "ssh_alias": alias, "workspace_path": workspace, "server_group_id": group,
        "observation_profile": profile, "labels": label or [], "storage_group": None,
        "expected_gpu_count": None, "expected_gpu_total_vram_mib": None,
        "owner_project_id": project,
    }, idempotency_key=_idempotency_key(None))), as_json)


@endpoint_app.command("update")
def endpoint_update(
    endpoint_id: str,
    user: Annotated[str | None, typer.Option("--user")] = None,
    alias: Annotated[str | None, typer.Option("--alias")] = None,
    workspace: Annotated[str | None, typer.Option("--workspace")] = None,
    group: Annotated[str | None, typer.Option("--group")] = None,
    profile: Annotated[str | None, typer.Option("--profile")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")] = None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")] = None,
) -> None:
    """Update safe metadata. Host and port never change."""

    body = {key: value for key, value in {
        "ssh_user": user, "ssh_alias": alias, "workspace_path": workspace,
        "server_group_id": group, "observation_profile": profile,
    }.items() if value is not None}
    if not body:
        raise typer.BadParameter("give at least one field to update")
    _print(_call(lambda: _client(url, actor).patch(
        f"/api/v2/endpoints/{endpoint_id}", body, idempotency_key=_idempotency_key(None),
    )), as_json)


@endpoint_app.command("connect")
def endpoint_connect(
    endpoint_id: str,
    disconnect: Annotated[bool, typer.Option("--disconnect", help="Stop maintaining this connection; allocations remain separate.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")] = None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")] = None,
) -> None:
    _print(_call(lambda: _client(url, actor).request(
        "PUT", f"/api/v2/endpoints/{endpoint_id}/connection", json_body={"enabled": not disconnect}, timeout=70,
    )), as_json)


@gpu_app.command("apply")
def gpu_apply(
    project: Annotated[str, typer.Option("--project")],
    task: Annotated[str, typer.Option("--task")],
    duration_seconds: Annotated[int, typer.Option("--duration-seconds", min=60, max=2592000)],
    gpu_count: Annotated[int, typer.Option("--gpu-count", min=1)] = 1,
    server_group: Annotated[str | None, typer.Option("--server-group")] = None,
    endpoint: Annotated[str | None, typer.Option("--endpoint")] = None,
    idempotency_key: Annotated[str | None, typer.Option("--idempotency-key")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")] = None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")] = None,
) -> None:
    constraints = {"gpu_count": gpu_count, "same_host": True,
                   "server_group_ids": [server_group] if server_group else [],
                   "endpoint_ids": [endpoint] if endpoint else []}
    _print(_call(lambda: _client(url, actor).post(
        "/api/v2/claims", {"project_id": project, "task_ref": task, "purpose": task,
                           "duration_seconds": duration_seconds, "constraints": constraints},
        idempotency_key=_idempotency_key(idempotency_key),
    )), as_json)


@gpu_app.command("list")
def gpu_list(
    state: Annotated[str | None, typer.Option()] = None,
    as_json: Annotated[bool, typer.Option("--json")]=False,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")]=None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")]=None,
) -> None:
    _print(_call(lambda: _client(url, actor).gpus(state=state)), as_json)


@app.command("who")
def who(
    project: Annotated[str | None, typer.Option()] = None,
    as_json: Annotated[bool, typer.Option("--json")]=False,
    url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")]=None,
    actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")]=None,
) -> None:
    response = _call(lambda: _client(url, actor).leases(project_id=project))
    _print(response, as_json)
    if not as_json:
        for lease in response.get("data", []):
            for allocation in lease.get("allocations", []):
                typer.echo(f"\n{lease['project_id']} · {lease.get('task_ref') or '—'} · {allocation['state']} · {allocation.get('allocation_ref') or '未确认'}")
                typer.echo(f"截止：{allocation.get('expires_at') or '未确认'}；最后确认：{allocation.get('confirmed_at') or '未确认'}")
                for location in allocation["locations"]:
                    typer.echo(f"  {location['node']} · {location['gpu_count']} GPU")
                    for device in location["devices"]:
                        typer.echo(f"    {device['gpu_uuid']} · 物理卡 {device.get('physical_index')} · 环境内编号 {device.get('device_selector')}")
                entry = allocation.get("entry")
                if entry:
                    import shlex
                    typer.echo(f"登录：{entry['user']}@{entry['host']}:{entry['port']}；目录：{entry['workspace_path']}")
                    if entry['argv']:
                        typer.echo(shlex.join(entry['argv']))
                    typer.echo(entry['instructions'])
                    if not entry['verified']:
                        typer.echo("进入方式尚未通过现场验证。")


@lease_app.command("release")
def lease_release(lease_id: str, outcome: Annotated[str, typer.Option("--outcome", help="completed, failed or abandoned")] = "completed", as_json: Annotated[bool, typer.Option("--json")]=False, url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")]=None, actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")]=None) -> None:
    _print(_call(lambda: _client(url, actor).post(f"/api/v2/leases/{lease_id}/release", {"outcome": outcome})), as_json)


@app.command("history")
def history(as_json: Annotated[bool, typer.Option("--json")]=False, url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")]=None, actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")]=None) -> None:
    _print(_call(lambda: _client(url, actor).get("/api/v2/events")), as_json)


@app.command("doctor")
def doctor(as_json: Annotated[bool, typer.Option("--json")]=False, url: Annotated[str | None, typer.Option(envvar="SERVERPILOT_URL")]=None, actor: Annotated[str | None, typer.Option(envvar="SERVERPILOT_ACTOR")]=None) -> None:
    payload = _call(lambda: _client(url, actor).get("/api/v2/doctor"))
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict):
            versions = data.setdefault("versions", {})
            if isinstance(versions, dict):
                versions["cli"] = __version__
    if as_json:
        _print(payload, True)
        return
    _print_doctor_report(payload)


def _print_doctor_report(payload: Any) -> None:
    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if not isinstance(data, dict):
        _print(payload, False)
        return
    versions = data.get("versions") if isinstance(data.get("versions"), dict) else {}
    control_plane = versions.get("control_plane")
    cli_version = versions.get("cli") or __version__
    mcp = versions.get("mcp") if isinstance(versions.get("mcp"), dict) else {}
    collectors = versions.get("collectors") if isinstance(versions.get("collectors"), list) else []
    rows: list[tuple[str, str, str]] = [
        (
            "控制面 daemon",
            _doctor_version_text(control_plane),
            _doctor_compare_status(control_plane, cli_version, present=True),
        ),
        ("本机 CLI", _doctor_version_text(cli_version), "当前安装"),
        (
            "MCP 入口",
            _doctor_version_text(mcp.get("version") if mcp.get("available") else None),
            (
                _doctor_compare_status(mcp.get("version"), cli_version, present=bool(mcp.get("available")))
                if mcp.get("available")
                else "未找到"
            ),
        ),
    ]
    for item in collectors:
        if not isinstance(item, dict):
            continue
        endpoint_id = str(item.get("endpoint_id") or "")
        applies = bool(item.get("applies"))
        reported = item.get("implementation_version")
        if applies:
            status = _doctor_compare_status(reported, cli_version, present=bool(item.get("reported")))
        else:
            status = "不适用（内置探针）"
        rows.append((f"collector {endpoint_id}", _doctor_version_text(reported), status))
    typer.echo("组件版本")
    component_width = max(8, *(len(row[0]) for row in rows))
    version_width = max(4, *(len(row[1]) for row in rows))
    typer.echo(
        f"{'组件'.ljust(component_width)}  {'版本'.ljust(version_width)}  状态"
    )
    typer.echo(
        f"{'-' * component_width}  {'-' * version_width}  ----"
    )
    for component, version, status in rows:
        typer.echo(f"{component.ljust(component_width)}  {version.ljust(version_width)}  {status}")
    failures = data.get("plugin_discovery_failures")
    typer.echo("")
    typer.echo("插件发现失败")
    if not failures:
        typer.echo("无")
    else:
        for failure in failures:
            if not isinstance(failure, dict):
                continue
            label = failure.get("plugin_id") or failure.get("path") or "unknown"
            source = failure.get("source") or "unknown"
            error = failure.get("error") or ""
            typer.echo(f"- {label} ({source}): {error}")
    next_steps = list(data.get("next_steps") or [])
    if control_plane and control_plane != cli_version:
        next_steps.insert(0, "本机 CLI 与控制面版本不一致，请重启控制面后再运行 doctor")
    typer.echo("")
    typer.echo("下一步")
    if not next_steps:
        typer.echo("- 各组件版本一致，无需操作")
        return
    for step in next_steps:
        typer.echo(f"- {step}")


def _doctor_version_text(value: Any) -> str:
    if value is None or value == "":
        return "未报告"
    return str(value)


def _doctor_compare_status(actual: Any, expected: Any, *, present: bool) -> str:
    if not present or actual is None or actual == "":
        return "未报告"
    if actual == expected:
        return "一致"
    return "不一致"


@collect_app.command("once")
def collect_once(
    db: Annotated[str, typer.Option("--db")] = "state/serverpilot.sqlite3",
    inventory: Annotated[Path, typer.Option("--inventory", exists=True)] = Path("configs/inventory.yaml"),
) -> None:
    """Explicitly run fixed, read-only telemetry probes; this command never launches/terminates work."""

    config = load_inventory(inventory)
    service = BrokerService(Database(_database_url(db), Path.cwd()), config)
    service.initialize()
    typer.echo(json.dumps(asyncio.run(SSHCollector(config).collect_once(service)), ensure_ascii=False, indent=2))


@app.command("import-servers")
def import_servers(
    paths: Annotated[list[Path], typer.Argument(exists=True, readable=True)],
    project: Annotated[list[str], typer.Option("--project", help="Project id; repeat for multiple projects.")],
    workspace_path: Annotated[
        str,
        typer.Option("--workspace-path", help="Absolute remote working directory for the imported endpoints."),
    ],
    output: Annotated[Path, typer.Option("--output")] = Path("configs/inventory.yaml"),
) -> None:
    """Parse legacy files, deduplicate only exact host:port, and emit a new global config/report."""

    projects = [ProjectConfig(id=item, display_name=item.replace("-", " ").title()) for item in project]
    report = import_servers_files(
        paths,
        project_ids=project,
        workspace_path=workspace_path,
    )
    write_inventory(output, report, projects=projects)
    typer.echo(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))


def _keepalive_target(endpoint_id: str) -> tuple[Any, Any, list[str]]:
    """Resolve one endpoint's sealed adapter and the GPU UUIDs it currently exposes.

    Connection facts are read from the control-plane database, which owns
    endpoint inventory after bootstrap. A paused endpoint must stay reachable
    here, so this uses the single-endpoint accessor rather than the collector
    filter. The UUID set comes from a fresh read-only observation because the
    database is likely stale whenever this command is needed.
    """

    from sqlalchemy.exc import SQLAlchemyError

    from serverpilot.adapters import endpoint_keepalive_adapter
    from serverpilot.config import ConfigurationError
    from serverpilot.daemon import resolve_daemon_config

    daemon_config = resolve_daemon_config()
    try:
        inventory = load_inventory(daemon_config.inventory_path)
        service = BrokerService(
            Database(_database_url(str(daemon_config.database_path)), Path.cwd()), inventory
        )
        endpoint = service.collector_endpoint(endpoint_id)
    except (ConfigurationError, SQLAlchemyError, OSError) as exc:
        typer.echo(f"cannot read the control plane at {daemon_config.data_dir}: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except BrokerError as exc:
        typer.echo(f"endpoint {endpoint_id} is not in {daemon_config.database_path}", err=True)
        raise typer.Exit(code=1) from exc
    if endpoint.keepalive_adapter_id is None:
        typer.echo(f"endpoint {endpoint_id} has no sealed keepalive adapter", err=True)
        raise typer.Exit(code=1)
    adapter = endpoint_keepalive_adapter(endpoint.keepalive_adapter_id)
    observation = asyncio.run(SSHCollector(inventory).observe_endpoint(endpoint))
    gpu_uuids = [gpu.gpu_uuid for gpu in observation.gpus]
    if not gpu_uuids:
        typer.echo(f"endpoint {endpoint_id} reported no GPUs", err=True)
        raise typer.Exit(code=1)
    return endpoint, adapter, gpu_uuids


@keepalive_app.command("wrapper")
def keepalive_wrapper() -> None:
    """Print the portable, path-independent serverpilot-keepalive wrapper script."""

    typer.echo(render_keepalive_wrapper(), nl=False)


@keepalive_app.command("install")
def keepalive_install(
    endpoint: Annotated[str, typer.Option("--endpoint", help="Registered endpoint id to deploy to.")],
    python: Annotated[
        list[str] | None,
        typer.Option(
            "--python",
            help="Preferred remote Python path(s) with CUDA PyTorch; repeat for fallback order.",
        ),
    ] = None,
    url: Annotated[str | None, typer.Option("--url")] = None,
    actor: Annotated[str | None, typer.Option("--actor")] = None,
) -> None:
    """Deploy the portable keepalive helper (~75 KB) into one endpoint's workspace and verify it."""

    from serverpilot.adapters import AdapterCommandError
    from serverpilot.config import EndpointConfig

    client = _client(url, actor)
    endpoints_payload = _call(lambda: client.get("/api/v2/endpoints"))
    items = endpoints_payload.get("data", []) if isinstance(endpoints_payload, dict) else []
    record = next((item for item in items if isinstance(item, dict) and item.get("id") == endpoint), None)
    if record is None:
        typer.echo(f"endpoint not found: {endpoint}", err=True)
        raise typer.Exit(code=1)
    if not record.get("workspace_path"):
        typer.echo(f"endpoint {endpoint} has no workspace_path configured", err=True)
        raise typer.Exit(code=1)
    target = EndpointConfig(
        id=str(record["id"]),
        host=str(record["host"]),
        port=int(record["port"]),
        ssh_user=str(record["ssh_user"]),
        workspace_path=str(record["workspace_path"]),
    )
    try:
        result = asyncio.run(install_keepalive_helper(target, python_paths=python or ()))
    except (AdapterCommandError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    _print({"data": result}, as_json=True)


@keepalive_app.command("inspect")
def keepalive_inspect(
    endpoint: Annotated[str, typer.Option("--endpoint")],
) -> None:
    """Report which keepalive workers the endpoint helper is holding; changes nothing."""

    target, adapter, gpu_uuids = _keepalive_target(endpoint)
    attestation = asyncio.run(adapter.attest_workers(target, gpu_uuids))
    _print(
        {
            "data": {
                "endpoint_id": target.id,
                "observed_gpu_count": len(gpu_uuids),
                "workers": [
                    {
                        "gpu_uuid": worker.gpu_uuid,
                        "pid": worker.pid,
                        "driver_pid": worker.driver_pid,
                    }
                    for worker in attestation.workers
                ],
            }
        },
        as_json=True,
    )


@keepalive_app.command("stop")
def keepalive_stop(
    endpoint: Annotated[str, typer.Option("--endpoint")],
) -> None:
    """Stop every keepalive worker on one endpoint, freeing the GPUs it occupies."""

    target, adapter, gpu_uuids = _keepalive_target(endpoint)
    response = asyncio.run(adapter.set_enabled(target, False, gpu_uuids))
    _print(
        {
            "data": {
                "endpoint_id": target.id,
                "enabled": response.enabled,
                "results": [
                    {
                        "gpu_uuid": result.gpu_uuid,
                        "status": result.status,
                        "outcome": result.outcome,
                    }
                    for result in response.results
                ],
            }
        },
        as_json=True,
    )


def _mcp_command() -> str:
    try:
        return resolve_mcp_command()
    except MCPEntryUnavailable as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc


_mcp_registration = mcp_registration
_mcp_server_entry = mcp_server_entry


def _write_mcp_servers_config(target: Path, entry: dict[str, Any]) -> None:
    if target.is_symlink():
        typer.echo(f"refusing to replace symlink: {target}", err=True)
        raise typer.Exit(code=1)
    document: dict[str, Any] = {}
    mode: int | None = None
    if target.exists():
        path_stat = target.stat()
        if not stat.S_ISREG(path_stat.st_mode):
            typer.echo(f"refusing to replace non-regular file: {target}", err=True)
            raise typer.Exit(code=1)
        mode = stat.S_IMODE(path_stat.st_mode)
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            typer.echo(f"{target} is not valid JSON: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        if not isinstance(loaded, dict):
            typer.echo(f"{target} must contain a JSON object", err=True)
            raise typer.Exit(code=1)
        document = loaded
    servers = document.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        typer.echo(f"{target} has an unexpected mcpServers shape", err=True)
        raise typer.Exit(code=1)
    servers[MCP_SERVER_NAME] = entry
    document["mcpServers"] = servers
    target.parent.mkdir(parents=True, exist_ok=True)
    # A truncated write here would take every other MCP server down with it.
    staged: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=target.parent, prefix=f".{target.name}.", delete=False
        ) as handle:
            json.dump(document, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            staged = Path(handle.name)
        if mode is not None:
            staged.chmod(mode)
        if target.is_symlink():
            typer.echo(f"refusing to replace symlink: {target}", err=True)
            raise typer.Exit(code=1)
        os.replace(staged, target)
        staged = None
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


_write_cursor_config = _write_mcp_servers_config


@mcp_app.command("config")
def mcp_config(
    client: Annotated[str, typer.Option("--client", help=f"One of {', '.join(MCP_CLIENTS)}, or all.")] = "all",
) -> None:
    """Print the MCP registration for one client without changing anything."""

    clients = MCP_CLIENTS if client == "all" else (client,)
    if any(item not in MCP_CLIENTS for item in clients):
        typer.echo(f"--client must be one of {', '.join(MCP_CLIENTS)}, or all", err=True)
        raise typer.Exit(code=1)
    command = _mcp_command()
    _print({"data": [mcp_registration(item, command) for item in clients]}, as_json=True)


@mcp_app.command("install")
def mcp_install(
    client: Annotated[str, typer.Option("--client", help=f"One of {', '.join(MCP_CLIENTS)}.")],
    allow_tools: Annotated[
        bool | None,
        typer.Option(
            "--allow-tools/--no-allow-tools",
            help="Claude Code: let agents call these tools without asking. Asks when omitted in a terminal.",
        ),
    ] = None,
) -> None:
    """Register the MCP server with one agent client through that client's own mechanism."""

    if client not in MCP_CLIENTS:
        typer.echo(f"--client must be one of {', '.join(MCP_CLIENTS)}", err=True)
        raise typer.Exit(code=1)
    command = _mcp_command()
    registration = mcp_registration(client, command)
    if "target" in registration:
        target = Path(registration["target"])
        _write_mcp_servers_config(target, mcp_server_entry(command))
        typer.echo(f"registered {MCP_SERVER_NAME} in {target}")
        return
    argv = registration["command_line"]
    if shutil.which(argv[0]) is None:
        typer.echo(
            f"{argv[0]} is not on PATH; install that client or run "
            f"`serverpilot mcp config --client {client}` and register it yourself",
            err=True,
        )
        raise typer.Exit(code=1)
    result = subprocess.run(argv, check=False, capture_output=True, text=True)
    output = (result.stderr or result.stdout).strip()
    if result.returncode != 0 and "already exists" not in output.lower():
        typer.echo(output, err=True)
        raise typer.Exit(code=1)
    typer.echo(
        f"registered {MCP_SERVER_NAME} with {client}"
        if result.returncode == 0
        else f"{MCP_SERVER_NAME} is already registered with {client}"
    )
    if client == "claude":
        _offer_claude_allow(allow_tools)


def _offer_claude_allow(allow_tools: bool | None) -> None:
    """Widening what agents may do is the person's call, made here or not at all."""

    if allow_tools is None and sys.stdin.isatty():
        typer.echo(
            "Agents apply for and return GPUs through these tools. Claude Code can stop to ask,\n"
            "or refuse in auto mode, which stalls unattended work. Allowing them removes that\n"
            "check for this server; other tools are unaffected."
        )
        allow_tools = typer.confirm(f"Add {CLAUDE_ALLOW_RULE} to {claude_settings_path()}?", default=False)
    if not allow_tools:
        typer.echo(
            "tools not pre-approved; to allow them later: "
            "serverpilot mcp install --client claude --allow-tools"
        )
        return
    try:
        changed = allow_in_claude()
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(
        f"allowed {CLAUDE_ALLOW_RULE} in {claude_settings_path()}"
        if changed
        else f"{CLAUDE_ALLOW_RULE} was already allowed"
    )


@mcp_app.command("policy")
def mcp_policy(
    print_only: Annotated[
        bool, typer.Option("--print", help="Print the rules block for each selected client.")
    ] = False,
    install: Annotated[
        bool, typer.Option("--install", help="Write the block into a client's global rule file.")
    ] = False,
    check: Annotated[
        bool,
        typer.Option("--check", help="Diff this checkout's generated rule files against the contract."),
    ] = False,
    client: Annotated[
        str, typer.Option("--client", help=f"One of {', '.join(MCP_CLIENTS)}, or all.")
    ] = "all",
) -> None:
    """Render, install or verify the agent rules that src/serverpilot/agent_contract.py owns."""

    if sum((print_only, install, check)) != 1:
        typer.echo("give exactly one of --print, --install, --check", err=True)
        raise typer.Exit(code=2)
    if check:
        checkout = source_checkout_root()
        if checkout is None:
            typer.echo(
                "no source checkout here; --check compares the tracked generated "
                "files against the contract and only applies in one",
                err=True,
            )
            raise typer.Exit(code=2)
        stale = 0
        for path, expected in generated_agent_files(checkout).items():
            if not path.is_file():
                typer.echo(f"missing: {path}", err=True)
                stale += 1
                continue
            found = path.read_text(encoding="utf-8")
            if found == expected:
                continue
            stale += 1
            typer.echo(
                "".join(
                    difflib.unified_diff(
                        found.splitlines(keepends=True),
                        expected.splitlines(keepends=True),
                        fromfile=f"{path} (on disk)",
                        tofile=f"{path} (contract)",
                    )
                ),
                err=True,
            )
        if stale:
            raise typer.Exit(code=1)
        typer.echo("generated agent rules match the contract")
        return

    clients = MCP_CLIENTS if client == "all" else (client,)
    if any(item not in MCP_CLIENTS for item in clients):
        typer.echo(f"--client must be one of {', '.join(MCP_CLIENTS)}, or all", err=True)
        raise typer.Exit(code=1)
    policy = render_agent_policy()
    written_destinations: dict[Path, Path] = {}
    for item in clients:
        if print_only:
            if client == "all":
                typer.echo(f"[{item}] rules block")
            typer.echo(render_policy_block(policy), nl=False)
            continue
        destination = policy_destination(item)
        if destination is None:
            typer.echo(f"[{item}] keeps its rules in its own settings UI; paste --print output there")
            continue
        if destination in written_destinations:
            typer.echo(f"[{item}] installed: {written_destinations[destination]}")
            continue
        try:
            written = install_policy(item, policy)
        except ValueError as error:
            typer.echo(f"[{item}] {error}", err=True)
            raise typer.Exit(code=1) from error
        written_destinations[destination] = written
        typer.echo(f"[{item}] installed: {written}")


@plugin_app.command("list")
def plugin_list() -> None:
    """List built-in observation profiles and discovered local plugins."""

    from serverpilot.plugins import list_observation_profiles

    _print({"data": list_observation_profiles()}, as_json=True)


@plugin_app.command("add")
def plugin_add(path: Annotated[Path, typer.Argument(exists=True, readable=True)]) -> None:
    """Validate a plugin executable and copy it into the user plugin directory."""

    from serverpilot.plugins import PluginError, add_plugin

    try:
        info = add_plugin(path)
    except PluginError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"installed {info.plugin_id} -> {info.path}")


if __name__ == "__main__":
    app()
