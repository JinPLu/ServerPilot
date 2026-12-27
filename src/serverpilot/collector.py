"""Fixed-command, read-only SSH telemetry collector.

No caller-provided shell is accepted. Endpoint host/port/user come only from the
strict inventory config; commands below are immutable allowlisted probes.
"""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from serverpilot.adapters import (
    GPU_CPU_ONLY,
    GPU_SECTION,
    GPU_UNAVAILABLE,
    HOST_RESOURCES_SECTION,
    IDENTITY_SECTION,
    MAX_RAW_SSH_STDOUT_BYTES,
    PROCESS_DETAILS_SECTION,
    PROCESS_SECTION,
    RAW_SSH_COMBINED_QUERY,
    RAW_SSH_OBSERVATION_ADAPTER,
    RawSSHProbe,
    explain_silent_ssh_failure,
)
from serverpilot.collector_protocol import (
    SERVER_SCRIPT_SCHEMA_VERSION,
    remember_collector_implementation_version,
)
from serverpilot.config import EndpointConfig, InventoryConfig, default_control_dir
from serverpilot.schemas import (
    EndpointObservation,
    NodeObservation,
    ProcessInput,
    TelemetryInput,
    scheduler_nodes,
)
from serverpilot.service import BrokerService
from serverpilot.timeutil import utcnow

# Compatibility alias for deterministic test runners. Production collection
# passes a typed probe kind to the sealed adapter instead of a command string.
logger = logging.getLogger(__name__)

COMBINED_QUERY = RAW_SSH_COMBINED_QUERY

# The adapter enforces this bound for real SSH subprocesses.  The collector
# repeats it for injected runners so tests and future adapters cannot bypass
# the protocol's memory/fail-closed boundary.
MAX_SERVER_SCRIPT_SNAPSHOT_BYTES = MAX_RAW_SSH_STDOUT_BYTES
MAX_SERVER_SCRIPT_GPU_COUNT = 1024
MAX_SERVER_SCRIPT_PROCESS_COUNT = 16_384


class CollectionError(RuntimeError):
    pass


class ProbeFailed(CollectionError):
    """An SSH probe that ran and came back non-zero, with what it came back with.

    Kept apart from a plain ``CollectionError`` so the failure is classified
    once, here, by the code that chose the ssh options and pinned LogLevel --
    not a second time by a client matching English substrings.
    """

    def __init__(
        self, message: str, *, returncode: int, stderr: str, reached_remote: bool
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr
        self.reached_remote = reached_remote


# A closed vocabulary. Every collection failure is exactly one of these, and
# nothing downstream parses a message to find out which.
_SSH_STDERR_CODES: tuple[tuple[str, str], ...] = (
    ("host key verification failed", "host_key_rejected"),
    ("remote host identification has changed", "host_key_rejected"),
    ("no matching host key", "host_key_rejected"),
    ("permission denied", "auth_failed"),
    ("too many authentication failures", "auth_failed"),
    ("could not resolve hostname", "dns_failure"),
    ("name or service not known", "dns_failure"),
    ("nodename nor servname provided", "dns_failure"),
    ("connection refused", "connection_refused"),
    ("no route to host", "network_unreachable"),
    ("network is unreachable", "network_unreachable"),
    ("connection timed out", "connect_timeout"),
    ("operation timed out", "connect_timeout"),
    ("connection closed by", "connection_reset"),
    ("connection reset", "connection_reset"),
)


def classify_failure(exc: BaseException) -> str:
    """Name one collection failure, from the closed vocabulary above.

    The discriminator that matters is ``reached_remote``: ssh reports its own
    failures as exit code 255, but 255 is also a legal exit code for the remote
    command, so the code alone cannot tell "I never got there" from "the host
    answered badly". Seeing our own section marker in stdout proves the remote
    shell ran.
    """

    from serverpilot.plugins import PluginError

    if isinstance(exc, TimeoutError):
        return "command_timeout"
    if isinstance(exc, PluginError):
        return exc.code
    if isinstance(exc, ProbeFailed):
        if exc.reached_remote:
            return "remote_error"
        lowered = exc.stderr.lower()
        for needle, code in _SSH_STDERR_CODES:
            if needle in lowered:
                return code
        return "ssh_failed"
    if isinstance(exc, CollectionError):
        return "parse_error"
    if isinstance(exc, ValueError):
        return "parse_error"
    return "local_error"


_PCI_BUS_ID_PATTERN = re.compile(
    r"^(?P<domain>[0-9A-Fa-f]{4,8}):(?P<bus>[0-9A-Fa-f]{2}):"
    r"(?P<device>[0-9A-Fa-f]{2})\.(?P<function>[0-7])$"
)


def _pci_bus_key(value: str | None) -> tuple[int, int, int, int]:
    match = _PCI_BUS_ID_PATTERN.fullmatch(value or "")
    if match is None:
        raise CollectionError("nvidia-smi GPU output has an invalid PCI bus ID")
    return tuple(
        int(match.group(name), 16) for name in ("domain", "bus", "device", "function")
    )


Runner = Callable[[EndpointConfig, RawSSHProbe], Awaitable[str]]


def _no_duplicate_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise CollectionError(f"server collector JSON contains duplicate key: {key}")
        value[key] = item
    return value


def _reject_json_constant(value: str) -> None:
    raise CollectionError(f"server collector JSON contains invalid numeric constant: {value}")


def _mapping(
    value: Any,
    *,
    label: str,
    keys: set[str],
    optional_keys: set[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CollectionError(f"server collector {label} must be an object")
    actual = set(value)
    optional_keys = optional_keys or set()
    if not keys.issubset(actual) or not actual.issubset(keys | optional_keys):
        missing = sorted(keys - actual)
        unexpected = sorted(actual - keys - optional_keys)
        raise CollectionError(
            f"server collector {label} has invalid fields "
            f"(missing={missing}, unexpected={unexpected})"
        )
    return value


def _list(value: Any, *, label: str, maximum: int) -> list[Any]:
    if not isinstance(value, list) or len(value) > maximum:
        raise CollectionError(f"server collector {label} must be a list of at most {maximum} values")
    return value


def _text(value: Any, *, label: str, maximum: int, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise CollectionError(f"server collector {label} must be a non-empty string")
    if value != value.strip() or any(ord(character) < 32 for character in value):
        raise CollectionError(f"server collector {label} contains unsafe whitespace or control characters")
    return value


def _integer(
    value: Any,
    *,
    label: str,
    minimum: int,
    maximum: int | None = None,
    nullable: bool = False,
) -> int | None:
    if value is None and nullable:
        return None
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise CollectionError(f"server collector {label} must be an integer in range")
    return value


def _timestamp(value: Any, *, label: str) -> datetime:
    text = _text(value, label=label, maximum=64)
    assert text is not None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CollectionError(f"server collector {label} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise CollectionError(f"server collector {label} must include a timezone")
    return parsed


def parse_server_script_snapshot(raw: str, *, endpoint_id: str, observed_at: datetime) -> EndpointObservation:
    """Decode transport results; every successful node uses the same sealed parser."""
    if len(raw.encode("utf-8")) > MAX_SERVER_SCRIPT_SNAPSHOT_BYTES:
        raise CollectionError("server collector snapshot exceeded the stdout limit")
    try:
        payload = json.loads(raw, object_pairs_hook=_no_duplicate_json_object,
                             parse_constant=_reject_json_constant)
        snapshot = _mapping(payload, label="snapshot",
            keys={"schema_version", "nodes", "scheduler", "allocations"},
            optional_keys={"implementation_version"})
        if type(snapshot["schema_version"]) is not int or snapshot["schema_version"] != SERVER_SCRIPT_SCHEMA_VERSION:
            raise CollectionError(f"server collector schema_version must be {SERVER_SCRIPT_SCHEMA_VERSION}")
        nodes, failures = [], []
        for raw_node in _list(snapshot["nodes"], label="nodes", maximum=1024):
            node = _mapping(raw_node, label="node", keys={"node_id", "observed_at", "output", "error_code", "message"})
            if node["error_code"] is not None:
                if node["output"] is not None:
                    raise CollectionError("failed node must not contain a successful probe")
                failures.append({"node_id": node["node_id"], "error_code": node["error_code"], "message": node["message"]})
                continue
            try:
                nodes.append(parse_raw_node_probe(node["output"], node_id=node["node_id"], observed_at=_timestamp(node["observed_at"], label="node.observed_at")))
            except (ValueError, CollectionError) as exc:
                failures.append({"node_id": node["node_id"], "error_code": "parse_error", "message": str(exc)[:500]})
        observation = EndpointObservation(endpoint_id=endpoint_id, observed_at=observed_at,
            nodes=nodes, failures=failures, scheduler=_scheduler_capacity(snapshot["scheduler"]),
            allocations=snapshot["allocations"])
        remember_collector_implementation_version(observation, _optional_implementation_version(snapshot.get("implementation_version")))
        return observation
    except (ValueError, TypeError, KeyError) as exc:
        raise CollectionError(f"invalid node observation: {exc}") from exc


def _optional_implementation_version(value: Any) -> str | None:
    if value is None:
        return None
    return _text(value, label="implementation_version", maximum=64)


def _scheduler_capacity(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    scheduler = _mapping(
        value,
        label="scheduler",
        keys={"free_gpu_count", "gpu_name"},
        optional_keys={
            "note",
            "largest_free_block",
            "vram_mib",
            "max_gpus_per_lease",
            "cpu_cores_per_gpu",
            "memory_mib_per_gpu",
            "nodes", "observed_at",
        },
    )
    free_gpu_count = _integer(
        scheduler["free_gpu_count"], label="scheduler.free_gpu_count", minimum=0, maximum=100_000
    )
    gpu_name = _text(scheduler["gpu_name"], label="scheduler.gpu_name", maximum=255)
    note = _text(scheduler.get("note"), label="scheduler.note", maximum=200, nullable=True)
    assert free_gpu_count is not None and gpu_name is not None
    payload: dict[str, Any] = {"free_gpu_count": free_gpu_count, "gpu_name": gpu_name}
    if "observed_at" in scheduler:
        value = scheduler["observed_at"]
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("timezone missing")
        except (ValueError, AttributeError, TypeError) as exc:
            raise CollectionError("scheduler.observed_at must include a timezone") from exc
        payload["observed_at"] = value
    if "largest_free_block" in scheduler:
        largest_free_block = _integer(
            scheduler["largest_free_block"],
            label="scheduler.largest_free_block",
            minimum=0,
            maximum=100_000,
        )
        assert largest_free_block is not None
        if largest_free_block > free_gpu_count:
            raise CollectionError("server collector scheduler.largest_free_block exceeds free_gpu_count")
        payload["largest_free_block"] = largest_free_block
    if "vram_mib" in scheduler:
        vram_mib = _integer(
            scheduler["vram_mib"], label="scheduler.vram_mib", minimum=1, maximum=10_000_000
        )
        assert vram_mib is not None
        payload["vram_mib"] = vram_mib
    if "max_gpus_per_lease" in scheduler:
        max_gpus_per_lease = _integer(
            scheduler["max_gpus_per_lease"],
            label="scheduler.max_gpus_per_lease",
            minimum=1,
            maximum=100_000,
        )
        assert max_gpus_per_lease is not None
        payload["max_gpus_per_lease"] = max_gpus_per_lease
    if "cpu_cores_per_gpu" in scheduler:
        cpu_cores_per_gpu = _integer(
            scheduler["cpu_cores_per_gpu"],
            label="scheduler.cpu_cores_per_gpu",
            minimum=1,
            maximum=10_000,
        )
        assert cpu_cores_per_gpu is not None
        payload["cpu_cores_per_gpu"] = cpu_cores_per_gpu
    if "memory_mib_per_gpu" in scheduler:
        memory_mib_per_gpu = _integer(
            scheduler["memory_mib_per_gpu"],
            label="scheduler.memory_mib_per_gpu",
            minimum=1,
            maximum=10_000_000,
        )
        assert memory_mib_per_gpu is not None
        payload["memory_mib_per_gpu"] = memory_mib_per_gpu
    if "nodes" in scheduler:
        try:
            payload["nodes"] = scheduler_nodes(scheduler["nodes"])
        except ValueError as exc:
            raise CollectionError(f"invalid scheduler nodes: {exc}") from exc
    if note is not None:
        payload["note"] = note
    return payload


def _value(row: list[str], index: int) -> str | None:
    value = row[index].strip() if index < len(row) else ""
    return None if value in {"", "N/A", "[Not Supported]", "Not Supported"} else value


def _int(value: str | None) -> int | None:
    if value is None:
        return None
    cleaned = value.replace("MiB", "").replace("W", "").replace("%", "").strip()
    try:
        return int(float(cleaned))
    except ValueError:
        return None


def _float(value: str | None) -> float | None:
    if value is None:
        return None
    cleaned = value.replace("W", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_gpu_csv(raw: str) -> list[TelemetryInput]:
    """Parse the fixed `nvidia-smi --query-gpu` CSV, rejecting unsafe partial rows."""

    observed: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
    nvidia_indexes: set[int] = set()
    gpu_uuids: set[str] = set()
    bus_ids: set[tuple[int, int, int, int]] = set()
    for row in csv.reader(raw.splitlines()):
        if not row or not any(column.strip() for column in row):
            continue
        if len(row) != 12:
            raise CollectionError("nvidia-smi GPU output has an unexpected column count")
        nvidia_index = _int(_value(row, 0))
        uuid = _value(row, 1)
        name = _value(row, 2)
        total = _int(_value(row, 3))
        used = _int(_value(row, 4))
        free = _int(_value(row, 5))
        bus_id = _pci_bus_key(_value(row, 11))
        if (
            nvidia_index is None
            or uuid is None
            or name is None
            or total is None
            or used is None
            or free is None
        ):
            raise CollectionError("nvidia-smi GPU output is missing an identity or memory field")
        if nvidia_index in nvidia_indexes or uuid in gpu_uuids or bus_id in bus_ids:
            raise CollectionError("nvidia-smi GPU output contains duplicate identities")
        nvidia_indexes.add(nvidia_index)
        gpu_uuids.add(uuid)
        bus_ids.add(bus_id)
        observed.append(
            (
                bus_id,
                {
                    "gpu_uuid": uuid,
                    "gpu_index": nvidia_index,
                    "name": name,
                    "total_vram_mib": total,
                    "memory_used_mib": used,
                    "memory_free_mib": free,
                    "gpu_utilization_pct": _int(_value(row, 6)),
                    "memory_utilization_pct": _int(_value(row, 7)),
                    "temperature_c": _int(_value(row, 8)),
                    "power_watts": _float(_value(row, 9)),
                    "pstate": _value(row, 10),
                    "health": "OK",
                },
            )
        )
    if not observed:
        raise CollectionError("nvidia-smi GPU output is empty")
    return [
        TelemetryInput(cuda_ordinal=ordinal, **sample)
        for ordinal, (_bus_id, sample) in enumerate(sorted(observed))
    ]


@dataclass(frozen=True, slots=True)
class ComputeApp:
    gpu_uuid: str
    pid: int
    used_memory_mib: int
    process_name: str


def parse_process_csv(raw: str) -> list[ComputeApp]:
    if raw.strip().lower().startswith("no running processes") or not raw.strip():
        return []
    values: list[ComputeApp] = []
    for row in csv.reader(raw.splitlines()):
        if not row or not any(column.strip() for column in row):
            continue
        gpu_uuid = _value(row, 0)
        pid = _int(_value(row, 1))
        used_memory = _int(_value(row, 2))
        name = _value(row, 3) or "unknown"
        if gpu_uuid is None or pid is None or used_memory is None:
            raise CollectionError("nvidia-smi process output is missing GPU UUID, PID, or memory")
        values.append(ComputeApp(gpu_uuid, pid, used_memory, name))
    return values


def parse_identity(raw: str) -> tuple[str, str]:
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) < 2:
        raise CollectionError("host identity probe did not return hostname and boot id")
    return lines[0], lines[1]


def _parse_cgroup_cpu_line(raw: str) -> tuple[int, int | None, int]:
    parts = raw.split()
    if len(parts) != 3:
        raise CollectionError("host resource probe returned invalid cgroup CPU line")
    quota_token, period_token, usage_token = parts
    if quota_token == "max":
        cpu_quota_usec = None
    else:
        cpu_quota_usec = _int(quota_token)
        if cpu_quota_usec is None or cpu_quota_usec < 0:
            raise CollectionError("host resource probe returned invalid cgroup CPU quota")
    cpu_period_usec = _int(period_token)
    cpu_usage_usec = _int(usage_token)
    if cpu_period_usec is None or cpu_period_usec < 1 or cpu_usage_usec is None or cpu_usage_usec < 0:
        raise CollectionError("host resource probe returned invalid cgroup CPU usage")
    return cpu_usage_usec, cpu_quota_usec, cpu_period_usec


_BYTES_PER_MIB = 1024 * 1024
_KIB_PER_MIB = 1024
HOST_MEMORY_CGROUP_MARKER = "mem"
HOST_ARCH_MARKER = "arch"
HOST_SHM_MARKER = "shm"
HOST_DISK_MARKER = "disk"
HOST_GPU_CAP_MARKER = "gcap"
HOST_GPU_TOPO_MARKER = "topo"
_ARCH_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_COMPUTE_CAP_PATTERN = re.compile(r"^[0-9]+\.[0-9]+$")
_DRIVER_VERSION_PATTERN = re.compile(r"^[0-9][0-9A-Za-z._-]{0,39}$")
_INTERCONNECT_VALUES = frozenset({"nvlink", "pcie"})
_MAX_DISKS = 64


def _bytes_to_mib(value: int) -> int:
    return value // _BYTES_PER_MIB


def _kib_to_mib_pair(total_kib: int, available_kib: int) -> tuple[int, int]:
    total_mib = max(1, total_kib // _KIB_PER_MIB)
    available_mib = min(total_mib, max(0, available_kib // _KIB_PER_MIB))
    return total_mib, available_mib


def _parse_cgroup_memory_line(raw: str) -> tuple[int | None, int]:
    parts = raw.split()
    if len(parts) != 3 or parts[0] != HOST_MEMORY_CGROUP_MARKER:
        raise CollectionError("host resource probe returned invalid cgroup memory line")
    limit_token, current_token = parts[1], parts[2]
    current_bytes = _int(current_token)
    if current_bytes is None or current_bytes < 0:
        raise CollectionError("host resource probe returned invalid cgroup memory usage")
    if limit_token == "max":
        return None, _bytes_to_mib(current_bytes)
    limit_bytes = _int(limit_token)
    if limit_bytes is None or limit_bytes < 1:
        raise CollectionError("host resource probe returned invalid cgroup memory limit")
    return _bytes_to_mib(limit_bytes), _bytes_to_mib(current_bytes)


def _parse_shm_line(raw: str) -> tuple[int, int]:
    parts = raw.split()
    if len(parts) != 3 or parts[0] != HOST_SHM_MARKER:
        raise CollectionError("host resource probe returned invalid shm line")
    total_kib = _int(parts[1])
    available_kib = _int(parts[2])
    if total_kib is None or total_kib < 1 or available_kib is None or available_kib < 0:
        raise CollectionError("host resource probe returned invalid shm values")
    return _kib_to_mib_pair(total_kib, available_kib)


def _parse_disk_line(raw: str) -> tuple[str, int, int]:
    parts = raw.split(None, 3)
    if len(parts) != 4 or parts[0] != HOST_DISK_MARKER:
        raise CollectionError("host resource probe returned invalid disk line")
    total_kib = _int(parts[1])
    available_kib = _int(parts[2])
    mount = parts[3].strip()
    if (
        total_kib is None
        or total_kib < 1
        or available_kib is None
        or available_kib < 0
        or not mount.startswith("/")
        or len(mount) > 512
        or any(ord(ch) < 32 for ch in mount)
    ):
        raise CollectionError("host resource probe returned invalid disk values")
    total_mib, available_mib = _kib_to_mib_pair(total_kib, available_kib)
    return mount, total_mib, available_mib


def _parse_gpu_cap_line(raw: str) -> tuple[str, str | None, str | None]:
    parts = raw.split()
    if len(parts) != 4 or parts[0] != HOST_GPU_CAP_MARKER:
        raise CollectionError("host resource probe returned invalid gpu capability line")
    gpu_uuid, raw_cap, raw_driver = parts[1], parts[2], parts[3]
    if not gpu_uuid or len(gpu_uuid) > 160:
        raise CollectionError("host resource probe returned invalid gpu capability uuid")
    compute_cap = None if raw_cap == "N/A" else raw_cap
    if compute_cap is not None and not _COMPUTE_CAP_PATTERN.fullmatch(compute_cap):
        raise CollectionError("host resource probe returned invalid compute capability")
    driver = None if raw_driver == "N/A" else raw_driver
    if driver is not None and not _DRIVER_VERSION_PATTERN.fullmatch(driver):
        raise CollectionError("host resource probe returned invalid driver version")
    return gpu_uuid, compute_cap, driver


class HostResourceSnapshot(NamedTuple):
    """CPU, host memory, optional cgroup, storage, and static capability fields."""

    cpu_count: int
    load_1m: float
    cpu_total_ticks: int | None
    cpu_idle_ticks: int | None
    memory_total_mib: int
    memory_available_mib: int
    cpu_usage_usec: int | None
    cpu_quota_usec: int | None
    cpu_period_usec: int | None
    memory_limit_mib: int | None
    memory_current_mib: int | None
    cpu_arch: str | None = None
    shm_total_mib: int | None = None
    shm_available_mib: int | None = None
    disks: tuple[tuple[str, int, int], ...] = ()
    gpu_driver_version: str | None = None
    gpu_interconnect: str | None = None
    gpu_compute_caps: tuple[tuple[str, str], ...] = ()


def parse_host_resource_snapshot(raw: str) -> HostResourceSnapshot:
    """Parse CPU capacity/load, ticks, optional cgroup/disk/shm/capability lines, and MemAvailable."""

    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) < 3:
        raise CollectionError("host resource probe must return CPU count, memory, and load")
    cpu_count = _int(lines[0])
    memory = lines[1].split()
    load_1m = _float(lines[2])
    cpu_total_ticks: int | None = None
    cpu_idle_ticks: int | None = None
    cpu_usage_usec: int | None = None
    cpu_quota_usec: int | None = None
    cpu_period_usec: int | None = None
    memory_limit_mib: int | None = None
    memory_current_mib: int | None = None
    cpu_arch: str | None = None
    shm_total_mib: int | None = None
    shm_available_mib: int | None = None
    disks: list[tuple[str, int, int]] = []
    seen_disk_mounts: set[str] = set()
    gpu_driver_version: str | None = None
    gpu_interconnect: str | None = None
    gpu_compute_caps: dict[str, str] = {}
    seen_ticks = False
    seen_cpu_cgroup = False
    seen_memory_cgroup = False
    seen_arch = False
    seen_shm = False
    seen_topo = False
    for line in lines[3:]:
        if line.startswith(f"{HOST_MEMORY_CGROUP_MARKER} "):
            if seen_memory_cgroup:
                raise CollectionError("host resource probe returned duplicate cgroup memory line")
            memory_limit_mib, memory_current_mib = _parse_cgroup_memory_line(line)
            seen_memory_cgroup = True
            continue
        if line.startswith(f"{HOST_ARCH_MARKER} "):
            if seen_arch:
                raise CollectionError("host resource probe returned duplicate arch line")
            parts = line.split()
            if len(parts) != 2 or not _ARCH_PATTERN.fullmatch(parts[1]):
                raise CollectionError("host resource probe returned invalid arch line")
            cpu_arch = parts[1]
            seen_arch = True
            continue
        if line.startswith(f"{HOST_SHM_MARKER} "):
            if seen_shm:
                raise CollectionError("host resource probe returned duplicate shm line")
            shm_total_mib, shm_available_mib = _parse_shm_line(line)
            seen_shm = True
            continue
        if line.startswith(f"{HOST_DISK_MARKER} "):
            mount, total_mib, available_mib = _parse_disk_line(line)
            if mount not in seen_disk_mounts and len(disks) < _MAX_DISKS:
                seen_disk_mounts.add(mount)
                disks.append((mount, total_mib, available_mib))
            continue
        if line.startswith(f"{HOST_GPU_CAP_MARKER} "):
            gpu_uuid, compute_cap, driver = _parse_gpu_cap_line(line)
            if compute_cap is not None:
                gpu_compute_caps[gpu_uuid] = compute_cap
            if driver is not None and gpu_driver_version is None:
                gpu_driver_version = driver
            continue
        if line.startswith(f"{HOST_GPU_TOPO_MARKER} "):
            if seen_topo:
                raise CollectionError("host resource probe returned duplicate topo line")
            parts = line.split()
            if len(parts) != 2 or parts[1] not in _INTERCONNECT_VALUES:
                raise CollectionError("host resource probe returned invalid topo line")
            gpu_interconnect = parts[1]
            seen_topo = True
            continue
        tokens = line.split()
        if len(tokens) == 2:
            if seen_ticks:
                raise CollectionError("host resource probe returned an unrecognized optional line")
            cpu_total_ticks = _int(tokens[0])
            cpu_idle_ticks = _int(tokens[1])
            seen_ticks = True
            continue
        if len(tokens) == 3:
            if seen_cpu_cgroup:
                raise CollectionError("host resource probe returned duplicate cgroup CPU line")
            cpu_usage_usec, cpu_quota_usec, cpu_period_usec = _parse_cgroup_cpu_line(line)
            seen_cpu_cgroup = True
            continue
        raise CollectionError("host resource probe returned an unrecognized optional line")
    if cpu_count is None or len(memory) != 2 or load_1m is None:
        raise CollectionError("host resource probe returned invalid values")
    memory_total = _int(memory[0])
    memory_available = _int(memory[1])
    if (
        cpu_count < 1
        or memory_total is None
        or memory_total < 1
        or memory_available is None
        or memory_available < 0
        or memory_available > memory_total
        or (cpu_total_ticks is not None and cpu_total_ticks < 0)
        or (cpu_idle_ticks is not None and cpu_idle_ticks < 0)
        or (
            cpu_total_ticks is not None
            and cpu_idle_ticks is not None
            and cpu_idle_ticks > cpu_total_ticks
        )
        or (
            memory_limit_mib is not None
            and memory_current_mib is not None
            and memory_current_mib < 0
        )
    ):
        raise CollectionError("host resource probe returned out-of-range values")
    return HostResourceSnapshot(
        cpu_count=cpu_count,
        load_1m=load_1m,
        cpu_total_ticks=cpu_total_ticks,
        cpu_idle_ticks=cpu_idle_ticks,
        memory_total_mib=memory_total,
        memory_available_mib=memory_available,
        cpu_usage_usec=cpu_usage_usec,
        cpu_quota_usec=cpu_quota_usec,
        cpu_period_usec=cpu_period_usec,
        memory_limit_mib=memory_limit_mib,
        memory_current_mib=memory_current_mib,
        cpu_arch=cpu_arch,
        shm_total_mib=shm_total_mib,
        shm_available_mib=shm_available_mib,
        disks=tuple(disks),
        gpu_driver_version=gpu_driver_version,
        gpu_interconnect=gpu_interconnect,
        gpu_compute_caps=tuple(sorted(gpu_compute_caps.items())),
    )


def parse_combined_probe(raw: str) -> tuple[str, str, str, str, str]:
    """Split one fixed SSH probe into GPU, process, details, identity, and host output."""

    try:
        gpu_marker, rest = raw.split(GPU_SECTION, maxsplit=1)
        gpu_raw, rest = rest.split(PROCESS_SECTION, maxsplit=1)
        process_raw, rest = rest.split(PROCESS_DETAILS_SECTION, maxsplit=1)
        process_details_raw, rest = rest.split(IDENTITY_SECTION, maxsplit=1)
        identity_raw, host_raw = rest.split(HOST_RESOURCES_SECTION, maxsplit=1)
    except ValueError as exc:
        raise CollectionError("combined SSH probe returned incomplete section markers") from exc
    if gpu_marker.strip():
        raise CollectionError("combined SSH probe returned data before its first section marker")
    return (
        gpu_raw.strip(),
        process_raw.strip(),
        process_details_raw.strip(),
        identity_raw.strip(),
        host_raw.strip(),
    )


def parse_ps_output(raw: str) -> dict[int, tuple[str | None, datetime, str]]:
    """Map PID to (username, start, executable) from fixed `ps` output.

    The probe asks for `lstart` in UTC, so the start time is the server's own
    answer and a slow probe cannot move it. With boot id it guards against PID
    reuse, and `comm` avoids transmitting a full command line.
    """

    values: dict[int, tuple[str | None, datetime, str]] = {}
    for line in raw.splitlines():
        parts = line.strip().split(maxsplit=7)
        if len(parts) < 8:
            continue
        pid = _int(parts[0])
        if pid is None:
            continue
        try:
            started_at = datetime.strptime(" ".join(parts[2:7]), "%a %b %d %H:%M:%S %Y")
        except ValueError:
            continue
        values[pid] = (parts[1] or None, started_at.replace(tzinfo=UTC), parts[7])
    return values


async def default_runner(
    endpoint: EndpointConfig,
    probe: RawSSHProbe,
    *,
    control_dir: Path,
) -> str:
    """Execute a sealed, read-only SSH probe without a local shell."""

    result = await RAW_SSH_OBSERVATION_ADAPTER.run_probe(
        endpoint, probe=probe, control_dir=control_dir
    )
    if result.stdout_truncated or result.stderr_truncated:
        raise CollectionError(f"SSH probe output exceeded bounded limits for {endpoint.id}")
    if result.returncode != 0:
        detail = result.stderr.strip().replace("\n", " ")[:500]
        if not detail and result.returncode == 255:
            said = await explain_silent_ssh_failure(endpoint, control_dir=control_dir)
            detail = (
                f"ssh exited 255 without a message; a fresh connection said: {said}"
                if said else "ssh exited 255 without a message, and a fresh connection said nothing either"
            )
        raise ProbeFailed(
            f"SSH probe failed for {endpoint.id}: {detail or result.returncode}",
            returncode=result.returncode,
            stderr=result.stderr,
            reached_remote=GPU_SECTION in result.stdout,
        )
    return result.stdout


def parse_raw_node_probe(raw: str, *, node_id: str, observed_at: datetime) -> NodeObservation:
    gpu_raw, process_raw, process_details_raw, identity_raw, host_raw = parse_combined_probe(raw)
    # CPU-only is a positive discovery result: the NVIDIA runtime is
    # absent, or it successfully reports no rows. A failed query remains
    # unknown and cannot overwrite earlier GPU facts.
    gpu_probe_status = (
        "cpu_only"
        if GPU_CPU_ONLY in gpu_raw.splitlines()
        else "unknown"
        if GPU_UNAVAILABLE in gpu_raw.splitlines()
        else "gpu"
    )
    gpu_probe_available = gpu_probe_status == "gpu"
    gpus = parse_gpu_csv(gpu_raw) if gpu_probe_available else []
    apps = parse_process_csv(process_raw) if gpu_probe_available else []
    _hostname, boot_id = parse_identity(identity_raw)
    host_snapshot = parse_host_resource_snapshot(host_raw)
    if gpus and host_snapshot.gpu_compute_caps:
        caps_by_uuid = dict(host_snapshot.gpu_compute_caps)
        gpus = [
            gpu.model_copy(update={"compute_capability": caps_by_uuid[gpu.gpu_uuid]})
            if gpu.gpu_uuid in caps_by_uuid
            else gpu
            for gpu in gpus
        ]
    details = parse_ps_output(process_details_raw)
    processes = []
    for app in apps:
        username, started_at, executable = details.get(
            app.pid, (None, observed_at, app.process_name)
        )
        processes.append(
            ProcessInput(
                gpu_uuid=app.gpu_uuid,
                pid=app.pid,
                used_memory_mib=app.used_memory_mib,
                executable=executable,
                username=username,
                process_started_at=started_at,
            )
        )
    return NodeObservation(
        node_id=node_id,
        observed_at=observed_at,
        boot_id=boot_id,
        host={
            "cpu_count": host_snapshot.cpu_count,
            "load_1m": host_snapshot.load_1m,
            "cpu_total_ticks": host_snapshot.cpu_total_ticks,
            "cpu_idle_ticks": host_snapshot.cpu_idle_ticks,
            "cpu_usage_usec": host_snapshot.cpu_usage_usec,
            "cpu_quota_usec": host_snapshot.cpu_quota_usec,
            "cpu_period_usec": host_snapshot.cpu_period_usec,
            "memory_total_mib": host_snapshot.memory_total_mib,
            "memory_available_mib": host_snapshot.memory_available_mib,
            "memory_limit_mib": host_snapshot.memory_limit_mib,
            "memory_current_mib": host_snapshot.memory_current_mib,
            "cpu_arch": host_snapshot.cpu_arch,
            "shm_total_mib": host_snapshot.shm_total_mib,
            "shm_available_mib": host_snapshot.shm_available_mib,
            "disks": [
                {"mount": mount, "total_mib": total_mib, "available_mib": available_mib}
                for mount, total_mib, available_mib in host_snapshot.disks
            ],
            "gpu_driver_version": host_snapshot.gpu_driver_version,
            "gpu_interconnect": host_snapshot.gpu_interconnect,
        },
        gpus=gpus,
        processes=processes,
        # An unknown NVIDIA probe does not mark previously known GPUs
        # absent. A confirmed CPU-only endpoint is a complete host result.
        observation_complete=gpu_probe_status != "unknown",
        gpu_probe_status=gpu_probe_status,
    )


class SSHCollector:
    def __init__(
        self,
        inventory: InventoryConfig,
        runner: Runner = default_runner,
        *,
        control_dir: Path | None = None,
    ) -> None:
        self.inventory = inventory
        self.runner = runner
        self.control_dir = control_dir or default_control_dir()

    async def _run(self, endpoint: EndpointConfig, *, probe: RawSSHProbe) -> str:
        if self.runner is default_runner:
            output = await default_runner(endpoint, probe, control_dir=self.control_dir)
        else:
            output = await self.runner(endpoint, probe)
        try:
            output_size = len(output.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise CollectionError("SSH probe output is not valid Unicode") from exc
        if output_size > MAX_SERVER_SCRIPT_SNAPSHOT_BYTES:
            raise CollectionError("SSH probe output exceeded the stdout limit")
        return output

    async def observe_endpoint(self, endpoint: EndpointConfig) -> EndpointObservation:
        observed_at = utcnow()
        from serverpilot.plugins import BUILTIN_OBSERVATION_PROFILE, observe_plugin

        # A name comparison, not a lookup. Asking whether a profile is a plugin
        # meant discovering plugins, which forks each candidate's `info` with a
        # multi-second timeout -- on the event loop, while every other endpoint's
        # probe was counting down its own deadline. With one built-in profile the
        # question needs no discovery: anything that is not it names a plugin,
        # and a name that names nothing fails in the plugin arm where it belongs.
        if endpoint.observation_profile != BUILTIN_OBSERVATION_PROFILE:
            # A plugin is a subprocess with its own multi-second budget. Running
            # it inline would stop every other request and every other endpoint
            # for as long as the cluster takes to answer.
            return parse_server_script_snapshot(
                await asyncio.to_thread(observe_plugin, endpoint.observation_profile),
                endpoint_id=endpoint.id,
                observed_at=observed_at,
            )
        node = parse_raw_node_probe(
            await self._run(endpoint, probe="endpoint-telemetry"),
            node_id="self", observed_at=observed_at,
        )
        return EndpointObservation(endpoint_id=endpoint.id, observed_at=observed_at, nodes=[node])

    async def observe_and_ingest(
        self, service: BrokerService, endpoint: EndpointConfig
    ) -> dict[str, object]:
        """Observe one endpoint and record what came back. Never raises.

        One endpoint's failure is its own. This used to be a whole-cycle
        ``gather`` under one deadline, so six hosts crossed the same line in the
        same instant whenever anything slowed down, and one host that stopped
        answering made every other host's answer late.
        """

        try:
            observation = await self.observe_endpoint(endpoint)
            return await service.in_domain(
                service.ingest_observation, observation, expected_version=endpoint._record_version,
            )
        except Exception as exc:
            code = classify_failure(exc)
            # The bounded class and message only; never SSH output or secrets.
            await service.in_domain(
                service.record_provider_failure,
                endpoint.id,
                f"{type(exc).__name__}: {exc}",
                code,
                expected_version=endpoint._record_version,
            )
            logger.warning(
                "collection failed: %s", code, extra={"endpoint_id": endpoint.id}
            )
            return {"error": code}

    async def collect_selected(
        self, service: BrokerService, endpoints: list[EndpointConfig]
    ) -> dict[str, object]:
        """Observe the given endpoints concurrently, for a targeted check.

        The periodic path does not come through here: it runs one independent
        task per endpoint so that nothing is shared between them, not even a
        start time.
        """

        results = await asyncio.gather(
            *(self.observe_and_ingest(service, endpoint) for endpoint in endpoints)
        )
        return {endpoint.id: result for endpoint, result in zip(endpoints, results, strict=True)}
