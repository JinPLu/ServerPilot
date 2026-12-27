"""MCP adapter: tools wrap the broker REST API and never touch SSH/SQLite directly."""

from __future__ import annotations

import hashlib
import inspect
import math
import os
import secrets
import unicodedata
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

from serverpilot import __version__
from serverpilot.agent_contract import AGENT_TOOLS, CARD_STATUS_BY_STATE, render_mcp_instructions
from serverpilot.agent_identity import normalize_client, resolve_project
from serverpilot.client import (
    CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS,
    CONTROL_PLANE_READ_TIMEOUT_SECONDS,
    BrokerClient,
    BrokerClientError,
    control_plane_async_httpx_client,
    control_plane_request_timeout,
    parse_broker_response,
    request_was_never_sent,
)
from serverpilot.config import control_plane_url
from serverpilot.daemon import ensure_broker_ready_for_mcp
from serverpilot.host_identity import parse_ssh, split_address
from serverpilot.plugins import is_plugin_profile

ROUTINE_UNNAMED_TASK = "unnamed task"

ROUTINE_GPU_COUNT_DESCRIPTION = (
    "exact job parallelism from launch script/config (`devices`, "
    "`--nproc_per_node`, `num_processes`, `--gres`), never server/free capacity"
)
_PROJECT_DESCRIPTION = "Only when this client gives no project root; normally derived"

MCP_INSTRUCTIONS = render_mcp_instructions()


_http_client: httpx.AsyncClient | None = None


def _broker_url() -> str:
    url = control_plane_url()
    if not url.startswith(("http://", "https://")):
        raise BrokerClientError("SERVERPILOT_URL must start with http:// or https://")
    return url.rstrip("/")


class _AsyncBroker:
    """One AsyncClient for the MCP process; headers vary by actor and project session."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        url: str,
        actor: str,
        session_id: str | None = None,
    ) -> None:
        self._http = http
        self.url = url.rstrip("/")
        self.actor = actor or "agent"
        self.session_id = session_id or _SESSION_ID

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        headers = {
            "X-ServerPilot-Actor": self.actor,
            "X-ServerPilot-Session": self.session_id,
            "X-ServerPilot-MCP-Version": __version__,
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            response = await self._http.request(
                method,
                f"{self.url}{path}",
                headers=headers,
                json=json_body,
                params=params,
                timeout=control_plane_request_timeout(path, json_body, timeout=timeout),
            )
        except httpx.HTTPError as exc:
            raise BrokerClientError(
                f"broker request failed: {type(exc).__name__}",
                unsent=request_was_never_sent(exc),
            ) from exc
        return parse_broker_response(response)

    async def get(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.request("GET", path, params=params)

    async def post(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self.request(
            "POST",
            path,
            json_body=body,
            idempotency_key=idempotency_key,
            timeout=timeout,
        )

    async def patch(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return await self.request("PATCH", path, json_body=body, idempotency_key=idempotency_key)

    async def snapshot(
        self,
        *,
        compact: bool = False,
        endpoint_id: str | None = None,
        state: str | None = None,
        only_available: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "compact": compact,
            "only_available": only_available,
        }
        if endpoint_id:
            params["endpoint_id"] = endpoint_id
        if state:
            params["state"] = state
        return await self.get("/api/v2/snapshot", params=params)


def _broker(actor: str | None, *, session_id: str | None = None) -> BrokerClient | _AsyncBroker:
    if _http_client is not None:
        return _AsyncBroker(
            _http_client,
            url=_broker_url(),
            actor=actor or "agent",
            session_id=session_id,
        )
    return BrokerClient.from_env(actor=actor)


async def _client_call(target: Any, method: str, *args: Any, **kwargs: Any) -> Any:
    result = getattr(target, method)(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


@asynccontextmanager
async def _mcp_lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
    global _http_client
    # Starts the macOS LaunchAgent when needed, then refuses a control plane
    # from another release on every platform — including Windows, where
    # ensure_broker_ready_for_mcp does not start a daemon.
    await anyio.to_thread.run_sync(ensure_broker_ready_for_mcp)
    async with control_plane_async_httpx_client(
        timeout=CONTROL_PLANE_READ_TIMEOUT_SECONDS
    ) as client:
        _http_client = client
        try:
            yield {}
        finally:
            _http_client = None


def _build_server(instructions: str) -> FastMCP:
    server = FastMCP("serverpilot", instructions=instructions, lifespan=_mcp_lifespan)
    # FastMCP has no version argument, so the low-level server would report the
    # MCP SDK's version in initialize and a client could not tell which
    # ServerPilot it is talking to.
    server._mcp_server.version = __version__
    return server


mcp = _build_server(MCP_INSTRUCTIONS)


def _routine_ssh(endpoint: Any) -> dict[str, Any] | None:
    """Project one registered endpoint into shell-neutral SSH connection data."""

    if not isinstance(endpoint, dict):
        return None
    host = endpoint.get("host")
    port = endpoint.get("port")
    user = endpoint.get("ssh_user")
    if (
        not isinstance(host, str)
        or not host
        or isinstance(port, bool)
        or not isinstance(port, int)
        or not 1 <= port <= 65_535
        or not isinstance(user, str)
        or not user
    ):
        return None
    return {"host": host, "port": port, "user": user}


def _routine_integer(value: Any) -> int | None:
    """Keep an optional non-negative integer from a broker telemetry payload."""

    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _routine_number(value: Any) -> int | float | None:
    """Keep an optional finite non-negative telemetry measurement."""

    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return value if value >= 0 else None


def _routine_telemetry_window(value: Any) -> dict[str, Any] | None:
    """Project the rolling-average window descriptor of one GPU observation.

    Every GPU observed in the same collector cycle shares this descriptor, so
    the status projection publishes it once per server instead of once per GPU.
    """

    if not isinstance(value, dict):
        return None
    window_seconds = _routine_integer(value.get("window_seconds"))
    sample_count = _routine_integer(value.get("sample_count"))
    first_observed_at = value.get("first_observed_at")
    last_observed_at = value.get("last_observed_at")
    window = {
        "window_seconds": window_seconds if window_seconds and window_seconds > 0 else None,
        "sample_count": sample_count if sample_count and sample_count > 0 else None,
        "first_observed_at": (
            first_observed_at if isinstance(first_observed_at, str) and first_observed_at else None
        ),
        "last_observed_at": (
            last_observed_at if isinstance(last_observed_at, str) and last_observed_at else None
        ),
    }
    return window if any(item is not None for item in window.values()) else None


def _routine_shared_telemetry_window(
    windows: list[dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Return the window shared by one server's GPUs, or None when they disagree.

    Disagreement is not smoothed over.  A partially failing collector cycle must
    not be published as one shared window, so the caller keeps each GPU's own
    descriptor instead.
    """

    observed = [window for window in windows if window is not None]
    if not observed:
        return None
    first = observed[0]
    return first if all(window == first for window in observed[1:]) else None


def _routine_recent_telemetry_average(value: Any) -> dict[str, Any] | None:
    """Project one GPU's rolling-average measurements.

    The window descriptor lives in ``servers[].telemetry_window``; a GPU whose
    window disagrees with its server keeps its own ``telemetry.window_override``.
    """

    if not isinstance(value, dict):
        return None
    return {
        "memory_used_mib": _routine_number(value.get("memory_used_mib")),
        "memory_free_mib": _routine_number(value.get("memory_free_mib")),
        "memory_used_pct": _routine_number(value.get("memory_used_pct")),
        "gpu_utilization_pct": _routine_number(value.get("gpu_utilization_pct")),
        "memory_utilization_pct": _routine_number(value.get("memory_utilization_pct")),
        "temperature_c": _routine_number(value.get("temperature_c")),
    }


def _routine_gpu_telemetry(gpu: dict[str, Any], *, vram_mib: Any) -> dict[str, Any] | None:
    """Project the latest sample for one GPU the calling lease holds.

    Preserve the observation timestamp so a caller can distinguish a missing or
    old sample from a lightly loaded device.  One sample is the supporting
    reading only: a tuning decision follows the rolling average next to it.
    """

    source = gpu.get("telemetry")
    if not isinstance(source, dict):
        return None
    total_vram_mib = _routine_integer(vram_mib)
    memory_used_mib = _routine_integer(source.get("memory_used_mib"))
    memory_used_pct = (
        round(memory_used_mib * 100 / total_vram_mib, 2)
        if memory_used_mib is not None and total_vram_mib and total_vram_mib > 0
        else None
    )
    observed_at = source.get("observed_at")
    return {
        "observed_at": observed_at if isinstance(observed_at, str) and observed_at else None,
        "memory_used_mib": memory_used_mib,
        "memory_free_mib": _routine_integer(source.get("memory_free_mib")),
        "memory_used_pct": memory_used_pct,
        "gpu_utilization_pct": _routine_integer(source.get("gpu_utilization_pct")),
        "memory_utilization_pct": _routine_integer(source.get("memory_utilization_pct")),
        "temperature_c": _routine_integer(source.get("temperature_c")),
    }


def _routine_lease_gpu_telemetry(gpu: dict[str, Any], *, vram_mib: Any) -> dict[str, Any] | None:
    """Project telemetry for one GPU held by the calling lease.

    The rolling average leads because a tuning decision follows the sustained
    picture: a low sustained utilization points at the input pipeline, and the
    sustained free memory is what bounds a larger batch.  A single sample moves
    with whatever step the job happens to be in, so it stays alongside as
    ``current`` rather than being the number a caller reads first.
    """

    source = gpu.get("telemetry")
    if not isinstance(source, dict):
        return None
    return {
        "recent_average": _routine_recent_telemetry_average(source.get("lease_recent_average")),
        "current": _routine_gpu_telemetry(gpu, vram_mib=vram_mib),
    }


def _routine_lease_utilization(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize how well one lease is using the GPUs it holds.

    ``min_memory_free_mib`` and the laggard card are the two numbers a tuning
    decision turns on: the first bounds a larger batch across the whole lease,
    the second exposes one GPU holding a multi-GPU job back.  Averaging those
    two away would hide exactly the case worth acting on.
    """

    observed = [
        (row, average) for row in rows if isinstance(average := row.get("recent_average"), dict)
    ]
    if not observed:
        return {"telemetry_gpu_count": 0}

    def collect(field: str) -> list[int | float]:
        return [
            value
            for _row, average in observed
            if (value := _routine_number(average.get(field))) is not None
        ]

    def mean(values: list[int | float]) -> float | None:
        return round(sum(values) / len(values), 2) if values else None

    utilization = collect("gpu_utilization_pct")
    memory_free = collect("memory_free_mib")
    summary: dict[str, Any] = {
        "telemetry_gpu_count": len(observed),
        "recent_average": {
            "gpu_utilization_pct": mean(utilization),
            "memory_used_pct": mean(collect("memory_used_pct")),
            "memory_utilization_pct": mean(collect("memory_utilization_pct")),
            "min_memory_free_mib": min(memory_free) if memory_free else None,
        },
    }
    if len(utilization) > 1:
        summary["gpu_utilization_spread_pct"] = round(max(utilization) - min(utilization), 2)
        slowest_row, slowest_value = min(
            (
                (row, value)
                for row, average in observed
                if (value := _routine_number(average.get("gpu_utilization_pct"))) is not None
            ),
            key=lambda item: item[1],
        )
        summary["slowest_gpu"] = {
            "gpu_id": slowest_row.get("gpu_id"),
            "index": slowest_row.get("index"),
            "gpu_utilization_pct": slowest_value,
        }
    return summary


def _lease_telemetry(payload: dict[str, Any], *, lease_id: str) -> dict[str, Any]:
    """Project per-card telemetry and utilization summary for one held lease."""

    data = payload.get("data")
    if not isinstance(data, dict):
        return _routine_lease_view(lease_id, [], [], None)
    held = next(
        (item for item in data.get("leases", []) if isinstance(item, dict) and item.get("id") == lease_id),
        None,
    )
    allocations = held.get("allocations", []) if held else []
    delegated = [item for item in allocations if item.get("release_granularity") == "allocation"]
    if delegated:
        rows = []
        for allocation in delegated:
            for location in allocation["locations"]:
                for device in location["devices"]:
                    row: dict[str, Any] = {
                        "server_id": allocation["endpoint_id"],
                        "allocation_id": allocation["id"],
                        "node": location["node"],
                        "gpu_id": device["gpu_uuid"],
                        "index": device.get("physical_index"),
                        "device_selector": device.get("device_selector"),
                        "name": device.get("name"),
                        "vram_mib": device.get("total_vram_mib"),
                    }
                    if allocation["fresh"] and allocation["workload_fresh"]:
                        row.update(
                            {
                                "memory_used_mib": device.get("memory_used_mib"),
                                "gpu_utilization_pct": device.get("gpu_utilization_pct"),
                                "running_process_count": device.get("running_process_count"),
                            }
                        )
                    rows.append(row)
        return {
            "lease": {
                "lease_id": lease_id,
                "task": held.get("task_ref") if held else None,
                "allocations": delegated,
                "gpu_count": sum(
                    location["gpu_count"] for item in delegated for location in item["locations"]
                ),
            },
            "leased_gpus": rows,
        }

    leased_gpus: list[dict[str, Any]] = []
    lease_windows: list[dict[str, Any] | None] = []
    lease_task: str | None = None
    for gpu in data.get("gpus", []):
        if not isinstance(gpu, dict):
            continue
        lease = gpu.get("lease")
        if not isinstance(lease, dict) or lease.get("id") != lease_id:
            continue
        row = {
            "server_id": gpu.get("endpoint_id"),
            "gpu_id": gpu.get("gpu_uuid"),
            "index": gpu.get("gpu_index"),
            "name": gpu.get("name"),
            "vram_mib": gpu.get("total_vram_mib"),
        }
        telemetry = _routine_lease_gpu_telemetry(gpu, vram_mib=row["vram_mib"])
        if telemetry is not None:
            row.update(telemetry)
        source = gpu.get("telemetry")
        lease_windows.append(
            _routine_telemetry_window(source.get("lease_recent_average"))
            if isinstance(source, dict)
            else None
        )
        if lease_task is None:
            lease_task = lease.get("task_ref") or ROUTINE_UNNAMED_TASK
        leased_gpus.append(row)
    return _routine_lease_view(lease_id, leased_gpus, lease_windows, lease_task)


def _server_resource_nodes(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Project each endpoint's resource nodes joined with their observed GPUs."""

    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    endpoints = data.get("endpoints", [])
    observation_gpus = {
        gpu["id"]: gpu for gpu in data.get("gpus", []) if isinstance(gpu, dict) and "id" in gpu
    }
    return [
        {
            "server_id": endpoint["id"],
            **node,
            "gpus": [
                {
                    **{
                        key: observation_gpus[gpu_id].get(key)
                        for key in (
                            "id",
                            "gpu_uuid",
                            "gpu_index",
                            "name",
                            "total_vram_mib",
                            "compute_capability",
                            "telemetry",
                            "processes",
                        )
                    },
                    "status": CARD_STATUS_BY_STATE.get(observation_gpus[gpu_id].get("state"), "unknown"),
                }
                for gpu_id in node["gpu_ids"]
                if gpu_id in observation_gpus
            ],
        }
        for endpoint in endpoints
        if isinstance(endpoint, dict)
        for node in endpoint.get("resource_nodes", [])
    ]


def _routine_lease_view(
    lease_id: str,
    rows: list[dict[str, Any]],
    windows: list[dict[str, Any] | None],
    task: str | None,
) -> dict[str, Any]:
    """Project the caller's own lease: its GPUs, their telemetry and one summary."""

    if not rows:
        return {
            "no_leased_gpus": {
                "lease_id": lease_id,
                "reason": "lease_holds_no_visible_gpu",
                "message": (
                    "This lease has no visible GPU: it may have been released, reclaimed as "
                    "idle, or fall outside the server_id this call narrowed to."
                ),
            }
        }
    lease: dict[str, Any] = {"lease_id": lease_id, "gpu_count": len(rows)}
    if task is not None:
        lease["task"] = task
    shared_window = _routine_shared_telemetry_window(windows)
    if shared_window is not None:
        lease["telemetry_window"] = shared_window
    else:
        # A partially failing collector cycle is not smoothed into one window.
        for row, window in zip(rows, windows, strict=True):
            if window is not None:
                row["window_override"] = window
    lease.update(_routine_lease_utilization(rows))
    return {"lease": lease, "leased_gpus": rows}


# ---- task sessions --------------------------------------------------------

_SESSION_ID = secrets.token_hex(16)
_session_state: dict[str, Any] = {}

RETRYABLE_REFUSALS = frozenset({
    "no_capacity", "allocation_unconfirmed", "keepalive_helper_unreachable",
    "lease_holder_recently_alive", "conflict_observation_stale", "conflict_observation_incomplete",
    "observation_pending", "capacity_unknown", "observation_stale",
})
_ASK_A_PERSON = "Ask the user to review the task in ServerPilot."


def _invalid(message: str, *, code: str = "invalid_arguments") -> BrokerClientError:
    return BrokerClientError(message, code=code, status_code=422)


def _refusal(exc: BrokerClientError, *, run: str | None = None) -> dict[str, Any]:
    code = exc.code or ("invalid_arguments" if exc.status_code == 422 else "broker_unavailable")
    details = dict(exc.details)
    if run and code in {"epoch_conflict", "process_set_changed", "card_in_use", "job_changed", "version_required"}:
        details["scope"] = {"run": run}
    error: dict[str, Any] = {
        "code": code,
        "message": str(exc).split(": ", 2)[-1] if str(exc).startswith("broker HTTP") else str(exc),
        "retryable": code in RETRYABLE_REFUSALS or exc.unsent,
    }
    retry_after = details.pop("retry_after_seconds", None)
    if retry_after is not None:
        error["retry_after_seconds"] = retry_after
    if code == "project_required":
        details.pop("tool", None)
        error["next"] = {"human": "Provide the workspace or repository name as project."}
    elif code in {"conflict_process_present", "lease_forbidden", "takeover_project_mismatch"}:
        error["next"] = {"human": _ASK_A_PERSON}
    elif code == "gpu_count_too_large" and not details.get("grows_on"):
        error["next"] = {"human": "No single server fits. Confirm a different target or parallelism."}
    elif code in {"project_expired", "project_cleared", "project_scope", "project_queue_disabled"}:
        error["next"] = {"human": "Confirm the permitted scope. Do not change delegation yourself."}
    elif code in {"process_set_changed", "card_in_use", "state_changed", "target_changed", "job_changed", "epoch_conflict", "group_selection_required", "task_is_job",
                  "lease_taken_over", "server_group_not_found", "endpoint_not_found",
                  "task_already_held", "duplicate_command", "lease_not_found", "job_not_found",
                  "no_capacity", "project_changed", "project_quota", "card_not_held", "resize_unsupported",
                  "server_group_changed", "endpoint_changed", "duration_required", "version_required"}:
        tasks = details.get("tasks") or []
        duplicates = details.get("duplicates") or []
        target = tasks[0] if len(tasks) == 1 else None
        if len(duplicates) == 1:
            target = duplicates[0].get("existing_task")
        error["next"] = {"tool": "status", "args": {"task": target} if target else details.pop("scope", {})}
    elif code in {"allocation_unconfirmed", "lease_holder_recently_alive"}:
        error["next"] = {"retry": "Repeat the same call after retry_after_seconds."}
    if details:
        error["details"] = details
    return {"ok": False, "error": error}


async def _session_roots(context: Context | None) -> list[str]:
    if context is None:
        return []
    try:
        result = await context.session.list_roots()
    except Exception:
        # A client without roots answers with an error. Not having them is
        # what the fallbacks are for.
        return []
    return [str(root.uri) for root in result.roots]


def _client_info(context: Context | None) -> Any:
    try:
        params = context.session.client_params if context is not None else None
    except ValueError:
        # Outside a request there is no session to ask.
        return None
    return params.clientInfo if params is not None else None


def _project_session_id(project: str) -> str:
    """One broker session id per (MCP process, project).

    A long-lived MCP process can be shared across workspaces. Scoping the
    session id to the resolved project keeps each project's leases, heartbeats,
    and session rows isolated on the control plane.
    """

    return hashlib.sha256(f"{_SESSION_ID}:{project}".encode()).hexdigest()[:32]


async def _identity(
    context: Context | None,
    explicit: str | None = None,
    *,
    tool: str = "status",
) -> tuple[Any, str]:
    """The client for this process and call's project, registering once per project."""

    info = _client_info(context)
    actor = normalize_client(info.name if info is not None else None)
    has_explicit = bool(explicit and explicit.strip())
    roots = [] if has_explicit else await _session_roots(context)
    project = resolve_project(
        explicit=explicit,
        roots=roots,
        environment=os.environ,
        cwd=Path.cwd(),
        home=Path.home(),
    )
    if project is None:
        message = (
            "pass a valid project name (letters or digits, e.g. the repository or workspace name)"
            if has_explicit
            else "pass project (for example the repository or workspace name); this client gives no project root"
        )
        raise BrokerClientError(
            f"broker HTTP 400: project_required: {message}",
            code="project_required",
            status_code=400,
            details={"tool": tool},
        )
    session_id = _project_session_id(project)
    client = _session_client(actor)
    if isinstance(client, _AsyncBroker):
        client = _AsyncBroker(
            client._http,
            url=client.url,
            actor=client.actor,
            session_id=session_id,
        )
    registered: set[str] = _session_state.setdefault("registered", set())
    if tool != "status" and project not in registered:
        await _client_call(client, "post", "/api/v2/sessions", {
            "session_id": session_id,
            "client": actor,
            "client_version": info.version if info is not None else None,
            "project": project,
        })
        registered.add(project)
    return client, project


def _session_client(actor: str) -> Any:
    return _broker(actor)


def _cards_by_server(lease: dict[str, Any]) -> list[dict[str, Any]]:
    """Each server of a lease as something an agent can use without assembling it."""

    servers: list[dict[str, Any]] = []
    for resource in lease.get("resources", []):
        endpoint = resource.get("endpoint") or {}
        server: dict[str, Any] = {"server_id": endpoint.get("id")}
        ssh = _routine_ssh(endpoint)
        if ssh is not None:
            server["ssh"] = ssh
        if endpoint.get("workspace_path"):
            server["cwd"] = endpoint["workspace_path"]
        host_capacity = resource.get("host_capacity")
        if isinstance(host_capacity, dict):
            for key in (
                "cpu_cores",
                "cpu_available_cores",
                "memory_total_mib",
                "memory_available_mib",
                "scope",
                "arch",
                "shm_available_mib",
                "disk_available_mib",
                "interconnect",
            ):
                if key in host_capacity:
                    server[key] = host_capacity[key]
        entry = resource.get("entry")
        if isinstance(entry, dict) and entry.get("kind") == "allocation":
            server["entry"] = entry
            server["allocation_id"] = resource.get("allocation_id")
            server["cards"] = [
                {"node": location["node"], "gpu_id": device["gpu_uuid"],
                 "selector": device.get("device_selector"),
                 "name": device.get("name"), "vram_mib": device.get("total_vram_mib")}
                for location in resource.get("locations", [])
                for device in location["devices"]
            ]
        else:
            server["env"] = {
                "CUDA_DEVICE_ORDER": resource.get("cuda_device_order"),
                "CUDA_VISIBLE_DEVICES": resource.get("cuda_visible_devices"),
            }
            server["cards"] = [
                {
                    "gpu_id": gpu.get("gpu_uuid"),
                    "index": gpu.get("gpu_index"),
                    "selector": gpu.get("cuda_ordinal"),
                    "name": gpu.get("name"),
                    "vram_mib": gpu.get("total_vram_mib"),
                    **(
                        {"compute_capability": gpu["compute_capability"]}
                        if gpu.get("compute_capability")
                        else {}
                    ),
                }
                for gpu in resource.get("gpus", [])
            ]
        servers.append(server)
    return servers


async def _post(client: Any, path: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        return await _client_call(client, "post", path, body)
    except BrokerClientError as exc:
        if not exc.unsent:
            raise
    # Nothing reached the control plane, and repeating a task returns its lease.
    return await _client_call(client, "post", path, body)


def _compact_cores(value: Any) -> int | float | None:
    number = _routine_number(value)
    if number is None:
        return None
    rounded = round(float(number), 2)
    return int(rounded) if rounded.is_integer() else rounded


def _is_direct_cpu_endpoint(endpoint: dict[str, Any], gpus: list[dict[str, Any]]) -> bool:
    if is_plugin_profile(str(endpoint.get("observation_profile") or "")):
        return False
    if any(gpu.get("endpoint_id") == endpoint.get("id") and gpu.get("present") is not False for gpu in gpus):
        return False
    kind = endpoint.get("resource_kind")
    if kind == "cpu_only":
        return True
    return bool(
        kind == "unknown"
        and endpoint.get("expected_gpu_count") is None
        and (endpoint.get("monitor") or {}).get("status") == "ONLINE"
        and isinstance(endpoint.get("host_telemetry"), dict)
    )


def _server_view(endpoint: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Server-level metadata beside `nodes[]` on `status(server=...)`."""

    monitor = endpoint.get("monitor") if isinstance(endpoint.get("monitor"), dict) else {}
    status = str(monitor.get("status") or "PENDING").lower()
    view: dict[str, Any] = {
        "server_id": endpoint.get("id"),
        "resource_kind": endpoint.get("resource_kind"),
        "status": status,
    }
    if endpoint.get("workspace_path"):
        view["cwd"] = endpoint["workspace_path"]
    if is_plugin_profile(str(endpoint.get("observation_profile") or "")) or endpoint.get("scheduler_capacity"):
        view["provider"] = True
    elif _is_direct_cpu_endpoint(endpoint, data.get("gpus", [])):
        ssh = _routine_ssh(endpoint)
        if ssh is not None:
            view["ssh"] = ssh
    elif endpoint.get("ssh_user"):
        view["ssh_user"] = endpoint["ssh_user"]
    return view


def _lease_host_telemetry(payload: dict[str, Any], detail: dict[str, Any]) -> list[dict[str, Any]]:
    """Project host CPU and memory telemetry for the node(s) holding one lease."""

    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    targets: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in detail.get("leased_gpus", []):
        server_id = row.get("server_id")
        if not isinstance(server_id, str) or not server_id:
            continue
        node_id = row.get("node") if isinstance(row.get("node"), str) and row.get("node") else "self"
        key = (server_id, node_id)
        if key not in seen:
            seen.add(key)
            targets.append(key)
    if not targets:
        return []
    nodes_by_key = {
        (endpoint["id"], node.get("node_id")): node
        for endpoint in data.get("endpoints", [])
        if isinstance(endpoint, dict) and isinstance(endpoint.get("id"), str)
        for node in endpoint.get("resource_nodes", [])
        if isinstance(node, dict)
    }
    hosts: list[dict[str, Any]] = []
    for server_id, node_id in targets:
        node = nodes_by_key.get((server_id, node_id))
        if node is None:
            continue
        host_telemetry = node.get("host_telemetry") or {}
        capacity = host_telemetry.get("capacity") or {}
        if not capacity:
            continue
        fresh = bool(node.get("fresh"))
        usage = node.get("usage") if isinstance(node.get("usage"), dict) else {}
        host_row: dict[str, Any] = {
            "server_id": server_id,
            "fresh": fresh,
            "cpu_cores": _compact_cores(capacity.get("cpu_cores")),
            "cpu_available_cores": _compact_cores(capacity.get("cpu_available_cores")) if fresh else None,
            "cpu_utilization_pct": _routine_number(usage.get("cpu_utilization_pct")) if fresh else None,
            "memory_total_mib": _routine_integer(capacity.get("memory_total_mib")),
            "memory_available_mib": _routine_integer(capacity.get("memory_available_mib")) if fresh else None,
            "memory_used_pct": _routine_number(usage.get("memory_used_pct")) if fresh else None,
        }
        if host_telemetry.get("shm_total_mib") is not None:
            host_row["shm_available_mib"] = (
                _routine_integer(host_telemetry.get("shm_available_mib")) if fresh else None
            )
        ws_disk = host_telemetry.get("workspace_disk")
        if isinstance(ws_disk, dict):
            host_row["disk_available_mib"] = (
                _routine_integer(ws_disk.get("available_mib")) if fresh else None
            )
        if node_id != "self":
            host_row["node"] = node_id
        hosts.append(host_row)
    return hosts


def _node_disk_view(disk: Any, *, fresh: bool) -> dict[str, Any] | None:
    if not isinstance(disk, dict) or not isinstance(disk.get("mount"), str):
        return None
    total_mib = _routine_integer(disk.get("total_mib"))
    if total_mib is None:
        return None
    return {
        "mount": disk["mount"],
        "total_mib": total_mib,
        "available_mib": _routine_integer(disk.get("available_mib")) if fresh else None,
    }


def _node_view(node: dict[str, Any]) -> dict[str, Any]:
    """One node as facts to reason from, without every timestamp behind them."""

    fresh = bool(node.get("fresh"))
    host_telemetry = node.get("host_telemetry") or {}
    capacity = host_telemetry.get("capacity") or {}
    cards = []
    for gpu in node.get("gpus", []):
        telemetry = gpu.get("telemetry") or {}
        card: dict[str, Any] = {
            "gpu_id": gpu.get("gpu_uuid"),
            "index": gpu.get("gpu_index"),
            "name": gpu.get("name"),
            "vram_mib": gpu.get("total_vram_mib"),
            "status": gpu.get("status"),
            "memory_used_mib": telemetry.get("memory_used_mib"),
            "memory_free_mib": telemetry.get("memory_free_mib"),
            "utilization_pct": telemetry.get("gpu_utilization_pct"),
            "processes": [
                {"pid": item.get("pid"), "user": item.get("username"), "memory_mib": item.get("used_memory_mib")}
                for item in gpu.get("processes") or []
            ],
        }
        if gpu.get("compute_capability"):
            card["compute_capability"] = gpu["compute_capability"]
        cards.append(card)
    view: dict[str, Any] = {
        "server_id": node.get("server_id"),
        "node": node.get("node_id"),
        "fresh": fresh,
        "observed_at": node.get("observed_at"),
        "error_code": node.get("error_code"),
        "usage": node.get("usage"),
        "cpu_cores": _compact_cores(capacity.get("cpu_cores")),
        "cpu_available_cores": _compact_cores(capacity.get("cpu_available_cores")) if fresh else None,
        "memory_total_mib": _routine_integer(capacity.get("memory_total_mib")),
        "memory_used_mib": _routine_integer(capacity.get("memory_used_mib")) if fresh else None,
        "memory_available_mib": _routine_integer(capacity.get("memory_available_mib")) if fresh else None,
        "cards": cards,
    }
    if capacity.get("cpu_scope") == "container":
        view["cpu_scope"] = "container"
    elif fresh and host_telemetry.get("load_1m") is not None:
        view["load_1m"] = _routine_number(host_telemetry.get("load_1m"))
    if capacity.get("memory_scope") == "container":
        view["memory_scope"] = "container"
    if host_telemetry.get("cpu_arch"):
        view["arch"] = host_telemetry["cpu_arch"]
    if host_telemetry.get("shm_total_mib") is not None:
        view["shm_total_mib"] = _routine_integer(host_telemetry.get("shm_total_mib"))
        view["shm_available_mib"] = (
            _routine_integer(host_telemetry.get("shm_available_mib")) if fresh else None
        )
    ws_disk = _node_disk_view(host_telemetry.get("workspace_disk"), fresh=fresh)
    if ws_disk is not None:
        view["workspace_disk"] = ws_disk
    tmp_disk = _node_disk_view(host_telemetry.get("tmp_disk"), fresh=fresh)
    if tmp_disk is not None and (ws_disk is None or tmp_disk["mount"] != ws_disk["mount"]):
        view["tmp_disk"] = tmp_disk
    raw_disks = host_telemetry.get("disks")
    if isinstance(raw_disks, list) and raw_disks:
        projected_disks = [
            projected
            for item in raw_disks
            if (projected := _node_disk_view(item, fresh=fresh)) is not None
        ]
        if projected_disks:
            view["disks"] = projected_disks
    if host_telemetry.get("gpu_driver_version"):
        view["driver_version"] = host_telemetry["gpu_driver_version"]
    if host_telemetry.get("gpu_interconnect"):
        view["interconnect"] = host_telemetry["gpu_interconnect"]
    return view


_KEEP_ZERO_OR_NULL_CAPACITY_KEYS = frozenset({
    "free",
    "largest_block",
    "cpu_available_cores",
    "memory_available_mib",
    "shm_available_mib",
    "disk_available_mib",
    "tmp_available_mib",
})


def _clean(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # largest_block=null means unknown, and cpu/memory_available 0 vs null
    # distinguishes saturated from stale/unobservable.
    return [{key: value for key, value in group.items()
             if value not in (None, 0) or key in _KEEP_ZERO_OR_NULL_CAPACITY_KEYS}
            for group in groups]


LEASE_SUMMARY_KEYS = ("recent_average", "slowest_gpu")

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
_ACTS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
_RETURNS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)
_CONTROL = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)

ProjectName = Annotated[str | None, Field(description=_PROJECT_DESCRIPTION)]
Run = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$", description="Exact run from status")]
Count = Annotated[int, Field(ge=1, le=1024, description=ROUTINE_GPU_COUNT_DESCRIPTION)]
Duration = Annotated[int, Field(ge=60, le=2592000, description="Seconds. Required for cluster allocations")]
Cores = Annotated[float, Field(ge=0, le=4096)]
Memory = Annotated[int, Field(ge=0, le=16 * 1024 * 1024)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Needs(_Input):
    gpu_count: Count
    min_available_cpu_cores: Cores | None = None
    min_available_memory_mib: Memory | None = None
    duration_seconds: Duration | None = None


class JobReference(_Input):
    run: Run
    attempt: int = Field(ge=1)
    version: str = Field(min_length=1)


class QueuedJob(_Input):
    task: str = Field(min_length=1, max_length=255)
    command: str = Field(min_length=1, max_length=20000)
    gpu_count: Count = 1
    max_gpus: Count | None = None
    group: str | None = None
    server: str | None = None
    cwd: str | None = None
    after: list[str] = Field(default_factory=list, max_length=50)
    retries: int = Field(default=0, ge=0, le=5)
    duration_seconds: Duration | None = None
    run: Run | None = None
    attempt: int | None = Field(default=None, ge=1)
    version: str | None = None


class Guide(_Input):
    """One or two verified facts per topic. Omit to preserve, null to remove."""

    environment: str | None = None
    data: str | None = None
    network: str | None = None
    storage: str | None = None


class HostKey(_Input):
    """Copy from the challenge only after the user verifies this host, port and key."""

    host: str
    port: int = Field(ge=1, le=65535)
    fingerprint: str
    confirmation: str
    algorithm: str | None = None
    replacing: bool | None = None


def _defined(**values: Any) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def _selector(kind: str, key: str) -> str:
    """Normalize only the cache key. The broker still checks the original SSH account."""
    key = key.strip()
    if kind == "group":
        return unicodedata.normalize("NFC", key)
    try:
        if key.split(maxsplit=1)[:1] == ["ssh"] and len(key) > 3:
            host, port, _ = parse_ssh(key)
        elif ":" in key:
            host, port = split_address(key)
        else:
            return key
    except ValueError:
        return key
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _remember(project: str, kind: str, key: str, version: str | None, *, summary: bool = False) -> None:
    if version:
        # A routine fleet refresh is not a review of a changed target.
        versions = _session_state.setdefault("versions", {})
        key = _selector(kind, key)
        if summary:
            versions.setdefault((project, kind, key), version)
        else:
            versions[project, kind, key] = version


def _remember_server(project: str, item: dict[str, Any], *, summary: bool = False) -> None:
    host = item.get("host")
    port = item.get("port")
    address = None
    if host and port:
        address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    for name in (item["id"], item.get("ssh_alias"), address):
        if name:
            _remember(project, "server", name, item.get("version"), summary=summary)


async def _directory(client: Any, project: str, kind: str, key: str, *,
                     writing: bool = False, version: str | None = None) -> dict[str, Any]:
    if not key.strip():
        raise _invalid(f"Supply a {kind} name.")
    versions = _session_state.get("versions", {})
    cached = versions.get((project, kind, _selector(kind, key)))
    expected = version if version is not None else cached if writing else None
    try:
        doc = await _client_call(client, "get", "/api/v2/directory",
                                 params=_defined(**{kind: key}, expected_version=expected))
    except BrokerClientError as exc:
        if exc.code == "state_changed":
            exc.details["scope"] = {kind: key}
        raise
    item = doc["server_group" if kind == "group" else "endpoint"]
    if writing and version is None and kind == "server":
        # A newly assigned alias may be unknown, even for a reviewed server.
        expected = versions.get((project, kind, item["id"]), expected)
    if expected is not None and item.get("version") != expected:
        raise BrokerClientError(
            "Target changed. Inspect the current target before editing.", code="state_changed",
            status_code=409, details={"scope": {kind: key}},
        )
    if kind == "server":
        _remember_server(project, item, summary=True)
        if parent := doc.get("server_group"):
            _remember(project, "group", parent["display_name"], parent.get("version"), summary=True)
    else:
        _remember(project, kind, key, item.get("version"), summary=True)
        if not writing:
            for endpoint in doc.get("endpoints", []):
                _remember_server(project, endpoint, summary=True)
    return doc


async def _target(client: Any, project: str, group: str | None, server: str | None,
                  *, writing: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    body: dict[str, Any] = {}
    doc: dict[str, Any] = {}
    if group is not None:
        doc = await _directory(client, project, "group", group, writing=writing)
        entry = doc["server_group"]
        body.update(_defined(server_group_id=entry["id"], group_version=entry.get("version")))
    if server is not None:
        doc = await _directory(client, project, "server", server, writing=writing)
        entry = doc["endpoint"]
        if group is not None and entry.get("server_group_id") != body["server_group_id"]:
            raise _invalid("This server is outside the requested group.", code="server_not_in_group")
        body.update(_defined(server_id=entry["id"], server_version=entry.get("version")))
    return body, doc


def _guides(doc: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    group = doc.get("server_group") or {}
    if group:
        result["group"] = group["display_name"]
    for scope, entry in (("group", group), ("server", doc.get("endpoint") or {})):
        if entry.get("guide"):
            result[f"{scope}_guide"] = entry["guide"]
            if entry.get("guide_sources"):
                result[f"{scope}_sources"] = entry["guide_sources"]
    return result


def _runs(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep one reference name across actions, overview and delegation."""
    return [{("run" if k == "job_id" else k): v for k, v in row.items() if k != "server_group_id"}
            for row in items]


def _delegation(policy: dict[str, Any]) -> dict[str, Any]:
    return {**policy, "queued": _runs(policy.get("queued", []))}


def _job_view(job: dict[str, Any], *, include_spec: bool = False) -> dict[str, Any]:
    keys = (
        "task", "state", "position", "waiting_for", "attempt", "version", "server_id",
        "pinned_server_id", "gpu_count", "max_gpus", "expected_start", "started_at",
        "expected_end", "progress", "progress_label", "ended_at", "exit_code", "end_reason",
        "log_path", "delivery", "pending_action", "control_result", "sync_error", "synced_at",
        "wait_reason", "progress_source", "offline_ready", "group", "moving_to",
        "blocked_by", "project_change_pending",
    )
    if include_spec:
        keys += ("command", "cwd", "duration_seconds", "after", "retries")
    view = {k: job[k] for k in keys if k in job and (job[k] is not None or k == "ended_at")}
    if job.get("job_id"):
        view["run"] = job["job_id"]
    if job.get("server_group_name"):
        view["group"] = job["server_group_name"]
    if job.get("gpu_min") and job.get("gpu_max", 0) > job["gpu_min"]:
        view.update(gpu_min=job["gpu_min"], max_gpus=job["gpu_max"])
    return view


async def _task_view(client: Any, project: str, task: str | None, run: str | None) -> dict[str, Any]:
    return await _client_call(client, "get", "/api/v2/leases/status",
                              params=_defined(project=project, task=task, run=run))


async def _inspect_task(client: Any, project: str, task: str | None, run: str | None,
                        telemetry: bool) -> dict[str, Any]:
    view = dict(await _task_view(client, project, task, run))
    if "job" in view:
        lease_id = view["job"].get("lease_id")
        view["job"] = _job_view(view["job"], include_spec=True)
        running = view["job"]["state"] == "running"
    else:
        lease_id = view["run"] = view.pop("lease_id")
        view["version"] = view.pop("resource_epoch")
        detail = view.pop("lease", None)
        if detail is not None:
            _session_state.setdefault("processes", {})[project, lease_id, view["version"]] = detail["process_keys"]
            view["observed_process_count"] = len(set(detail["process_keys"]))
        running = "ended" not in view
    if telemetry and running and lease_id:
        payload = await _client_call(client, "snapshot")
        detail = _lease_telemetry(payload, lease_id=lease_id)
        metrics: dict[str, Any] = {
            "cards": [
                {key: value for key, value in row.items() if key not in {"name", "server_id"}}
                for row in detail.get("leased_gpus", [])
            ],
            "summary": {key: (detail.get("lease") or {}).get(key) for key in LEASE_SUMMARY_KEYS},
        }
        if hosts := _lease_host_telemetry(payload, detail):
            metrics["hosts"] = hosts
        view["telemetry"] = metrics
    return {"ok": True, **view}


async def _overview(client: Any, project: str) -> dict[str, Any]:
    capacity = await _client_call(client, "get", "/api/v2/capacity")
    groups = _clean(capacity["groups"])
    cpu_nodes = [dict(node) for node in capacity.get("cpu_nodes") or []]
    for row in groups + cpu_nodes:
        row.pop("server_group_id", None)
        row.pop("notes", None)
        name = row.get("name") or row.get("group")
        if name:
            _remember(project, "group", name, row.pop("group_version", None) or row.pop("version", None),
                      summary=True)
        if row.get("server_id"):
            _remember(project, "server", row["server_id"], row.pop("version", None), summary=True)
    listing = await _client_call(client, "get", "/api/v2/leases/mine", params={"project": project})
    for category in ("mine", "recoverable", "abandoned"):
        for entry in listing.get(category, []):
            if category == "mine" and entry.get("project") == project:
                entry.pop("project")
            entry["run"] = entry.pop("lease_id")
            if "resource_epoch" in entry:
                entry["version"] = entry.pop("resource_epoch")
    jobs = listing.get("jobs") or {}
    if "active" in jobs:
        jobs["active"] = _runs(jobs["active"])
    response = await _client_call(client, "get", "/api/v2/projects", params={"project": project})
    for policy in response["projects"]:
        if policy["state"] != "none":
            listing["delegation"] = _delegation(policy)
    return {"ok": True, "project": project, "groups": groups, "cpu_nodes": cpu_nodes, **listing}


@mcp.tool(annotations=_READ)
async def status(
    task: str | None = None,
    run: Run | None = None,
    group: str | None = None,
    server: str | None = None,
    needs: Needs | None = None,
    telemetry: bool = False,
    project: ProjectName = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Read capacity and project activity, a group, a server (name, host:port or full SSH command to check the account), or one task/run. needs checks placement without taking cards. No heartbeat."""

    try:
        if (task is not None or run is not None) and (
            (task is not None and run is not None) or group is not None or server is not None or needs
        ):
            raise _invalid("Inspect either task or run separately from resources.")
        client, resolved = await _identity(context, project)
        if task is not None or run is not None:
            return await _inspect_task(client, resolved, task, run, telemetry)
        if telemetry:
            raise _invalid("Telemetry requires a task or run.")
        if group is None and server is None and needs is None:
            return await _overview(client, resolved)
        target, doc = await _target(client, resolved, group, server, writing=False)
        if needs is not None:
            preview = await _client_call(client, "get", "/api/v2/leases/preview", params={
                "project": resolved, **target, **needs.model_dump(exclude_none=True),
            })
            return {"ok": True, "preview": preview, **_guides(doc)}
        if server is not None:
            server_id = target["server_id"]
            payload = await _client_call(client, "snapshot", endpoint_id=server_id)
            endpoint = next((item for item in payload["data"].get("endpoints", [])
                             if item.get("id") == server_id), None)
            if endpoint is None:
                raise _invalid(f"No server {server}.", code="endpoint_not_found")
            detail = _server_view(endpoint, payload["data"])
            detail.update(_defined(version=doc["endpoint"].get("version")), **_guides(doc))
            _remember_server(resolved, doc["endpoint"])
            return {"ok": True, "server": detail,
                    "nodes": [_node_view(node) for node in _server_resource_nodes(payload)]}
        entry = doc["server_group"]
        _remember(resolved, "group", group, entry["version"])
        members = [{"server_id": item["id"], "host": item["host"], "port": item["port"],
                    **({"has_guide": True} if item.get("has_guide") else {})}
                   for item in doc.get("endpoints", [])]
        return {"ok": True, **_guides(doc), "version": entry["version"],
                "cwd": entry.get("workspace_path"), "description": entry.get("description"), "servers": members}
    except BrokerClientError as exc:
        return _refusal(exc)


@mcp.tool(annotations=_ACTS)
async def allocate(
    task: Annotated[str | None, Field(min_length=1, max_length=255)] = None,
    gpu_count: Count | None = None,
    group: str | None = None,
    server: str | None = None,
    duration_seconds: Duration | None = None,
    min_available_cpu_cores: Cores | None = None,
    min_available_memory_mib: Memory | None = None,
    action: Literal["acquire", "resume", "heartbeat", "resize"] = "acquire",
    run: Run | None = None,
    version: int | None = None,
    authorized_once: bool = False,
    project: ProjectName = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Acquire for immediate use (task, default 1 GPU), resume or heartbeat by run, or resize by run, version and new total gpu_count."""

    try:
        if action == "acquire" and (not task or run is not None or version is not None):
            raise _invalid("Acquire needs a task, without an existing run or version.")
        acquire_options = _defined(task=task, duration_seconds=duration_seconds,
                                   min_available_cpu_cores=min_available_cpu_cores,
                                   min_available_memory_mib=min_available_memory_mib)
        if action != "acquire" and (not run or acquire_options or authorized_once):
            raise _invalid(f"{action} requires a run. Task and launch constraints apply only to acquire.")
        if action == "resize" and (version is None or gpu_count is None):
            raise _invalid("Resize requires the observed version and new total gpu_count.")
        if action in {"heartbeat", "resume"} and any(x is not None for x in (version, gpu_count, group, server)):
            raise _invalid(f"{action} takes only run and project.")
        client, resolved = await _identity(context, project, tool="allocate")
        target, doc = await _target(client, resolved, group, server)
        body: dict[str, Any] = {"project": resolved, **target}
        if action == "acquire":
            body.update(acquire_options, gpu_count=gpu_count if gpu_count is not None else 1,
                        authorized_once=authorized_once)
            path = "/api/v2/leases"
        else:
            path = f"/api/v2/leases/{run}/{action}"
            if action == "resize":
                body.update(expected_epoch=version, gpu_count=gpu_count)
        payload = await _post(client, path, body)
        lease = payload["lease"]
        answer = {
            "ok": True, "run": lease["id"], "version": lease["resource_epoch"],
            "existing": bool(payload.get("existing")), "servers": _cards_by_server(lease),
            "heartbeat_within_seconds": payload.get("heartbeat_within_seconds"),
        }
        for key in ("idle_reclaim_seconds", "changes", "removed_gpu_ids", "added_gpu_ids"):
            if payload.get(key):
                answer[key] = payload[key]
        if payload.get("added_gpu_ids"):
            answer["restart_required"] = True
        if action != "heartbeat":
            for endpoint in answer["servers"]:
                # The claim is already committed. Never hide the run if a follow-up read fails.
                try:
                    if (doc.get("endpoint") or {}).get("id") == endpoint["server_id"]:
                        selected = doc
                    else:
                        selected = await _directory(client, resolved, "server", endpoint["server_id"])
                except BrokerClientError:
                    endpoint["guide_unavailable"] = True
                else:
                    endpoint.update(_guides(selected))
        if action == "acquire":
            launch = ("Existing allocation. Check status(run=...) and the job log before starting anything. "
                      "Do not launch a duplicate." if answer["existing"] else "Enter servers[] and start now.")
            answer["next"] = (f"{launch} Use allocate(action='heartbeat',run=...) while running. "
                              "Call release(run,version) when done or if the next run will not start soon.")
            if answer.get("idle_reclaim_seconds"):
                answer["next"] += (
                    f" Keepalive reclaims idle cards after {answer['idle_reclaim_seconds'] // 60} min "
                    "even with heartbeats."
                )
        return answer
    except BrokerClientError as exc:
        return _refusal(exc)


@mcp.tool(annotations=_ACTS)
async def queue(
    jobs: Annotated[list[QueuedJob | JobReference], Field(min_length=1, max_length=200)],
    action: Literal["submit", "replace", "reorder"] = "submit",
    request_id: Annotated[str | None, Field(min_length=1, max_length=100, description="Stable across retries of the exact submit or replace batch")] = None,
    authorized_once: bool = False,
    project: ProjectName = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Queue unattended commands. Replace includes task, full new spec, run, attempt and version. Reorder takes just the ordered references of waiting jobs."""
    try:
        client, resolved = await _identity(context, project, tool="queue")
        batch: list[dict[str, Any]] = []
        targets: dict[tuple[str | None, str | None], dict[str, Any]] = {}
        for item in jobs:
            if action == "reorder":
                if not isinstance(item, JobReference) or request_id is not None or authorized_once or len(jobs) < 2:
                    raise _invalid("Reorder requires at least two {run,attempt,version} references only.")
                batch.append({"job_id": item.run, "attempt": item.attempt, "version": item.version})
                continue
            if not isinstance(item, QueuedJob):
                raise _invalid("Each command needs a task and a command.")
            ref = (item.run, item.attempt, item.version)
            if action == "replace" and None in ref:
                raise _invalid("Replace requires run, attempt and version from status.")
            if action == "submit" and any(x is not None for x in ref):
                raise _invalid("Use replace for an existing job.")
            key = (item.group, item.server)
            if key not in targets:
                targets[key], _ = await _target(client, resolved, *key)
            spec = item.model_dump(exclude={"group", "server", "run"}, exclude_none=True)
            if item.run:
                spec["job_id"] = item.run
            batch.append({**spec, **targets[key]})
        body: dict[str, Any] = {"project": resolved, "jobs": batch}
        path = "/api/v2/jobs"
        if action == "reorder":
            path += "/reorder"
        else:
            body.update(replace=action == "replace", authorized_once=authorized_once)
        options: dict[str, Any] = {}
        if request_id is not None:
            options["idempotency_key"] = hashlib.sha256(f"{resolved}:{request_id}".encode()).hexdigest()
        payload = await _client_call(client, "post", path, body, **options)
        answer = {
            "ok": True, "jobs": [_job_view(job) for job in payload["jobs"]],
            "next": "Check status(run=...) for delivery, progress and exit. Only offline_ready means the server can proceed offline.",
        }
        if payload.get("replaced"):
            answer["replaced"] = payload["replaced"]
        if payload.get("pending_replacements"):
            answer["pending_replacements"] = payload["pending_replacements"]
        if payload.get("existing_queued"):
            answer["existing_queued"] = _runs(payload["existing_queued"])
            answer["next"] += " Review existing_queued for stale commands before submitting more."
        return answer
    except BrokerClientError as exc:
        return _refusal(exc)


@mcp.tool(annotations=_RETURNS)
async def release(
    run: Run,
    version: Annotated[int | None, Field(ge=0)] = None,
    gpu_ids: Annotated[list[str] | None, Field(min_length=1)] = None,
    outcome: Literal["completed", "failed", "abandoned", "cancelled"] = "completed",
    project: ProjectName = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Return verified idle cards only. Pass the run and version, optionally a subset of gpu_ids. Never signals a process or cancels a job."""
    try:
        client, resolved = await _identity(context, project, tool="release")
        try:
            view = await _task_view(client, resolved, None, run)
        except BrokerClientError as exc:
            if exc.code != "lease_forbidden" or gpu_ids is not None:
                raise
            return await _release_abandoned(client, resolved, run)
        if "job" in view:
            raise _invalid("Queued jobs return cards on exit. Use task_control for explicit cancellation.", code="task_is_job")
        if "ended" in view:
            return {"ok": True, "run": run, "ended": True}
        if version is None:
            raise _invalid("Read status(run=...) and pass the observed version.", code="version_required")
        payload = await _client_call(client, "post", f"/api/v2/leases/{run}/release", _defined(
            project=resolved, expected_epoch=version, outcome=outcome, gpu_ids=gpu_ids))
        answer: dict[str, Any] = {"ok": True, "run": run, "ended": payload["ended"]}
        if payload.get("removed_gpu_ids"):
            answer["removed"] = payload["removed_gpu_ids"]
        if not answer["ended"]:
            answer["servers"] = _cards_by_server(payload["lease"])
            answer["version"] = payload["lease"]["resource_epoch"]
        return answer
    except BrokerClientError as exc:
        return _refusal(exc, run=run)


@mcp.tool(annotations=_CONTROL)
async def task_control(
    action: Literal["cancel_waiting", "stop_running"],
    run: Run,
    version: str | int,
    attempt: Annotated[int | None, Field(ge=1)] = None,
    project: ProjectName = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Act on one observed run only. Queued commands require attempt. For interactive stops first inspect status(run=...) in this client. Never convert cancel_waiting to stop_running."""
    try:
        client, resolved = await _identity(context, project, tool="task_control")
        view = await _task_view(client, resolved, None, run)
        if "job" in view:
            if attempt is None or not isinstance(version, str):
                raise _invalid("Copy the queued job's attempt and version from status.")
            payload = await _client_call(client, "post", "/api/v2/jobs/cancel", {
                "project": resolved, "task": view["job"]["task"], "job_id": run,
                "version": version, "attempt": attempt, "action": action,
            })
            return {"ok": True, "job": _job_view(payload["job"])}
        if action != "stop_running" or attempt is not None or not isinstance(version, int):
            raise _invalid("An interactive run takes stop_running and its numeric version only.")
        # An observation made while executing the stop cannot authorize it.
        # Process identities can change without any change to the assigned cards.
        keys = _session_state.get("processes", {}).get((resolved, run, version))
        if keys is None:
            raise _invalid("Inspect status(run=...) in this client before confirming a stop.",
                           code="version_required")
        payload = await _client_call(client, "post", f"/api/v2/leases/{run}/stop", {
            "project": resolved, "expected_epoch": version, "expected_process_keys": keys,
        })
        return {"ok": True, "run": run, "ended": payload["ended"],
                "stopped_processes": payload.get("stopped_processes", [])}
    except BrokerClientError as exc:
        return _refusal(exc, run=run)


async def _mutation(client: Any, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    arguments = {"params": body} if method == "DELETE" else {"json_body": body}
    return await _client_call(client, "request", method, path,
                              idempotency_key=secrets.token_hex(16), **arguments)


def _check_options(action: str, options: dict[str, Any], allowed: set[str]) -> None:
    if extra := options.keys() - allowed:
        raise _invalid(f"{action} does not accept {', '.join(sorted(extra))}.")


class Keepalive(_Input):
    """Target percentages. Omitted targets keep their configured values."""

    enabled: bool
    target_utilization_pct: int | None = None
    target_gpu_memory_pct: int | None = None
    target_cpu_pct: int | None = None
    target_memory_pct: int | None = None


@mcp.tool(annotations=_CONTROL)
async def server(
    action: Literal["add", "verify", "trust", "update", "keepalive", "remove"],
    server: Annotated[str | None, Field(description="Existing name, host:port or SSH destination")] = None,
    ssh: Annotated[str | None, Field(description="For add, e.g. ssh -p 7212 gpu@node.lab.test")] = None,
    group: str | None = None,
    cwd: str | None = None,
    inherit_cwd: bool = False,
    alias: str | None = None,
    ssh_user: Annotated[str | None, Field(description="Update only. Change the login account and invalidate prior observations.")] = None,
    profile: str | None = None,
    guide: Guide | None = None,
    host_key: HostKey | None = None,
    keepalive: Keepalive | None = None,
    version: str | None = None,
    project: ProjectName = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Manage a host on explicit instructions. Add inherits group cwd. Registration can succeed before observation.verified becomes true. Verify collects once. Trust requires user approval of host_key. Update can move groups. Remove only unregisters."""
    try:
        fields = {"group", "cwd", "alias", "profile", "guide"}
        allowed = {
            "add": fields | {"ssh"}, "update": fields | {"inherit_cwd", "ssh_user"},
            "trust": {"host_key"}, "verify": set(), "keepalive": {"keepalive"}, "remove": set(),
        }
        options = _defined(ssh=ssh, ssh_user=ssh_user, group=group, cwd=cwd, alias=alias, profile=profile, guide=guide,
                           host_key=host_key, keepalive=keepalive, inherit_cwd=inherit_cwd or None)
        _check_options(action, options, allowed[action])
        if action == "add":
            if not ssh or server is not None or version is not None:
                raise _invalid("Add requires ssh. Use server for existing hosts.")
        elif not server:
            raise _invalid(f"{action} needs an existing server.")
        if action == "trust" and host_key is None:
            raise _invalid("Ask the user to verify host_key from add or verify before trust.")
        if action == "keepalive" and keepalive is None:
            raise _invalid("Supply keepalive with enabled and optional target percentages.")
        if cwd is not None and inherit_cwd:
            raise _invalid("Choose cwd or inherit_cwd.")
        if action == "update" and not options:
            raise _invalid("Provide the fields to change.")
        client, resolved = await _identity(context, project, tool="server")
        path = "/api/v2/endpoints"
        body = _defined(ssh=ssh, ssh_user=ssh_user, ssh_alias=alias, observation_profile=profile, workspace_path_override=cwd)
        if guide is not None:
            body["guide"] = guide.model_dump(exclude_unset=True)
        if inherit_cwd:
            body["workspace_path_override"] = None
        if group is not None:
            target, _ = await _target(client, resolved, group, None)
            body.update(target)
        method = "POST"
        if server is not None:
            doc = await _directory(client, resolved, "server", server,
                                   writing=action != "verify", version=version)
            item = doc["endpoint"]
            path += "/" + item["id"]
            if action == "update":
                method = "PATCH"
                body["expected_version"] = item["version"]
            elif action == "remove":
                method = "DELETE"
                body["expected_version"] = item["version"]
            elif action == "keepalive" and keepalive:
                path += "/keepalive"
                body.update(keepalive.model_dump(exclude_none=True), expected_version=item["version"])
                for target_key in Keepalive.model_fields.keys() - {"enabled"}:
                    body.setdefault(target_key, item[f"keepalive_{target_key}"])
            elif action == "trust" and host_key:
                path += "/trust"
                body.update(host_key.model_dump(include={"host", "port", "fingerprint", "confirmation"}))
            else:
                path += "/verify"
            if group is None:
                group = (doc.get("server_group") or {}).get("display_name")
        result = await _mutation(client, method, path, body)
        if action == "remove":
            return {"ok": True, "removed": server}
        if action == "keepalive":
            _remember_server(resolved, {**item, "version": result["version"]})
            return {"ok": True, **result}
        endpoint = result["endpoint"]
        _remember_server(resolved, endpoint)
        answer = _defined(ok=True, server=endpoint["id"], version=endpoint["version"], group=group,
                          ssh=_routine_ssh(endpoint), cwd=endpoint.get("workspace_path"),
                          registered=result.get("registered"), changed=result.get("changed"),
                          observation=result.get("observation"), host_key_error=result.get("host_key_error"))
        if result.get("host_key"):
            answer["host_key"] = result["host_key"]
            answer["next"] = {"human": "Verify this host, port and fingerprint before trust. Registration is saved."}
        elif result.get("host_key_error"):
            answer["next"] = {"human": "Review the host key error before attempting verification again."}
        elif ((result.get("observation") or {}).get("verified") is False
              or action == "update" and (ssh_user or profile)):
            answer["next"] = {"tool": "server", "args": {"action": "verify", "server": endpoint["id"]}}
        return answer
    except BrokerClientError as exc:
        return _refusal(exc)


@mcp.tool(annotations=_CONTROL)
async def group(
    action: Literal["create", "update", "rename", "remove"],
    group: str,
    new_name: str | None = None,
    cwd: str | None = None,
    description: Annotated[str | None, Field(
        max_length=1000, description="One short sentence for people in the App. Omit to preserve, empty string to clear.",
    )] = None,
    guide: Guide | None = None,
    version: str | None = None,
    project: ProjectName = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Manage the current unique group name. Create requires cwd. Update shared facts by topic. Rename preserves tasks. Only empty groups may be removed."""
    try:
        values = _defined(new_name=new_name, cwd=cwd, description=description, guide=guide, version=version)
        _check_options(action, values, {"create": {"cwd", "description", "guide"}, "rename": {"new_name", "version"},
                                       "update": {"cwd", "description", "guide", "version"}, "remove": {"version"}}[action])
        if action == "create" and not cwd:
            raise _invalid("Create requires an absolute cwd.")
        if action == "rename" and not new_name:
            raise _invalid("Rename requires new_name.")
        if action == "update" and not (cwd or guide or description is not None):
            raise _invalid("Provide cwd, description or a guide topic to update.")
        client, resolved = await _identity(context, project, tool="group")
        path = "/api/v2/server-groups"
        body = _defined(workspace_path=cwd, display_name=new_name)
        if description is not None:
            if description and not description.strip():
                raise _invalid("Supply visible text or an empty string to clear the description.")
            body["description"] = description or None
        if guide is not None:
            body["guide"] = guide.model_dump(exclude_unset=True)
        if action == "create":
            method = "POST"
            body["display_name"] = group
        else:
            doc = await _directory(client, resolved, "group", group, writing=True, version=version)
            item = doc["server_group"]
            method = "DELETE" if action == "remove" else "PATCH"
            path += "/" + item["id"]
            body["expected_version"] = item["version"]
        result = await _mutation(client, method, path, body)
        if action == "remove":
            return {"ok": True, "removed": group}
        row = result["server_group"]
        _remember(resolved, "group", row["display_name"], row["version"])
        return {"ok": True, "group": row["display_name"], "version": row["version"],
                "cwd": row.get("workspace_path"), "description": row.get("description"), "changed": result["changed"]}
    except BrokerClientError as exc:
        return _refusal(exc)


@mcp.tool(annotations=_CONTROL)
async def project(
    action: Literal["set", "clear"],
    project: str,
    revision: Annotated[int, Field(ge=0, description="Observed delegation revision, 0 if none")],
    groups: list[str] | None = None,
    max_gpus: Annotated[int | None, Field(ge=1)] = None,
    allow_queue: bool = False,
    expires_at: Annotated[str | None, Field(description="ISO 8601 with time zone")] = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Set or clear one project-wide delegation only on explicit user instructions. Read status(project=...) first. Never raise your own limits."""
    try:
        if action == "clear" and (groups is not None or max_gpus is not None or allow_queue or expires_at):
            raise _invalid("Clear only takes project and revision.")
        if action == "set" and (not groups or not max_gpus):
            raise _invalid("Set requires groups and max_gpus.")
        client, resolved = await _identity(context, project, tool="project")
        body = _defined(action=action, project=resolved, expected_revision=revision,
                        groups=groups, max_gpus=max_gpus, allow_queue=allow_queue, expires_at=expires_at)
        if groups:
            versions = {}
            for name in groups:
                doc = await _directory(client, resolved, "group", name, writing=True)
                versions[doc["server_group"]["display_name"]] = doc["server_group"]["version"]
            body["groups"] = [_selector("group", name) for name in groups]
            body["group_versions"] = versions
        result = await _client_call(client, "post", "/api/v2/projects", body)
        return {"ok": True, "delegation": _delegation(result)}
    except BrokerClientError as exc:
        return _refusal(exc)
async def _release_abandoned(client: Any, project: str, lease_id: str) -> dict[str, Any]:
    """Another project's task, freed only on proof that nobody is using it.

    status() lists it under abandoned; each of its servers is collected
    again and must show its cards empty before the task is let go, the same
    release a person makes in the App.
    """

    listing = await _client_call(client, "get", "/api/v2/leases/mine", params={"project": project})
    left = next((row for row in listing.get("abandoned", []) if row["lease_id"] == lease_id), None)
    if left is None:
        return {"ok": False, "error": {
            "code": "lease_forbidden",
            "message": "Another project's task that is still in use, or on a server that cannot be checked.",
            "retryable": False, "next": {"human": _ASK_A_PERSON},
        }}
    for server in left["servers"]:
        await _client_call(
            client, "post", f"/api/v2/endpoints/{server}/leases/{lease_id}/release-empty", {},
            idempotency_key=secrets.token_hex(16), timeout=CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS,
        )
    return {"ok": True, "run": lease_id, "ended": True, "left_by": left["project"]}


ROUTINE_MCP_TOOL_NAMES = tuple(tool.name for tool in AGENT_TOOLS)

# FastMCP's generated argument model otherwise discards unknown top-level keys.
# Dropping a misspelled host or group constraint could allocate on another host.
for _tool in mcp._tool_manager.list_tools():
    _arguments = _tool.fn_metadata.arg_model
    _arguments.model_config.update(extra="forbid", hide_input_in_errors=True)
    _arguments.model_rebuild(force=True)
    _tool.parameters = _arguments.model_json_schema(by_alias=True)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
