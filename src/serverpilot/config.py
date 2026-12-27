"""Strict, secret-free configuration for the global inventory and local service."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from serverpilot.keepalive_protocol import (
    KEEPALIVE_MAX_TARGET_PCT,
    KEEPALIVE_TARGET_LIMITS,
    KeepaliveTargets,
)


def keepalive_target_field(name: str, *, required: bool = False) -> Any:
    """A keepalive target in percent, bounded by the protocol's own table."""

    limit = KEEPALIVE_TARGET_LIMITS[name]
    return Field(
        ... if required else limit.default, ge=limit.minimum, le=KEEPALIVE_MAX_TARGET_PCT
    )


class ConfigurationError(ValueError):
    """Raised when a config is incomplete or has unknown/invalid values."""


KeepaliveAdapterId = Literal["server-script-v1"]
KeepalivePolicy = Literal["disabled", "idle_keepalive"]
RESERVED_SYSTEM_ID = "serverpilot-system"

# ---- the one configuration resolver ---------------------------------------
#
# Every configuration value the process needs is decided by `resolve` below, in
# one order: an argument the caller was given (a CLI flag) beats the
# environment, and the environment beats the built-in default.  `resolve` is
# also the only place that reads the environment for configuration, so the
# answer to "where does the control plane listen" is one function, not four
# modules each with its own inline default that could drift from the others.
#
# inventory.yaml is deliberately not one of these tiers.  It is a bootstrap
# seed, not a settings file: the endpoint table is filled from it once, while
# that table is still empty.  Once an endpoint row exists, the app and the CLI
# own endpoint inventory and the file is never re-applied over them.  What the
# file still supplies is the collector defaults and the reclaim windows, read
# at startup and resolved into their own value (see `CollectorSettings`).

CONTROL_PLANE_URL_VARIABLE = "SERVERPILOT_URL"
DEFAULT_CONTROL_PLANE_URL = "http://127.0.0.1:8787"
ACTOR_VARIABLE = "SERVERPILOT_ACTOR"
DEFAULT_ACTOR = "agent"
AUTOSTART_VARIABLE = "SERVERPILOT_AUTOSTART"
PROJECT_ROOT_VARIABLE = "SERVERPILOT_PROJECT_ROOT"


def resolve(
    variable: str,
    *,
    flag: str | None = None,
    default: str = "",
    environment: Mapping[str, str] | None = None,
) -> str:
    """Decide one configuration value: CLI flag > environment > default.

    Empty means unset at every tier.  An exported-but-empty variable is a shell
    unsetting it for the child, and a flag threaded through as an empty string
    is a caller that was given nothing; neither is a claim that the control
    plane lives at the empty string.
    """

    if flag:
        return flag
    source = os.environ if environment is None else environment
    return source.get(variable) or default


def control_plane_url(
    flag: str | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> str:
    """The loopback control plane every client, the MCP and the daemon dial."""

    return resolve(
        CONTROL_PLANE_URL_VARIABLE,
        flag=flag,
        default=DEFAULT_CONTROL_PLANE_URL,
        environment=environment,
    )


def control_plane_actor(
    flag: str | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> str:
    """The audit label a request carries; the control plane has no auth."""

    return resolve(ACTOR_VARIABLE, flag=flag, default=DEFAULT_ACTOR, environment=environment)


def autostart_enabled(*, environment: Mapping[str, str] | None = None) -> bool:
    """Whether an MCP session may start the macOS LaunchAgent for the user."""

    return resolve(AUTOSTART_VARIABLE, default="1", environment=environment).lower() not in {
        "0",
        "false",
        "no",
    }


def project_root_override(*, environment: Mapping[str, str] | None = None) -> Path | None:
    """A source checkout to prefer when locating packaged migrations."""

    configured = resolve(PROJECT_ROOT_VARIABLE, environment=environment)
    return Path(configured) if configured else None


@dataclass(frozen=True, slots=True)
class SSHBudgets:
    """The time an observation may take, split by what each phase can do.

    One number cannot mean both "how long may a TCP connection and an
    authentication take" and "how long may the whole observation take".  It did,
    and a probe that spent its budget reaching the host had none left to run
    `nvidia-smi`, so a slow network read as a dead server.  `connect` is handed
    to OpenSSH, which enforces it on connection setup alone; `command` is what
    the remote work gets afterwards.  Our own wall clock is their sum, so an
    expiry is unambiguous: ssh would already have exited with a message inside
    the connect budget, therefore a wall-clock expiry is always the command.
    """

    connect_seconds: int = 10
    command_seconds: int = 20
    # A master outlives an interval by a wide margin, so a healthy endpoint
    # never pays a handshake twice.  It is short enough that a socket left by a
    # crashed daemon stops being interesting within minutes.
    control_persist_seconds: int = 300
    # A channel whose peer stopped answering (laptop sleep, VPN drop) must die
    # and unlink its socket before the next probe reaches for it, or the probe
    # inherits a dead connection and waits out the whole command budget.
    server_alive_interval_seconds: int = 5
    server_alive_count_max: int = 3

    @property
    def probe_deadline_seconds(self) -> int:
        """The single wall clock one observation gets."""

        return self.connect_seconds + self.command_seconds

    @property
    def master_dead_after_seconds(self) -> int:
        return self.server_alive_interval_seconds * self.server_alive_count_max


SSH_BUDGETS = SSHBudgets()


def default_control_dir(home: Path | None = None) -> Path:
    """Where the daemon keeps its own multiplexed SSH sockets.

    Deliberately not the user's own control directory: a human-opened master
    (a cluster that costs a one-time authenticator code per login, say) must
    never be reused, evicted, or closed by the daemon.
    """

    root = home or Path.home()
    return (root / "Library/Application Support/ServerPilot/ssh").resolve()


def stale_after_seconds(interval_seconds: int) -> int:
    """When silence from an endpoint stops being an interval and becomes news.

    The only definition.  A host is not late until one full cycle plus one full
    probe could have completed and did not; deriving it from the interval alone
    (it used to be `interval * 3`) made the threshold shorter than a single
    legal slow probe, so a healthy host that answered slowly was reported
    unreachable.
    """

    return interval_seconds + SSH_BUDGETS.probe_deadline_seconds


class CollectorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    interval_seconds: int = Field(default=10, ge=1, le=3600)
    # How long a compute process stays a current fact after its last sighting.
    # The compute-app probe is separate from the GPU query and returns an empty
    # list both for "nothing runs here" and for "this PID namespace cannot see
    # the process", while observation completeness is decided by the GPU probe
    # alone.  One absent listing is therefore never evidence that a process
    # ended; only an unbroken run of them is.
    #
    # This window is measured on `ProcessObservation.absent_since`, which the
    # endpoint's own complete observations advance and which a failed or
    # incomplete collection clears.  An outage restarts the absence instead of
    # counting toward it, so the window can be short enough that a card its
    # owner has released comes back quickly.
    process_absence_grace_seconds: int = Field(default=60, ge=30, le=3600)


@dataclass(frozen=True, slots=True)
class CollectorSettings:
    """The collector settings actually in force, held apart from the file.

    `InventoryConfig.collector` is what inventory.yaml says.  It used to also
    be what was running: saving a new interval in the app wrote the number back
    into that parsed object, so one object answered both "what does the file
    contain" and "what is the collector doing", and after the first save it
    disagreed with the file on disk.  The two are now separate values, and the
    running one is immutable -- changing it means building a new one.
    """

    enabled: bool
    interval_seconds: int
    process_absence_grace_seconds: int

    @classmethod
    def resolved(cls, config: CollectorConfig, *, interval_seconds: int | None = None) -> CollectorSettings:
        """Same order as `resolve`: the knob a user saved beats the file."""

        return cls(
            enabled=config.enabled,
            interval_seconds=(
                config.interval_seconds if interval_seconds is None else interval_seconds
            ),
            process_absence_grace_seconds=config.process_absence_grace_seconds,
        )

    @property
    def stale_after_seconds(self) -> int:
        return stale_after_seconds(self.interval_seconds)


class ProjectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")
    display_name: str = Field(min_length=1, max_length=120)
    weight: int = Field(default=1, ge=1, le=1000)
    quota_gpus: int | None = Field(default=None, ge=1)
    concurrency_limit: int | None = Field(default=None, ge=1)


def absolute_single_line_path(value: str) -> str:
    if not value.startswith("/") or "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError("workspace_path must be an absolute single-line path")
    return value


def plain_text(value: str | None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("text must be plain text without NUL")
    return value


class ServerGroupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,127}$")
    display_name: str = Field(min_length=1, max_length=120)
    workspace_path: str = Field(min_length=1, max_length=2000)
    environment_notes: str | None = Field(default=None, max_length=8000)
    description: str | None = Field(default=None, max_length=1000)

    @field_validator("workspace_path")
    @classmethod
    def valid_workspace_path(cls, value: str) -> str:
        return absolute_single_line_path(value)

    @field_validator("environment_notes", "description")
    @classmethod
    def plain_text_fields(cls, value: str | None) -> str | None:
        return plain_text(value)


class EndpointConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Filled by the broker after loading a row. Inventory cannot supply it
    # and a probe never sends it to a remote host or plugin.
    _record_version: str | None = PrivateAttr(default=None)

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,127}$")
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535)
    ssh_user: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,31}$")
    ssh_alias: str | None = Field(default=None, min_length=1, max_length=120)
    # Optional per-endpoint override when server_group_id names a group.
    # Inventory still requires a path or a group default.
    workspace_path: str | None = Field(default=None, min_length=1, max_length=2000)
    # A closed profile chooses the probe. Built-in ids plus discovered plugin
    # ids are accepted; this is not a command, shell fragment, key path, or
    # SSH option supplied by inventory.
    #
    # Whether the name resolves is checked where an endpoint is written, not
    # here.  Validating it here meant building a config object could fork a
    # plugin's `info`, so listing the endpoints to collect could fail on one bad
    # row and take every other endpoint's collection down with it.
    observation_profile: str = Field(default="linux", min_length=1, max_length=40)
    # Optional sealed lifecycle adapter. None means keepalive is completely off.
    keepalive_adapter_id: KeepaliveAdapterId | None = None
    # Desired policy only; actual ownership remains a per-GPU lease and starts
    # disabled for both new and migrated endpoints.
    keepalive_policy: KeepalivePolicy = "disabled"
    # What each held card is driven to; see KEEPALIVE_TARGET_LIMITS.
    keepalive_target_utilization_pct: int = keepalive_target_field("target_utilization_pct")
    keepalive_target_gpu_memory_pct: int = keepalive_target_field("target_gpu_memory_pct")
    keepalive_target_cpu_pct: int = keepalive_target_field("target_cpu_pct")
    keepalive_target_memory_pct: int = keepalive_target_field("target_memory_pct")
    labels: list[str] = Field(default_factory=list)
    server_group_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,127}$")
    expected_gpu_count: int | None = Field(default=None, ge=1, le=1024)
    expected_gpu_total_vram_mib: int | None = Field(default=None, ge=1)
    # Kept as a tolerated legacy inventory field.  Endpoint access is global;
    # a claim's project_id is not pre-registered or scoped to a server.
    project_ids: list[str] = Field(default_factory=list)

    @property
    def keepalive_targets(self) -> KeepaliveTargets:
        return KeepaliveTargets(
            target_utilization_pct=self.keepalive_target_utilization_pct,
            target_gpu_memory_pct=self.keepalive_target_gpu_memory_pct,
            target_cpu_pct=self.keepalive_target_cpu_pct,
            target_memory_pct=self.keepalive_target_memory_pct,
        )

    @field_validator("labels", "project_ids")
    @classmethod
    def unique_nonempty_values(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("list values must be non-empty")
        if len(values) != len(set(values)):
            raise ValueError("list values must not contain duplicates")
        return values

    @field_validator("workspace_path")
    @classmethod
    def valid_workspace_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return absolute_single_line_path(value)

    @model_validator(mode="after")
    def idle_keepalive_requires_adapter(self) -> EndpointConfig:
        if self.keepalive_policy == "idle_keepalive" and self.keepalive_adapter_id is None:
            raise ValueError("idle_keepalive requires a sealed keepalive adapter")
        return self


class InventoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    collector: CollectorConfig = Field(default_factory=CollectorConfig)
    # Accepted for existing inventory files only. The service no longer reads
    # this value; HELD leases stay until explicit expiry, release, or reconcile.
    held_lease_startup_grace_seconds: int = Field(default=120, ge=1, le=3600)
    # Two-phase reclaim of workload leases that hold GPUs without running
    # anything.  Both windows count only continuously observed idle time: a
    # stale observation resets the clock, so a collector outage can never be
    # mistaken for an idle workload.
    idle_lease_alert_seconds: int = Field(default=600, ge=60, le=86400)
    idle_lease_reclaim_seconds: int = Field(default=3600, ge=120, le=604800)
    # A card idle while a sibling on its server works, which is how a batch
    # winds down. Of the gaps measured on live leases, the median was a minute
    # and 4% ran past thirty, so this returns cards without taking many that
    # were about to be used again.
    idle_card_reclaim_seconds: int = Field(default=1800, ge=120, le=604800)
    # On a server with keepalive enabled, a workload lease stops ServerPilot's
    # own hold and leaves an idle card at 0% load, risking cloud low-utilization
    # shutdown. Reclaim such idle cards unconditionally after this window;
    # neither heartbeats nor repeating allocate may postpone it.
    keepalive_idle_reclaim_seconds: int = Field(default=600, ge=60, le=3600)
    # How long a GPU stays off limits to a fresh keepalive worker after the
    # workload lease that held it was released.  Releasing is the only "the
    # owner is done" signal the control plane has, and a staged job's gap
    # between two batches of shards can look exactly like it (p8908: occupancy
    # took 80% of the VRAM eight seconds after a release, inside a gap of about
    # 270s).  600s gives that gap room while reusing the order of magnitude
    # already trusted just above to separate "mid-run gap" from "actually
    # done".  This gates only a keepalive worker *starting*; handing an
    # already-running one back for an agent's claim is a separate path.
    keepalive_start_cooldown_seconds: int = Field(default=600, ge=0, le=86400)
    # Project policies are optional.  The broker creates a neutral record when
    # a claim first uses an otherwise unknown project_id.
    projects: list[ProjectConfig] = Field(default_factory=list)
    server_groups: list[ServerGroupConfig] = Field(default_factory=list)
    endpoints: list[EndpointConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def reclaim_follows_alert(self) -> InventoryConfig:
        if self.idle_lease_reclaim_seconds < self.idle_lease_alert_seconds:
            raise ValueError("idle_lease_reclaim_seconds must be >= idle_lease_alert_seconds")
        return self

    @model_validator(mode="after")
    def validate_identity_and_project_references(self) -> InventoryConfig:
        project_ids = [project.id for project in self.projects]
        if RESERVED_SYSTEM_ID in project_ids:
            raise ValueError("the ServerPilot internal project id is reserved")
        if len(project_ids) != len(set(project_ids)):
            raise ValueError("project ids must be unique")
        endpoint_ids = [endpoint.id for endpoint in self.endpoints]
        if len(endpoint_ids) != len(set(endpoint_ids)):
            raise ValueError("endpoint ids must be unique")
        endpoint_addresses = [(endpoint.host, endpoint.port) for endpoint in self.endpoints]
        if len(endpoint_addresses) != len(set(endpoint_addresses)):
            raise ValueError("host:port endpoint identities must be unique")
        if any(RESERVED_SYSTEM_ID in endpoint.project_ids for endpoint in self.endpoints):
            raise ValueError("the ServerPilot internal project id is reserved")
        group_ids = [group.id for group in self.server_groups]
        if len(group_ids) != len(set(group_ids)):
            raise ValueError("server_group ids must be unique")
        group_id_set = set(group_ids)
        for endpoint in self.endpoints:
            if (
                endpoint.server_group_id is not None
                and endpoint.server_group_id not in group_id_set
            ):
                raise ValueError(
                    f"endpoint {endpoint.id} references unknown server_group_id "
                    f"{endpoint.server_group_id}"
                )
            if endpoint.workspace_path is None and endpoint.server_group_id is None:
                raise ValueError(
                    "every configured endpoint requires workspace_path or a server group default"
                )
        return self


def load_inventory(path: Path) -> InventoryConfig:
    """Load YAML with strict schema validation and no implicit defaults for required facts."""

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigurationError(f"cannot read inventory {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigurationError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigurationError(f"inventory {path} must be a mapping")
    try:
        return InventoryConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigurationError(f"invalid inventory {path}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings for the loopback control plane."""

    database_url: str
    inventory_path: Path
    project_root: Path | None = None
    bind_host: str = "127.0.0.1"
    bind_port: int = 8787
    daemon_instance_id: str | None = None
    request_body_limit_bytes: int = 256_000
    rate_limit_per_minute: int = 120
