"""MCP adapter: tools wrap the broker REST API and never touch SSH/SQLite directly."""

from __future__ import annotations

import hashlib
import inspect
import math
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from serverpilot import __version__
from serverpilot.agent_contract import CARD_STATUS_BY_STATE, render_mcp_instructions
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
from serverpilot.plugins import is_plugin_profile
from serverpilot.schemas import JobSpec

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

#: Refusals an agent is expected to act on. Everything else is a fault.
DOCUMENTED_REFUSALS = frozenset({
    "no_capacity", "group_selection_required", "task_already_held", "resize_unsupported",
    "epoch_conflict", "card_in_use", "card_not_held", "use_release", "nothing_to_change",
    "lease_not_found", "lease_forbidden", "lease_taken_over", "lease_ended",
    "takeover_project_mismatch", "project_required", "allocation_unconfirmed", "duration_required",
    "entry_unusable", "restart_client", "server_required", "server_group_not_found",
    "endpoint_not_found", "keepalive_helper_unreachable", "gpu_count_too_large",
    # Clearing another project's abandoned task: the App's release, refused.
    "lease_holder_recently_alive", "conflict_process_present", "conflict_observation_stale",
    "conflict_observation_incomplete", "lease_has_no_resources", "lease_endpoint_mismatch",
    # The job queue.
    "task_is_job", "duplicate_task", "duplicate_command", "invalid_gpu_range", "no_direct_server",
    "job_not_found", "job_forbidden", "unknown_dependency", "server_not_in_group",
})
RETRYABLE_REFUSALS = frozenset({
    "no_capacity", "allocation_unconfirmed", "keepalive_helper_unreachable",
    "lease_holder_recently_alive", "conflict_observation_stale", "conflict_observation_incomplete",
})
# What only a person can do, said where an agent would otherwise retry forever.
_ASK_A_PERSON = "Ask a person to return this task in the ServerPilot app"


def _next_step(code: str, details: dict[str, Any]) -> dict[str, Any] | None:
    if code == "task_already_held" and "tasks" in details:
        tasks = details.get("tasks") or []
        existing = [item for item in (details.get("existing") or []) if isinstance(item, dict)]
        all_queued_jobs = bool(existing) and all(
            item.get("kind") == "job" and item.get("state") == "queued" for item in existing
        )
        if all_queued_jobs:
            if len(tasks) == 1:
                return {
                    "tool": "gpu_queue",
                    "args": (
                        f"check gpu_status(task={tasks[0]!r}) first; pass replace=True to update it "
                        f"in place, or gpu_release(task={tasks[0]!r}) to cancel it"
                    ),
                }
            return {
                "tool": "gpu_queue",
                "args": (
                    "check gpu_status() first; pass replace=True to update queued jobs in place, "
                    "or gpu_release(task) to cancel them"
                ),
            }
        if len(tasks) == 1:
            return {
                "tool": "gpu_status",
                "args": (
                    f"inspect task={tasks[0]!r}; wait for it or call gpu_release(task={tasks[0]!r}) "
                    "to stop it before re-queueing (do not stack a duplicate under a new name)"
                ),
            }
        return {"tool": "gpu_status", "args": {}}
    if code == "duplicate_command":
        duplicates = [item for item in (details.get("duplicates") or []) if isinstance(item, dict)]
        if len(duplicates) == 1 and duplicates[0].get("existing_task"):
            existing_task = duplicates[0]["existing_task"]
            if duplicates[0].get("existing_state") == "queued":
                return {
                    "tool": "gpu_status",
                    "args": (
                        f"inspect task={existing_task!r}; update it with gpu_queue(..., replace=True) "
                        f"or cancel it with gpu_release(task={existing_task!r}) instead of queueing a duplicate"
                    ),
                }
            return {
                "tool": "gpu_status",
                "args": (
                    f"inspect task={existing_task!r}; it is already {duplicates[0].get('existing_state', 'active')} "
                    f"(call gpu_release(task={existing_task!r}) first if you need to replace it)"
                ),
            }
        return {"tool": "gpu_status", "args": {}}
    if code == "task_is_job":
        return {"tool": "gpu_status", "args": {"task": "<this task>"}}
    if code == "task_already_held":
        flag = "change" if details.get("held_by_you") else "take_over"
        return {"tool": "gpu_apply", "args": {flag: True}}
    if code == "resize_unsupported":
        return {"tool": "gpu_apply", "args": {"task": "<a new task name>"}}
    if code == "allocation_unconfirmed":
        return {"tool": "gpu_apply", "args": "repeat the same call"}
    if code == "group_selection_required":
        return {"tool": "gpu_apply", "args": {"server_group_id": "<one of details.groups>"}}
    if code == "lease_taken_over":
        return {"tool": "gpu_status", "args": {}}
    if code == "no_capacity":
        if details.get("reason") == "reserved_for_queue":
            return {
                "tool": "gpu_apply",
                "args": "a server's queued jobs wait for these cards; repeat after retry_after_seconds, or queue this run",
            }
        if details.get("reason") == "insufficient_host_resources":
            return {
                "tool": "gpu_status",
                "args": "check available CPU/memory per group or server, or retry once host load drops",
            }
        return {"tool": "gpu_apply", "args": "repeat the same call after retry_after_seconds"}
    if code in {"lease_not_found", "endpoint_not_found", "server_group_not_found", "job_not_found"}:
        return {"tool": "gpu_status", "args": {}}
    if code == "card_not_held":
        return {"tool": "gpu_release", "args": {"gpu_ids": "<gpu_id values from details.held>"}}
    if code == "gpu_count_too_large":
        if details.get("grows_on"):
            return {"tool": "gpu_apply", "args": {"change": True, "server_id": "<another server with free cards, from gpu_status()>"}}
        return {"human": "No server can give this task that many cards; ask a person to change its card count"}
    if code == "duration_required":
        return {"tool": "gpu_apply", "args": {"duration_seconds": "<how long the job runs>"}}
    if code == "project_required":
        target = details.pop("tool", None) or "gpu_status"
        return {"tool": target, "args": {"project": "<this workspace or repository name>"}}
    if code == "lease_holder_recently_alive":
        return {"tool": "gpu_release", "args": "repeat the same call after retry_after_seconds"}
    if code in {"conflict_observation_stale", "conflict_observation_incomplete"}:
        if details.get("endpoint_unreachable"):
            return {"human": _ASK_A_PERSON}
        return {"tool": "gpu_release", "args": "repeat the same call"}
    if code in {"conflict_process_present", "lease_forbidden", "takeover_project_mismatch"}:
        return {"human": _ASK_A_PERSON}
    return None


def _refusal(exc: BrokerClientError) -> dict[str, Any]:
    if exc.code not in DOCUMENTED_REFUSALS:
        raise exc
    details = dict(exc.details or {})
    error: dict[str, Any] = {
        "code": exc.code,
        "message": str(exc).split(": ", 2)[-1],
        "retryable": exc.code in RETRYABLE_REFUSALS,
    }
    retry_after = details.pop("retry_after_seconds", None)
    if retry_after is not None:
        error["retry_after_seconds"] = retry_after
    following = _next_step(exc.code, details)
    if following is not None:
        error["next"] = following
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
    tool: str = "gpu_status",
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
    if project not in registered:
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
    """Server-level metadata beside `nodes[]` on `gpu_status(server_id)`."""

    monitor = endpoint.get("monitor") if isinstance(endpoint.get("monitor"), dict) else {}
    status = str(monitor.get("status") or "PENDING").lower()
    view: dict[str, Any] = {
        "server_id": endpoint.get("id"),
        "resource_kind": endpoint.get("resource_kind"),
        "status": status,
    }
    if endpoint.get("workspace_path"):
        view["cwd"] = endpoint["workspace_path"]
    group_id = endpoint.get("server_group_id")
    if group_id:
        view["server_group_id"] = group_id
        group = next(
            (item for item in data.get("server_groups", []) if isinstance(item, dict) and item.get("id") == group_id),
            None,
        )
        if group and group.get("environment_notes"):
            view["notes"] = group["environment_notes"]
    if is_plugin_profile(str(endpoint.get("observation_profile") or "")) or endpoint.get("scheduler_capacity"):
        view["provider"] = True
    elif _is_direct_cpu_endpoint(endpoint, data.get("gpus", [])):
        ssh = _routine_ssh(endpoint)
        if ssh is not None:
            view["ssh"] = ssh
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

_HEARTBEAT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)
_ACTS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
_RETURNS = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True)


async def _task_view(client: Any, project: str, task: str) -> dict[str, Any]:
    return await _client_call(client, "post", "/api/v2/leases/heartbeat", {"task": task, "project": project})


@mcp.tool(annotations=_HEARTBEAT)
async def gpu_status(
    task: Annotated[str | None, Field(description="Your task: its state, card models, what changed, and cards at risk. Counts as your heartbeat")] = None,
    server_id: Annotated[str | None, Field(description="One server's nodes, CPU/memory, cards and processes")] = None,
    telemetry: Annotated[bool, Field(description="With task: per-card and host CPU/memory use, for tuning batch size and workers")] = False,
    project: Annotated[str | None, Field(description=_PROJECT_DESCRIPTION)] = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Where cards, direct CPU nodes, and CPU/memory are free plus what you hold, or one task, or one server."""

    try:
        client, resolved = await _identity(context, project, tool="gpu_status")
        if task is not None:
            view = await _task_view(client, resolved, task)
            if "job" in view:
                view["job"] = _job_view(view["job"], include_spec=True)
            lease_id = view["job"].get("lease_id") if "job" in view else view.get("lease_id")
            running = view["job"]["state"] == "running" if "job" in view else "ended" not in view
            if telemetry and running and lease_id:
                payload = await _client_call(client, "snapshot")
                detail = _lease_telemetry(payload, lease_id=lease_id)
                telemetry_view: dict[str, Any] = {
                    "cards": [
                        {key: value for key, value in row.items() if key not in {"name", "server_id"}}
                        for row in detail.get("leased_gpus", [])
                    ],
                    "summary": {key: (detail.get("lease") or {}).get(key) for key in LEASE_SUMMARY_KEYS},
                }
                hosts = _lease_host_telemetry(payload, detail)
                if hosts:
                    telemetry_view["hosts"] = hosts
                view["telemetry"] = telemetry_view
            return {"ok": True, **view}
        if server_id is not None:
            payload = await _client_call(client, "snapshot", endpoint_id=server_id)
            endpoint = next(
                (item for item in payload["data"].get("endpoints", []) if item.get("id") == server_id),
                None,
            )
            if endpoint is None:
                # The snapshot filter answers an unknown id with nothing, which
                # reads as a server with no nodes rather than no such server.
                raise BrokerClientError(
                    f"broker HTTP 404: endpoint_not_found: no server {server_id}",
                    code="endpoint_not_found", status_code=404,
                )
            return {
                "ok": True,
                "server": _server_view(endpoint, payload["data"]),
                "nodes": [_node_view(node) for node in _server_resource_nodes(payload)],
            }
        capacity = await _client_call(client, "get", "/api/v2/capacity")
        answer: dict[str, Any] = {
            "ok": True,
            "project": resolved,
            "groups": _clean(capacity["groups"]),
            "cpu_nodes": capacity.get("cpu_nodes") or [],
        }
        answer.update(await _client_call(client, "get", "/api/v2/leases/mine", params={"project": resolved}))
        return answer
    except BrokerClientError as exc:
        return _refusal(exc)


@mcp.tool(annotations=_ACTS)
async def gpu_apply(
    task: Annotated[str, Field(min_length=1, max_length=255, description="What this work is, stable across restarts")],
    gpu_count: Annotated[int, Field(ge=1, le=1024, description=ROUTINE_GPU_COUNT_DESCRIPTION)] = 1,
    server_group_id: Annotated[str | None, Field(description="A group from gpu_status(); required when its servers are grouped")] = None,
    server_id: Annotated[str | None, Field(description="One server, only when the work must run there (its data or container lives there); narrows a group to it")] = None,
    duration_seconds: Annotated[int | None, Field(ge=60, le=2592000, description="Required on clusters, whose jobs end at this limit")] = None,
    min_available_cpu_cores: Annotated[float | None, Field(ge=0, le=4096, description="Require at least this many free CPU cores on the chosen host")] = None,
    min_available_memory_mib: Annotated[int | None, Field(ge=0, le=16 * 1024 * 1024, description="Require at least this much free host RAM (MiB) on the chosen host")] = None,
    change: Annotated[bool, Field(description="The count differs from what this task holds, on purpose")] = False,
    take_over: Annotated[bool, Field(description="Take this task from a session that is gone")] = False,
    project: Annotated[str | None, Field(description=_PROJECT_DESCRIPTION)] = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Declare what a task needs, only once its GPU job is ready to start: cards that run nothing are kept from others. Returns its cards (model, VRAM), host resources, and how to enter them, or why not; nothing queues. Repeating is safe."""

    try:
        client, resolved = await _identity(context, project, tool="gpu_apply")
        body: dict[str, Any] = {
            "project": resolved, "task": task, "duration_seconds": duration_seconds,
            "gpu_count": gpu_count, "server_group_id": server_group_id, "server_id": server_id,
            "change": change, "take_over": take_over,
        }
        if min_available_cpu_cores is not None:
            body["min_available_cpu_cores"] = min_available_cpu_cores
        if min_available_memory_mib is not None:
            body["min_available_memory_mib"] = min_available_memory_mib
        payload = await _post(client, "/api/v2/leases", body)
    except BrokerClientError as exc:
        return _refusal(exc)
    lease = payload["lease"]
    idle_reclaim = payload.get("idle_reclaim_seconds")
    if isinstance(idle_reclaim, int) and idle_reclaim > 0:
        minutes = max(1, idle_reclaim // 60)
        next_step = (
            f"Enter each server in servers[] and start the job now. This server has keepalive "
            f"enabled: cards without a running process are reclaimed after {minutes} min "
            f"(heartbeats do not hold idle cards). Call gpu_release(task, outcome) when it ends."
        )
    else:
        next_step = (
            "Enter each server in servers[] and start the job now. While it runs, call "
            "gpu_status(task) within heartbeat_within_seconds; call gpu_release(task, outcome) "
            "when it ends, or if the next run will not start soon."
        )
    answer = {
        "ok": True,
        "lease_id": lease["id"],
        "existing": bool(payload.get("existing")),
        "heartbeat_within_seconds": payload.get("heartbeat_within_seconds"),
        "servers": _cards_by_server(lease),
        "next": next_step,
    }
    if isinstance(idle_reclaim, int) and idle_reclaim > 0:
        answer["idle_reclaim_seconds"] = idle_reclaim
    if payload.get("added_gpu_ids"):
        # A running process cannot see cards that were not there when it started.
        answer["restart_required"] = True
    return answer


#: What an agent reads of a job: where it stands, not who filed it or how.
JOB_VIEW_KEYS = (
    "task", "state", "position", "waiting_for", "attempt", "server_id", "gpu_count", "max_gpus",
    "expected_start", "started_at", "expected_end", "progress", "progress_label",
    "ended_at", "exit_code", "end_reason", "log_path", "lease_id",
)
#: Additional spec details returned on single-job inspection (`gpu_status(task)`).
JOB_SPEC_VIEW_KEYS = ("command", "cwd", "duration_seconds", "after", "retries")


def _job_view(job: dict[str, Any], *, include_spec: bool = False) -> dict[str, Any]:
    keys = (*JOB_VIEW_KEYS, *JOB_SPEC_VIEW_KEYS) if include_spec else JOB_VIEW_KEYS
    view = {key: job[key] for key in keys if key in job and (job[key] is not None or key == "ended_at")}
    # A first attempt, zero retries, and empty dependency lists say nothing.
    if view.get("attempt") == 1:
        view.pop("attempt")
    if not view.get("waiting_for"):
        view.pop("waiting_for", None)
    if not view.get("after"):
        view.pop("after", None)
    if view.get("retries") == 0:
        view.pop("retries", None)
    return view


@mcp.tool(annotations=_ACTS)
async def gpu_queue(
    jobs: Annotated[list[JobSpec], Field(min_length=1, max_length=200, description="Runs to queue, in order")],
    replace: Annotated[bool, Field(description="Update matching queued jobs of this project in place, keeping their queue position (never stops running jobs)")] = False,
    project: Annotated[str | None, Field(description=_PROJECT_DESCRIPTION)] = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Hand over commands to run unattended: each starts when its cards are free and returns them when it exits. Set replace=True to update queued jobs in place."""

    try:
        client, resolved = await _identity(context, project, tool="gpu_queue")
        body: dict[str, Any] = {
            "project": resolved,
            "jobs": [job.model_dump(exclude_none=True) for job in jobs],
        }
        if replace:
            body["replace"] = True
        payload = await _client_call(client, "post", "/api/v2/jobs", body)
    except BrokerClientError as exc:
        return _refusal(exc)
    existing_queued = payload.get("existing_queued") or []
    next_hint = (
        "Nothing to watch: gpu_status() lists your queue, gpu_status(task) shows one job, "
        "gpu_queue(..., replace=True) updates a queued job in place, gpu_release(task) cancels or stops it."
    )
    if existing_queued:
        next_hint = (
            "Review existing_queued: earlier queued jobs for this project are still waiting — "
            "update stale ones with gpu_queue(..., replace=True) or cancel superseded ones with gpu_release(task). "
            + next_hint
        )
    answer: dict[str, Any] = {
        "ok": True,
        "jobs": [_job_view(job) for job in payload["jobs"]],
        "next": next_hint,
    }
    if payload.get("replaced"):
        answer["replaced"] = payload["replaced"]
    if existing_queued:
        answer["existing_queued"] = existing_queued
    return answer


@mcp.tool(annotations=_RETURNS)
async def gpu_release(
    task: Annotated[str | None, Field(description="The task name you applied or queued with")] = None,
    lease_id: Annotated[str | None, Field(description="From gpu_status(): your task's, or an abandoned one's")] = None,
    gpu_ids: Annotated[list[str] | None, Field(description="Return only these cards; omit to end the task")] = None,
    outcome: Literal["completed", "failed", "abandoned", "cancelled"] = "completed",
    project: Annotated[str | None, Field(description=_PROJECT_DESCRIPTION)] = None,
    context: Context | None = None,
) -> dict[str, Any]:
    """Return a task's cards: all when it ends or fails, or some when they have no work left."""

    name = task or lease_id
    if name is None:
        return {"ok": False, "error": {
            "code": "task_required", "message": "Name the task, or pass a lease_id from gpu_status().",
            "retryable": False, "next": {"tool": "gpu_status", "args": {}},
        }}
    try:
        client, resolved = await _identity(context, project, tool="gpu_release")
        try:
            view = await _task_view(client, resolved, name)
        except BrokerClientError as exc:
            if exc.code != "lease_forbidden":
                raise
            return await _release_abandoned(client, resolved, name)
        if "job" in view:
            # A queued job: drop it from the queue, or have its command stopped.
            if view["job"]["ended_at"] is not None:
                return {"ok": True, "job": _job_view(view["job"]), "ended": True}
            payload = await _client_call(client, "post", "/api/v2/jobs/cancel", {"project": resolved, "task": name})
            return {"ok": True, "job": _job_view(payload["job"])}
        lease_id = view["lease_id"]
        if "ended" in view:
            return {"ok": True, "lease_id": lease_id, "ended": True}
        if gpu_ids:
            try:
                payload = await _client_call(
                    client, "post", f"/api/v2/leases/{lease_id}/resize", {"remove_gpu_ids": gpu_ids}
                )
                return {
                    "ok": True,
                    "lease_id": lease_id,
                    "removed": payload["removed_gpu_ids"],
                    "servers": _cards_by_server(payload["lease"]),
                }
            except BrokerClientError as exc:
                # Every card it holds: that is the task ending.
                if exc.code != "use_release":
                    raise
        lease_outcome = "abandoned" if outcome == "cancelled" else outcome
        await _client_call(client, "post", f"/api/v2/leases/{lease_id}/release", {"outcome": lease_outcome})
    except BrokerClientError as exc:
        return _refusal(exc)
    return {"ok": True, "lease_id": lease_id, "ended": True}


async def _release_abandoned(client: Any, project: str, lease_id: str) -> dict[str, Any]:
    """Another project's task, freed only on proof that nobody is using it.

    gpu_status() lists it under abandoned; each of its servers is collected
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
    return {"ok": True, "lease_id": lease_id, "ended": True, "left_by": left["project"]}


ROUTINE_MCP_TOOL_NAMES = ("gpu_status", "gpu_apply", "gpu_queue", "gpu_release")


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
