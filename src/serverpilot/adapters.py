"""Internal typed adapter registry for external GPU backends.

Adapters are intentionally sealed to the built-in identifiers in this module.
They do not receive BrokerService, database sessions, actors, or claim state.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from serverpilot.config import SSH_BUDGETS, EndpointConfig, default_control_dir
from serverpilot.keepalive_protocol import (
    KEEPALIVE_INSPECT_COMMAND,
    KEEPALIVE_PROTOCOL_INFO_CAPABILITIES,
    KEEPALIVE_PROTOCOL_INFO_COMMAND,
    KEEPALIVE_REMOTE_COMMAND,
    KEEPALIVE_SCHEMA_VERSION,
    KeepaliveAttestationRequest,
    KeepaliveAttestationResponse,
    KeepaliveGPUResult,
    KeepaliveRequest,
    KeepaliveResponse,
    validate_gpu_uuid,
)
from serverpilot.observation_probe import (
    GPU_CPU_ONLY as GPU_CPU_ONLY,
)
from serverpilot.observation_probe import (
    GPU_QUERY as GPU_QUERY,
)
from serverpilot.observation_probe import (
    GPU_SECTION as GPU_SECTION,
)
from serverpilot.observation_probe import (
    GPU_UNAVAILABLE as GPU_UNAVAILABLE,
)
from serverpilot.observation_probe import (
    HOST_RESOURCES_QUERY as HOST_RESOURCES_QUERY,
)
from serverpilot.observation_probe import (
    HOST_RESOURCES_SECTION as HOST_RESOURCES_SECTION,
)
from serverpilot.observation_probe import (
    IDENTITY_QUERY as IDENTITY_QUERY,
)
from serverpilot.observation_probe import (
    IDENTITY_SECTION as IDENTITY_SECTION,
)
from serverpilot.observation_probe import (
    PROCESS_DETAILS_SECTION as PROCESS_DETAILS_SECTION,
)
from serverpilot.observation_probe import (
    PROCESS_QUERY as PROCESS_QUERY,
)
from serverpilot.observation_probe import (
    PROCESS_SECTION as PROCESS_SECTION,
)
from serverpilot.observation_probe import (
    RAW_SSH_COMBINED_QUERY as RAW_SSH_COMBINED_QUERY,
)

AdapterId = Literal["raw-ssh", "server-script-v1"]
Capability = Literal[
    "observation",
    "endpoint_keepalive",
]
RawSSHProbe = Literal["endpoint-telemetry"]
ObservationProfile = str




# There is no profile table here any more. A second built-in that differed from
# this one only by a shell string was a distinction the probe already makes for
# itself, because the combined query reports GPU_CPU_ONLY when nvidia-smi is
# absent. The surviving profile's id is named once, in `plugins`, which is what
# answers whether a profile exists at all.


class AdapterRegistryError(KeyError):
    """Raised when a requested sealed adapter id is not registered."""


@dataclass(frozen=True, slots=True)
class AdapterDefinition:
    id: AdapterId
    capabilities: frozenset[Capability]


class AdapterRegistry:
    def __init__(self, definitions: tuple[AdapterDefinition, ...]) -> None:
        by_id = {definition.id: definition for definition in definitions}
        if len(by_id) != len(definitions):
            raise ValueError("adapter definitions must use unique ids")
        self._definitions = MappingProxyType(by_id)

    def get(self, adapter_id: str) -> AdapterDefinition:
        try:
            return self._definitions[adapter_id]  # type: ignore[index]
        except KeyError as exc:
            raise AdapterRegistryError(f"unknown adapter: {adapter_id}") from exc

    def require_capability(self, adapter_id: str, capability: Capability) -> AdapterDefinition:
        definition = self.get(adapter_id)
        if capability not in definition.capabilities:
            raise AdapterRegistryError(f"adapter {adapter_id} does not provide {capability}")
        return definition

    def ids(self) -> tuple[AdapterId, ...]:
        return tuple(self._definitions)


@dataclass(frozen=True, slots=True)
class RawSSHResult:
    returncode: int
    stdout: str
    stderr: str
    stdout_truncated: bool = False
    stderr_truncated: bool = False


MAX_RAW_SSH_STDOUT_BYTES = 1_048_576
MAX_RAW_SSH_STDERR_BYTES = 16_384


async def _read_bounded_stream(
    stream: asyncio.StreamReader,
    *,
    maximum_bytes: int,
) -> tuple[bytes, bool]:
    """Drain a process stream while retaining only a bounded prefix.

    Continuing to drain after the limit prevents a noisy remote process from
    deadlocking on a full SSH pipe, while retaining no unbounded output in the
    broker process.
    """

    chunks: list[bytes] = []
    retained = 0
    truncated = False
    while chunk := await stream.read(65_536):
        remaining = maximum_bytes - retained
        if remaining > 0:
            chunks.append(chunk[:remaining])
            retained += min(len(chunk), remaining)
        if len(chunk) > remaining:
            truncated = True
    return b"".join(chunks), truncated


def _decode_remote_output(value: bytes, *, stream_name: str) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"SSH {stream_name} is not valid UTF-8") from exc


def control_socket_path(endpoint: EndpointConfig, control_dir: Path) -> Path:
    """Where this endpoint's multiplexed channel lives.

    Not OpenSSH's own `%C`: that expands to 64 hex characters, and under a macOS
    Application Support directory the result exceeds the 104-byte `sun_path`
    limit, at which point multiplexing silently does not happen.  A 16-character
    digest of the connection triple keeps the whole path short while still
    giving one socket per (user, host, port).
    """

    digest = hashlib.sha256(
        f"{endpoint.ssh_user}@{endpoint.host}:{endpoint.port}".encode()
    ).hexdigest()[:16]
    return control_dir / digest


def endpoint_ssh_argv(
    endpoint: EndpointConfig, *, control_dir: Path, remote_command: str
) -> tuple[str, ...]:
    """The sealed option list for every SSH call the daemon makes to an endpoint.

    Observation and the keepalive helper share it, and with it one master per
    (user, host, port).  The helper once opened its own connection on every call,
    so on a day when new handshakes were slow its preflight timed out while the
    observation riding the master stayed healthy, and a free card could not be
    claimed.

    Multiplexing is the point: without it every cycle paid a full TCP handshake,
    key exchange and authentication per host, which over a VPN cost more than
    half of a probe's entire budget and made a slow moment look like six dead
    servers.  `ControlMaster=auto` means the first probe opens the channel and
    every later one rides it; nothing in ServerPilot supervises, restarts or
    health-checks a master, because OpenSSH already does.

    The user's own `~/.ssh/config` is deliberately still read (a host may need
    ProxyJump or a non-default identity), while every option that decides how a
    probe fails is pinned here so an endpoint cannot configure it.
    """

    return (
        "ssh",
        "-T",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"ConnectTimeout={SSH_BUDGETS.connect_seconds}",
        # A channel whose peer vanished must die on its own before the next
        # probe reaches for it; otherwise the probe inherits a dead connection
        # and spends the full command budget discovering that.
        "-o", f"ServerAliveInterval={SSH_BUDGETS.server_alive_interval_seconds}",
        "-o", f"ServerAliveCountMax={SSH_BUDGETS.server_alive_count_max}",
        "-o", "ControlMaster=auto",
        # Quoted: ssh parses an option value by whitespace, and the macOS data
        # directory is under "Application Support". An unquoted path with a
        # space is rejected as "extra arguments at end of line", which fails
        # every probe on the machine while looking like an SSH problem.
        "-o", f'ControlPath="{control_socket_path(endpoint, control_dir)}"',
        "-o", f"ControlPersist={SSH_BUDGETS.control_persist_seconds}",
        # Offer one identity rather than every key an agent holds, so a
        # misconfigured host fails as auth instead of exhausting MaxAuthTries.
        "-o", "IdentitiesOnly=yes",
        "-o", "PreferredAuthentications=publickey",
        "-o", "NumberOfPasswordPrompts=0",
        "-o", "LogLevel=ERROR",
        "-p", str(endpoint.port),
        f"{endpoint.ssh_user}@{endpoint.host}",
        remote_command,
    )


def clear_control_sockets(control_dir: Path) -> None:
    """Drop sockets left by a previous daemon generation.

    A socket file whose master died with the process makes `ControlMaster=auto`
    refuse to multiplex for as long as the file exists, which would silently
    return every probe to the un-multiplexed cost that this design exists to
    remove.  Any master that genuinely survived exits on its own ControlPersist
    timer.
    """

    control_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for socket_path in control_dir.iterdir():
        with contextlib.suppress(OSError):
            socket_path.unlink()


async def run_sealed_ssh(
    endpoint: EndpointConfig,
    *,
    remote_command: str,
    control_dir: Path,
    deadline_seconds: float,
    what: str,
) -> RawSSHResult:
    """Run one fixed command over the endpoint's sealed SSH options.

    Output is bounded and the whole call has a wall clock. Observation and
    stopping a returned task's processes are the two callers, and both go
    through here so neither can drift to an unbounded or differently
    configured connection.
    """

    process = await asyncio.create_subprocess_exec(
        *endpoint_ssh_argv(endpoint, control_dir=control_dir, remote_command=remote_command),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def read_result() -> tuple[bytes, bytes, bool, bool]:
        if getattr(process, "stdout", None) is None or getattr(process, "stderr", None) is None:
            # Compatibility path for a deliberately minimal fake process. The
            # production subprocess always supplies pipes, which takes the
            # bounded streaming path below.
            stdout, stderr = await process.communicate()
            stdout_truncated = len(stdout) > MAX_RAW_SSH_STDOUT_BYTES
            stderr_truncated = len(stderr) > MAX_RAW_SSH_STDERR_BYTES
            return (
                stdout[:MAX_RAW_SSH_STDOUT_BYTES],
                stderr[:MAX_RAW_SSH_STDERR_BYTES],
                stdout_truncated,
                stderr_truncated,
            )
        (stdout, stdout_truncated), (stderr, stderr_truncated) = await asyncio.gather(
            _read_bounded_stream(process.stdout, maximum_bytes=MAX_RAW_SSH_STDOUT_BYTES),
            _read_bounded_stream(process.stderr, maximum_bytes=MAX_RAW_SSH_STDERR_BYTES),
        )
        await process.wait()
        return stdout, stderr, stdout_truncated, stderr_truncated

    try:
        stdout, stderr, stdout_truncated, stderr_truncated = await asyncio.wait_for(
            read_result(), timeout=deadline_seconds
        )
    except TimeoutError as exc:
        # OpenSSH enforces ConnectTimeout on connection setup alone, so a
        # session that connected can still hang on the remote work.  This is
        # the whole call's wall clock, and because it is strictly longer than
        # the connect budget, reaching it always means the remote command is
        # what did not finish.
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise TimeoutError(
            f"SSH {what} timed out after {deadline_seconds} seconds for {endpoint.id}"
        ) from exc
    return RawSSHResult(
        returncode=process.returncode or 0,
        stdout=_decode_remote_output(stdout, stream_name="stdout"),
        stderr=_decode_remote_output(stderr, stream_name="stderr"),
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
    )


#: How long one extra connection may take to say why a probe failed silently.
SILENT_FAILURE_DIAGNOSIS_SECONDS = 15.0


async def explain_silent_ssh_failure(endpoint: EndpointConfig, *, control_dir: Path) -> str | None:
    """Why ssh exited 255 without a word, from one fresh connection allowed to talk.

    The sealed options carry ``LogLevel=ERROR`` so a login banner cannot crowd a
    probe's bounded output. OpenSSH reports a server that drops the connection
    ("Connection closed by ...") at INFO, though, so a dead sshd behind a live
    port forward read as a bare 255 for days. One connection outside the shared
    master, at INFO, running ``true``, says what happened; only its last line
    is kept.
    """

    replaced = {"LogLevel=ERROR": "LogLevel=INFO", "ControlMaster=auto": "ControlMaster=no"}
    argv = [
        "ControlPath=none" if item.startswith("ControlPath=") else replaced.get(item, item)
        for item in endpoint_ssh_argv(endpoint, control_dir=control_dir, remote_command="true")
    ]
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return None
    try:
        _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=SILENT_FAILURE_DIAGNOSIS_SECONDS)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        return None
    lines = [
        line.strip() for line in (stderr or b"").decode("utf-8", "replace").splitlines()
        # OpenSSH's own advisories are not the reason a connection failed.
        if line.strip() and not line.lstrip().startswith("**")
    ]
    return lines[-1][:300] if lines else None


class RawSSHObservationAdapter:
    id: AdapterId = "raw-ssh"

    async def run_probe(
        self,
        endpoint: EndpointConfig,
        *,
        probe: RawSSHProbe,
        control_dir: Path,
    ) -> RawSSHResult:
        if probe != "endpoint-telemetry":
            raise ValueError(f"unknown raw SSH probe: {probe}")
        return await run_sealed_ssh(
            endpoint,
            remote_command=RAW_SSH_COMBINED_QUERY,
            control_dir=control_dir,
            deadline_seconds=SSH_BUDGETS.probe_deadline_seconds,
            what="observation",
        )


class AdapterCommandError(RuntimeError):
    def __init__(self, message: str, *, access_required: bool = False, uncertain: bool = False):
        super().__init__(message)
        self.access_required = access_required
        self.uncertain = uncertain


def _clean_output(value: str) -> str:
    value = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", value)
    return value.replace("\r", "").strip()


class ServerScriptKeepaliveAdapter:
    """Mutating adapter with one sealed, exact-GPU reconciliation operation."""

    id: AdapterId = "server-script-v1"
    # The preflight gets exactly an observation's budget: it is the same kind of
    # call over the same master, so a host that can be observed can be probed.
    probe_timeout_seconds = SSH_BUDGETS.probe_deadline_seconds
    timeout_seconds = 45

    def __init__(self, control_dir: Path | None = None) -> None:
        self._control_dir = control_dir

    @property
    def control_dir(self) -> Path:
        return self._control_dir or default_control_dir()

    async def _spawn(self, endpoint: EndpointConfig, remote_command: str, *, stdin: int) -> Any:
        return await asyncio.create_subprocess_exec(
            *endpoint_ssh_argv(endpoint, control_dir=self.control_dir, remote_command=remote_command),
            stdin=stdin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    @staticmethod
    def _incompatible_helper(message: str) -> AdapterCommandError:
        return AdapterCommandError(
            f"keepalive_helper_incompatible: {message}",
            uncertain=False,
        )

    @staticmethod
    def _unreachable_helper(message: str) -> AdapterCommandError:
        # Not a verdict on the helper: the preflight never got an answer, and
        # it runs before any mutation, so nothing on the host has changed.
        return AdapterCommandError(
            f"keepalive_helper_unreachable: {message}",
            uncertain=False,
        )

    async def _probe_helper(self, endpoint: EndpointConfig) -> None:
        """Verify the remote helper's v3 protocol before sending a mutation."""

        remote_command = (
            f"cd -- {shlex.quote(endpoint.workspace_path or '')} && "
            f"{KEEPALIVE_PROTOCOL_INFO_COMMAND}"
        )
        process: Any | None = None
        try:
            process = await self._spawn(endpoint, remote_command, stdin=asyncio.subprocess.DEVNULL)
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self.probe_timeout_seconds
            )
        except TimeoutError as exc:
            if process is not None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                with contextlib.suppress(Exception):
                    await process.wait()
            raise self._unreachable_helper("protocol-info probe timed out") from exc
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise self._unreachable_helper(
                f"protocol-info probe could not start: {type(exc).__name__}"
            ) from exc
        if process.returncode == 255:
            # OpenSSH's own exit status: the connection or authentication
            # failed, so the helper was never asked anything.
            detail = _clean_output(_decode_remote_output(stderr[:16_384], stream_name="stderr"))
            raise self._unreachable_helper(detail[-500:] if detail else "ssh exited with code 255")
        if process.returncode != 0:
            detail = _clean_output(_decode_remote_output(stderr[:16_384], stream_name="stderr"))
            raise self._incompatible_helper(
                detail[-500:] if detail else f"protocol-info exited with code {process.returncode}"
            )
        try:
            decoded = json.loads(stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise self._incompatible_helper("protocol-info is not valid JSON") from exc
        if not isinstance(decoded, dict):
            raise self._incompatible_helper("protocol-info must be a JSON object")
        if decoded.get("kind") != "serverpilot-keepalive":
            raise self._incompatible_helper("protocol-info kind is incompatible")
        if decoded.get("schema_version") != KEEPALIVE_SCHEMA_VERSION:
            raise self._incompatible_helper(
                "protocol-info schema version mismatch: "
                f"expected {KEEPALIVE_SCHEMA_VERSION}, got {decoded.get('schema_version')!r}"
            )
        capabilities = decoded.get("capabilities")
        if (
            not isinstance(capabilities, list)
            or not all(isinstance(capability, str) for capability in capabilities)
            or not set(KEEPALIVE_PROTOCOL_INFO_CAPABILITIES) <= set(capabilities)
        ):
            raise self._incompatible_helper(
                "protocol-info capabilities are missing required v3 features"
            )

    async def set_enabled(
        self,
        endpoint: EndpointConfig,
        enabled: bool,
        gpu_uuids: list[str],
    ) -> KeepaliveResponse:
        """Set only ``gpu_uuids`` using the fixed v3 helper command.

        The UUID set is derived by BrokerService from its current endpoint
        lease, never supplied by REST/MCP callers.  The adapter validates the
        request before starting SSH and requires the remote response to map
        exactly back to that set, preventing a helper from widening a request
        to another GPU on the same host.
        """

        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        if not isinstance(gpu_uuids, list):
            raise ValueError("gpu_uuids must be a list")
        try:
            requested = tuple(validate_gpu_uuid(gpu_uuid) for gpu_uuid in gpu_uuids)
        except ValueError as exc:
            raise ValueError("gpu_uuids contains malformed UUIDs") from exc
        if not requested:
            raise ValueError("gpu_uuids cannot be empty")
        if len(set(requested)) != len(requested):
            raise ValueError("gpu_uuids contains duplicates")
        if endpoint.workspace_path is None:
            raise AdapterCommandError("endpoint workspace_path is required for keepalive")
        await self._probe_helper(endpoint)
        payload = KeepaliveRequest(
            enabled=enabled, gpu_uuids=requested, targets=endpoint.keepalive_targets
        ).encode()
        remote_command = (
            f"cd -- {shlex.quote(endpoint.workspace_path)} && {KEEPALIVE_REMOTE_COMMAND}"
        )
        process = await self._spawn(endpoint, remote_command, stdin=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(payload), timeout=self.timeout_seconds
            )
        except TimeoutError as exc:
            process.kill()
            await process.wait()
            raise AdapterCommandError(
                "endpoint keepalive operation timed out; its remote outcome is unknown",
                uncertain=True,
            ) from exc
        cleaned_stderr = _clean_output(_decode_remote_output(stderr[:16_384], stream_name="stderr"))
        if process.returncode != 0:
            message = cleaned_stderr or f"helper exited with code {process.returncode}"
            raise AdapterCommandError(message[-1500:], uncertain=True)
        try:
            response = KeepaliveResponse.decode(stdout)
        except ValueError as exc:
            raise AdapterCommandError(
                f"endpoint keepalive returned an invalid response: {exc}", uncertain=True
            ) from exc
        if response.enabled is not enabled:
            raise AdapterCommandError(
                "endpoint keepalive returned the wrong desired state", uncertain=True
            )
        self._validate_exact_result_mapping(response.results, requested, enabled)
        return response

    async def attest_workers(
        self,
        endpoint: EndpointConfig,
        gpu_uuids: list[str],
    ) -> KeepaliveAttestationResponse:
        """Return sealed helper evidence for exactly ``gpu_uuids``.

        This is read-only: it never starts, stops, or discovers processes.  It
        can only ask the endpoint helper to validate UUIDs supplied by the
        Broker against that helper's own v3 state and fixed worker marker.
        """

        if not isinstance(gpu_uuids, list):
            raise ValueError("gpu_uuids must be a list")
        try:
            requested = tuple(validate_gpu_uuid(gpu_uuid) for gpu_uuid in gpu_uuids)
        except ValueError as exc:
            raise ValueError("gpu_uuids contains malformed UUIDs") from exc
        if not requested:
            raise ValueError("gpu_uuids cannot be empty")
        if len(set(requested)) != len(requested):
            raise ValueError("gpu_uuids contains duplicates")
        if endpoint.workspace_path is None:
            raise AdapterCommandError("endpoint workspace_path is required for keepalive")
        await self._probe_helper(endpoint)
        payload = KeepaliveAttestationRequest(gpu_uuids=requested).encode()
        remote_command = (
            f"cd -- {shlex.quote(endpoint.workspace_path)} && {KEEPALIVE_INSPECT_COMMAND}"
        )
        process = await self._spawn(endpoint, remote_command, stdin=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(payload), timeout=self.timeout_seconds
            )
        except TimeoutError as exc:
            process.kill()
            await process.wait()
            raise AdapterCommandError("endpoint keepalive attestation timed out") from exc
        cleaned_stderr = _clean_output(_decode_remote_output(stderr[:16_384], stream_name="stderr"))
        if process.returncode != 0:
            message = cleaned_stderr or f"helper exited with code {process.returncode}"
            raise AdapterCommandError(f"endpoint keepalive attestation failed: {message[-1500:]}")
        try:
            response = KeepaliveAttestationResponse.decode(stdout)
        except ValueError as exc:
            raise AdapterCommandError(
                f"endpoint keepalive attestation returned an invalid response: {exc}"
            ) from exc
        self._validate_exact_attestation_mapping(response, requested)
        return response

    @staticmethod
    def _validate_exact_result_mapping(
        results: tuple[KeepaliveGPUResult, ...],
        requested: tuple[str, ...],
        enabled: bool,
    ) -> None:
        """Reject reordered-safe but widened, partial, or ambiguous helper output."""

        result_uuids = tuple(result.gpu_uuid for result in results)
        if len(result_uuids) != len(set(result_uuids)) or set(result_uuids) != set(requested):
            raise AdapterCommandError(
                "endpoint keepalive response does not map exactly to requested GPUs",
                uncertain=True,
            )
        expected_status = "running" if enabled else "stopped"
        if any(result.status != expected_status for result in results):
            raise AdapterCommandError(
                "endpoint keepalive response contains inconsistent GPU state",
                uncertain=True,
            )

    @staticmethod
    def _validate_exact_attestation_mapping(
        response: KeepaliveAttestationResponse,
        requested: tuple[str, ...],
    ) -> None:
        observed = tuple(worker.gpu_uuid for worker in response.workers)
        if len(observed) != len(set(observed)) or set(observed) != set(requested):
            raise AdapterCommandError(
                "endpoint keepalive attestation does not map exactly to requested GPUs"
            )


_ADAPTER_DEFINITIONS = (
    AdapterDefinition(id="raw-ssh", capabilities=frozenset({"observation"})),
    AdapterDefinition(
        id="server-script-v1",
        capabilities=frozenset({"endpoint_keepalive"}),
    ),
)

ADAPTER_REGISTRY = AdapterRegistry(_ADAPTER_DEFINITIONS)
RAW_SSH_OBSERVATION_ADAPTER = RawSSHObservationAdapter()
SERVER_SCRIPT_KEEPALIVE_ADAPTER = ServerScriptKeepaliveAdapter()


def endpoint_keepalive_adapter(adapter_id: str) -> ServerScriptKeepaliveAdapter:
    ADAPTER_REGISTRY.require_capability(adapter_id, "endpoint_keepalive")
    if adapter_id != SERVER_SCRIPT_KEEPALIVE_ADAPTER.id:  # sealed exhaustiveness check
        raise AdapterRegistryError(f"unknown endpoint keepalive adapter: {adapter_id}")
    return SERVER_SCRIPT_KEEPALIVE_ADAPTER


def direct_claim_budget_seconds() -> int:
    """Worst-case seconds for one direct claim, derived from the timeouts it uses.

    A claim holds one host, so the cost is one helper probe, one stop, and the
    one fresh observation that proves the cards are empty. Publishing the
    derived number is what lets a caller size its own wait from the group it is
    claiming from, instead of guessing a per-GPU constant that no server-side
    step actually scales with.
    """

    return (
        ServerScriptKeepaliveAdapter.probe_timeout_seconds
        + ServerScriptKeepaliveAdapter.timeout_seconds
        + SSH_BUDGETS.probe_deadline_seconds
    )
