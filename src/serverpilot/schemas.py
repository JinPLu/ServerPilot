"""External contracts. Unknown fields are rejected so admission is never guessed."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from serverpilot.agent_identity import project_slug
from serverpilot.config import (
    KeepaliveAdapterId,
    KeepalivePolicy,
    absolute_single_line_path,
    keepalive_target_field,
    plain_text,
)
from serverpilot.directory import GroupName, GuidePatch, Version, reusable_text
from serverpilot.host_identity import normalize_host, parse_ssh, server_id
from serverpilot.keepalive_protocol import KeepaliveTargets
from serverpilot.provider_contract import AllocationFact


class SchedulerNode(BaseModel):
    """A scheduler node within one endpoint; never a physical GPU identity."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(min_length=1, max_length=255)
    state: str = Field(min_length=1, max_length=100)
    total_gpus: int = Field(ge=0, le=100_000)
    allocated_gpus: int = Field(ge=0, le=100_000)
    schedulable: bool

    @model_validator(mode="after")
    def validate_allocation(self) -> SchedulerNode:
        if self.allocated_gpus > self.total_gpus:
            raise ValueError("allocated GPUs exceed node total")
        return self


def scheduler_nodes(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ValueError("scheduler.nodes must be a list")
    nodes = [SchedulerNode.model_validate(item).model_dump() for item in value]
    names = [node["name"] for node in nodes]
    if len(set(names)) != len(names):
        raise ValueError("scheduler node names must be unique within an endpoint")
    return nodes

DEFAULT_LEASE_WINDOW_SECONDS = 8 * 60 * 60


def optional_absolute_workspace_path(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return absolute_single_line_path(stripped)


def resolve_stored_workspace_override(
    *,
    server_group_id: str | None,
    workspace_path: str | None,
    workspace_path_override: str | None,
    fields_set: set[str],
    require_ungrouped_path: bool,
) -> str | None:
    """Resolve the stored per-endpoint workspace override.

    Explicit ``workspace_path_override`` wins (null means inherit). Grouped
    callers that omit it may still pass a legacy ``workspace_path``. Ungrouped
    endpoints need a non-null stored override. Conflicting non-equal values fail.
    """

    override_explicit = "workspace_path_override" in fields_set
    legacy_explicit = "workspace_path" in fields_set
    override_value = workspace_path_override if override_explicit else None
    legacy_value = workspace_path if legacy_explicit else None
    if override_explicit and legacy_explicit and override_value != legacy_value:
        raise ValueError("workspace_path and workspace_path_override conflict")
    if override_explicit:
        stored = override_value
    elif legacy_explicit:
        stored = legacy_value
    else:
        stored = None
    if require_ungrouped_path and server_group_id is None and stored is None:
        raise ValueError("workspace_path or workspace_path_override is required when ungrouped")
    return stored


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ControlPlaneSnapshotData(StrictModel):
    current: dict[str, Any]
    history: dict[str, Any]


class ControlPlaneSnapshot(StrictModel):
    schema_version: str
    snapshot_revision: int
    server_time: str | None
    data: ControlPlaneSnapshotData


class ResourceConstraints(StrictModel):
    gpu_count: int = Field(ge=1, le=1024)
    # A direct-GPU claim reserves these amounts at *each endpoint selected for
    # the gang*.  Per-endpoint semantics prevent a multi-host request from
    # silently dividing a host requirement across machines.
    cpu_cores: float | None = Field(default=None, gt=0, le=4096)
    memory_mib: int | None = Field(default=None, gt=0, le=16 * 1024 * 1024)
    min_available_cpu_cores: float | None = Field(default=None, ge=0)
    min_available_memory_mib: int | None = Field(default=None, ge=0)
    min_total_vram_mib: int | None = Field(default=None, ge=1)
    min_free_vram_mib: int | None = Field(default=None, ge=0)
    nodes: int = Field(default=1, ge=1, le=1024)
    gpus_per_node: int | None = Field(default=None, ge=1, le=1024)
    same_host: bool = False
    placement: Literal["pack", "spread", "exact"] = "pack"
    endpoint_labels: list[str] = Field(default_factory=list)
    gpu_labels: list[str] = Field(default_factory=list)
    endpoint_ids: list[str] = Field(default_factory=list)
    gpu_ids: list[str] = Field(default_factory=list)
    deny_endpoint_ids: list[str] = Field(default_factory=list)
    deny_gpu_ids: list[str] = Field(default_factory=list)
    server_group_ids: list[str] = Field(default_factory=list)
    allow_conservative_backfill: bool = False

    @field_validator(
        "endpoint_labels",
        "gpu_labels",
        "endpoint_ids",
        "gpu_ids",
        "deny_endpoint_ids",
        "deny_gpu_ids",
        "server_group_ids",
    )
    @classmethod
    def unique_values(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("constraint lists must not contain duplicates")
        if any(not value for value in values):
            raise ValueError("constraint list values must not be empty")
        return values

    @model_validator(mode="after")
    def validate_topology(self) -> ResourceConstraints:
        if self.nodes > 1 and self.gpus_per_node is None:
            raise ValueError("nodes > 1 requires explicit gpus_per_node")
        if self.gpus_per_node is not None and self.gpus_per_node * self.nodes != self.gpu_count:
            raise ValueError("gpu_count must equal nodes * gpus_per_node when gpus_per_node is set")
        if self.same_host and self.nodes != 1:
            raise ValueError("same_host requires nodes=1")
        if self.placement == "exact" and not self.gpu_ids:
            raise ValueError("exact placement requires stable gpu_ids")
        if self.gpu_ids and len(self.gpu_ids) != self.gpu_count:
            raise ValueError("gpu_ids must contain exactly gpu_count values")
        overlap = set(self.gpu_ids).intersection(self.deny_gpu_ids)
        if overlap:
            raise ValueError(f"gpu ids appear in both allow and deny constraints: {sorted(overlap)}")
        return self


def _canonical_project(name: str) -> str:
    """Give every REST writer the same project identity as the MCP client."""
    normalized = project_slug(name)
    if not normalized:
        raise ValueError("choose a valid project name")
    return normalized


ProjectName = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_canonical_project)]


class RequestCreate(StrictModel):
    group_version: Version | None = None
    server_version: Version | None = None
    project_id: ProjectName
    authorized_once: bool = Field(default=False, strict=True)
    task_ref: str = Field(min_length=1, max_length=255)
    purpose: str = Field(min_length=1, max_length=1000)
    duration_seconds: int = Field(default=DEFAULT_LEASE_WINDOW_SECONDS, ge=60, le=60 * 60 * 24 * 30)
    constraints: ResourceConstraints

    @model_validator(mode="after")
    def validate_gpu_count(self) -> RequestCreate:
        if self.constraints.gpu_count == 0:
            raise ValueError("bare-metal requests require gpu_count >= 1")
        return self


class ProjectUpdate(StrictModel):
    action: Literal["set", "clear"]
    project: str = Field(min_length=1, max_length=64)
    expected_revision: int = Field(ge=0, strict=True)
    groups: list[str] = Field(default_factory=list, max_length=256)
    group_versions: dict[str, str] = Field(default_factory=dict)
    max_gpus: int | None = Field(default=None, ge=1, le=100_000, strict=True)
    allow_queue: bool = Field(default=False, strict=True)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def check_scope(self) -> ProjectUpdate:
        if self.action == "clear":
            if self.groups or self.group_versions or self.max_gpus is not None or self.allow_queue or self.expires_at:
                raise ValueError("clear takes no project settings")
            return self
        if not self.groups or self.max_gpus is None:
            raise ValueError("set requires groups and max_gpus")
        if len(set(self.groups)) != len(self.groups) or not all(self.groups):
            raise ValueError("groups must be distinct, non-empty names")
        if self.group_versions and (self.group_versions.keys() != set(self.groups) or not all(self.group_versions.values())):
            raise ValueError("group_versions must cover exactly the selected groups")
        if self.expires_at is not None and self.expires_at.tzinfo is None:
            raise ValueError("expires_at requires a time zone")
        return self


class ServerGroupCreate(StrictModel):
    id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,127}$")
    display_name: GroupName
    workspace_path: str = Field(min_length=1, max_length=2000)
    guide: GuidePatch | None = None
    description: str | None = Field(default=None, max_length=1000)

    @field_validator("workspace_path")
    @classmethod
    def valid_workspace_path(cls, value: str) -> str:
        return absolute_single_line_path(value)

    @field_validator("description")
    @classmethod
    def plain_text_fields(cls, value: str | None) -> str | None:
        plain_text(value)
        return reusable_text(value) if value else None


class ServerGroupUpdate(StrictModel):
    expected_version: Version | None = None
    display_name: GroupName | None = None
    workspace_path: str | None = Field(default=None, min_length=1, max_length=2000)
    guide: GuidePatch | None = None
    description: str | None = Field(default=None, max_length=1000)

    @field_validator("workspace_path")
    @classmethod
    def valid_workspace_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return absolute_single_line_path(value)

    @field_validator("description")
    @classmethod
    def plain_text_fields(cls, value: str | None) -> str | None:
        plain_text(value)
        return reusable_text(value) if value else None

    @model_validator(mode="after")
    def has_update(self) -> ServerGroupUpdate:
        if not self.model_fields_set - {"expected_version"}:
            raise ValueError("server group update must include at least one mutable field")
        if "display_name" in self.model_fields_set and self.display_name is None:
            raise ValueError("display_name cannot be cleared")
        if "guide" in self.model_fields_set and (not self.guide or not self.expected_version):
            raise ValueError("provide a guide patch and the observed expected_version")
        if "workspace_path" in self.model_fields_set and self.workspace_path is None:
            raise ValueError("workspace_path cannot be cleared")
        return self


class EndpointCreate(StrictModel):
    """Immutable endpoint identity plus its initial safe monitoring metadata."""

    guide: GuidePatch | None = None
    group_version: Version | None = None
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,127}$")
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=22, ge=1, le=65535, strict=True)
    ssh_user: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,31}$")
    ssh_alias: str | None = Field(default=None, min_length=1, max_length=120)
    workspace_path: str | None = Field(default=None, min_length=1, max_length=2000)
    workspace_path_override: str | None = Field(default=None, min_length=1, max_length=2000)
    # One default, shared with ``EndpointConfig``. There is only one built-in
    # profile now, so a caller that omits the field cannot pick the wrong one;
    # a value that is not ``linux`` names a locally discovered plugin.
    observation_profile: str = Field(default="linux", min_length=1, max_length=40)
    keepalive_adapter_id: KeepaliveAdapterId | None = None
    keepalive_policy: KeepalivePolicy = "disabled"
    labels: list[str] = Field(default_factory=list)
    server_group_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,127}$")
    expected_gpu_count: int | None = Field(default=None, ge=1, le=1024)
    expected_gpu_total_vram_mib: int | None = Field(default=None, ge=1)
    owner_project_id: str | None = Field(default=None, min_length=1, max_length=64)
    # Kept only for one-project legacy imports.  Endpoint ownership is now one
    # project, rather than a scheduler placement allowlist.
    project_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def parse_destination(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        values = dict(data)
        if "ssh" in values:
            if {"host", "port", "ssh_user"}.intersection(values):
                raise ValueError("provide ssh or host/port/ssh_user, not both")
            values["host"], values["port"], values["ssh_user"] = parse_ssh(values.pop("ssh"))
        if "host" in values:
            values["host"] = normalize_host(values["host"])
            port = values.get("port", 22)
            if "id" not in values and isinstance(port, int):
                values["id"] = server_id(values["host"], port)
        return values

    @field_validator("labels", "project_ids")
    @classmethod
    def unique_values(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)):
            raise ValueError("endpoint lists must not contain duplicates")
        if any(not value for value in values):
            raise ValueError("endpoint list values must not be empty")
        return values

    @field_validator("workspace_path", "workspace_path_override")
    @classmethod
    def valid_workspace_path(cls, value: str | None) -> str | None:
        return optional_absolute_workspace_path(value)

    @field_validator("observation_profile")
    @classmethod
    def known_observation_profile(cls, value: str) -> str:
        from serverpilot.plugins import is_known_observation_profile

        if not is_known_observation_profile(value):
            raise ValueError(f"unknown observation profile: {value}")
        return value

    def stored_workspace_override(self) -> str | None:
        return resolve_stored_workspace_override(
            server_group_id=self.server_group_id,
            workspace_path=self.workspace_path,
            workspace_path_override=self.workspace_path_override,
            fields_set=self.model_fields_set,
            require_ungrouped_path=True,
        )

    @model_validator(mode="after")
    def resolve_owner(self) -> EndpointCreate:
        self.stored_workspace_override()
        if self.owner_project_id and self.project_ids and self.project_ids != [self.owner_project_id]:
            raise ValueError("project_ids may only repeat owner_project_id for legacy imports")
        if self.owner_project_id is None and len(self.project_ids) == 1:
            self.owner_project_id = self.project_ids[0]
        if self.keepalive_policy == "idle_keepalive" and self.keepalive_adapter_id is None:
            raise ValueError("idle_keepalive requires a sealed keepalive adapter")
        return self


class EndpointUpdate(StrictModel):
    """Only mutable endpoint metadata; identity and lifecycle use dedicated operations."""

    guide: GuidePatch | None = None
    group_version: Version | None = None
    expected_version: Version | None = None
    ssh_user: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,31}$")
    ssh_alias: str | None = Field(default=None, min_length=1, max_length=120)
    workspace_path: str | None = Field(default=None, min_length=1, max_length=2000)
    workspace_path_override: str | None = Field(default=None, min_length=1, max_length=2000)
    observation_profile: str | None = Field(default=None, min_length=1, max_length=40)
    keepalive_adapter_id: KeepaliveAdapterId | None = None
    labels: list[str] | None = None
    server_group_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,127}$")
    expected_gpu_count: int | None = Field(default=None, ge=1, le=1024)
    expected_gpu_total_vram_mib: int | None = Field(default=None, ge=1)
    owner_project_id: str | None = Field(default=None, min_length=1, max_length=64)

    @field_validator("labels")
    @classmethod
    def unique_labels(cls, values: list[str] | None) -> list[str] | None:
        if values is not None and (len(values) != len(set(values)) or any(not value for value in values)):
            raise ValueError("endpoint labels must contain unique non-empty values")
        return values

    @field_validator("workspace_path", "workspace_path_override")
    @classmethod
    def valid_workspace_path(cls, value: str | None) -> str | None:
        return optional_absolute_workspace_path(value)

    @field_validator("observation_profile")
    @classmethod
    def known_observation_profile(cls, value: str | None) -> str | None:
        from serverpilot.plugins import is_known_observation_profile

        if value is not None and not is_known_observation_profile(value):
            raise ValueError(f"unknown observation profile: {value}")
        return value

    def workspace_override_specified(self) -> bool:
        return bool({"workspace_path", "workspace_path_override"} & self.model_fields_set)

    def stored_workspace_override(self) -> str | None:
        return resolve_stored_workspace_override(
            server_group_id=self.server_group_id,
            workspace_path=self.workspace_path,
            workspace_path_override=self.workspace_path_override,
            fields_set=self.model_fields_set,
            require_ungrouped_path=False,
        )

    @model_validator(mode="after")
    def has_update(self) -> EndpointUpdate:
        if not self.model_fields_set - {"expected_version", "group_version"}:
            raise ValueError("endpoint update must include at least one mutable field")
        if "guide" in self.model_fields_set and (not self.guide or not self.expected_version):
            raise ValueError("provide a guide patch and the observed expected_version")
        for field in ("ssh_user", "observation_profile", "labels"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be cleared")
        self.stored_workspace_override()
        return self


class EndpointTrust(StrictModel):
    """The exact address and fingerprint shown to the person approving trust."""

    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535, strict=True)
    fingerprint: str = Field(pattern=r"^SHA256:[A-Za-z0-9+/]{43}$")
    confirmation: str = Field(min_length=1, max_length=100)


class EndpointKeepaliveRequest(StrictModel):
    """The endpoint control: on or off, and what held cards are driven to; never a GPU target."""

    enabled: bool
    expected_version: Version | None = None
    target_utilization_pct: int = keepalive_target_field("target_utilization_pct", required=True)
    target_gpu_memory_pct: int = keepalive_target_field("target_gpu_memory_pct", required=True)
    target_cpu_pct: int = keepalive_target_field("target_cpu_pct", required=True)
    target_memory_pct: int = keepalive_target_field("target_memory_pct", required=True)

    @property
    def targets(self) -> KeepaliveTargets:
        return KeepaliveTargets(
            target_utilization_pct=self.target_utilization_pct,
            target_gpu_memory_pct=self.target_gpu_memory_pct,
            target_cpu_pct=self.target_cpu_pct,
            target_memory_pct=self.target_memory_pct,
        )


class CollectorSettingsUpdate(StrictModel):
    interval_seconds: Literal[5, 10, 30]


class TelemetryInput(StrictModel):
    gpu_uuid: str = Field(min_length=1, max_length=160)
    gpu_index: int = Field(ge=0, le=1024)
    cuda_ordinal: int = Field(ge=0, le=1024)
    name: str = Field(min_length=1, max_length=255)
    total_vram_mib: int = Field(ge=1)
    memory_used_mib: int = Field(ge=0)
    memory_free_mib: int = Field(ge=0)
    gpu_utilization_pct: int | None = Field(default=None, ge=0, le=100)
    memory_utilization_pct: int | None = Field(default=None, ge=0, le=100)
    temperature_c: int | None = Field(default=None, ge=-100, le=300)
    power_watts: float | None = Field(default=None, ge=0)
    pstate: str | None = Field(default=None, max_length=32)
    compute_capability: str | None = Field(default=None, max_length=40)
    health: str = Field(default="OK", min_length=1, max_length=32)


class ProcessInput(StrictModel):
    gpu_uuid: str = Field(min_length=1, max_length=160)
    pid: int = Field(ge=1, le=2**31 - 1)
    used_memory_mib: int = Field(ge=0)
    executable: str = Field(min_length=1, max_length=255)
    username: str | None = Field(default=None, max_length=120)
    process_started_at: datetime

    @field_validator("process_started_at")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("process_started_at must include a timezone")
        return value


class DiskTelemetryInput(StrictModel):
    """Observed filesystem capacity for one mount point."""

    mount: str = Field(min_length=1, max_length=512)
    total_mib: int = Field(ge=1)
    available_mib: int = Field(ge=0)

    @model_validator(mode="after")
    def valid_mount_and_bounds(self) -> DiskTelemetryInput:
        if not self.mount.startswith("/"):
            raise ValueError("disk mount must be an absolute path")
        if self.available_mib > self.total_mib:
            raise ValueError("disk available_mib must not exceed total_mib")
        return self


class HostTelemetryInput(StrictModel):
    """Host-wide telemetry captured with the GPU sample for one endpoint."""

    cpu_count: int = Field(ge=1, le=1_048_576)
    load_1m: float = Field(ge=0)
    cpu_total_ticks: int | None = Field(default=None, ge=0)
    cpu_idle_ticks: int | None = Field(default=None, ge=0)
    cpu_usage_usec: int | None = Field(default=None, ge=0)
    cpu_quota_usec: int | None = Field(default=None, ge=0)
    cpu_period_usec: int | None = Field(default=None, ge=1)
    memory_total_mib: int = Field(ge=1)
    memory_available_mib: int = Field(ge=0)
    memory_limit_mib: int | None = Field(default=None, ge=1)
    memory_current_mib: int | None = Field(default=None, ge=0)
    cpu_arch: str | None = Field(default=None, max_length=32)
    shm_total_mib: int | None = Field(default=None, ge=1)
    shm_available_mib: int | None = Field(default=None, ge=0)
    disks: list[DiskTelemetryInput] = Field(default_factory=list, max_length=64)
    gpu_driver_version: str | None = Field(default=None, max_length=40)
    gpu_interconnect: Literal["nvlink", "pcie"] | None = None

    @model_validator(mode="after")
    def available_memory_is_bounded(self) -> HostTelemetryInput:
        if self.memory_available_mib > self.memory_total_mib:
            raise ValueError("memory_available_mib must not exceed memory_total_mib")
        if (
            self.shm_total_mib is not None
            and self.shm_available_mib is not None
            and self.shm_available_mib > self.shm_total_mib
        ):
            raise ValueError("shm_available_mib must not exceed shm_total_mib")
        if (
            self.cpu_total_ticks is not None
            and self.cpu_idle_ticks is not None
            and self.cpu_idle_ticks > self.cpu_total_ticks
        ):
            raise ValueError("cpu_idle_ticks must not exceed cpu_total_ticks")
        return self




class NodeObservation(StrictModel):
    node_id: str = Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    observed_at: datetime
    boot_id: str = Field(min_length=1, max_length=120)
    host: HostTelemetryInput
    gpus: list[TelemetryInput]
    processes: list[ProcessInput] = Field(default_factory=list)
    observation_complete: bool = True
    # ``cpu_only`` is a positive hardware discovery result. ``unknown`` keeps
    # a failed NVIDIA probe fail-closed without overwriting earlier GPU facts.
    gpu_probe_status: Literal["gpu", "cpu_only", "unknown"] = "unknown"

    @field_validator("observed_at")
    @classmethod
    def observed_timezone_required(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("observed_at must include a timezone")
        return value

    @model_validator(mode="after")
    def gpu_identity_is_unique(self) -> NodeObservation:
        gpu_uuids = [gpu.gpu_uuid for gpu in self.gpus]
        if len(gpu_uuids) != len(set(gpu_uuids)):
            raise ValueError("observation gpus must contain unique gpu_uuid values")
        gpu_indexes = [gpu.gpu_index for gpu in self.gpus]
        if len(gpu_indexes) != len(set(gpu_indexes)):
            raise ValueError("observation gpus must contain unique gpu_index values")
        cuda_ordinals = [gpu.cuda_ordinal for gpu in self.gpus]
        if len(cuda_ordinals) != len(set(cuda_ordinals)):
            raise ValueError("observation gpus must contain unique cuda_ordinal values")
        return self




class NodeFailure(StrictModel):
    node_id: str = Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    error_code: str = Field(min_length=1, max_length=64)
    message: str = Field(max_length=500)


class EndpointObservation(StrictModel):
    endpoint_id: str = Field(min_length=1, max_length=128)
    observed_at: datetime
    nodes: list[NodeObservation]
    failures: list[NodeFailure] = Field(default_factory=list)
    scheduler: dict[str, Any] | None = None
    allocations: list[AllocationFact] = Field(default_factory=list, max_length=10000)

    @field_validator("observed_at")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("observed_at must include a timezone")
        return value

    @model_validator(mode="after")
    def unique_nodes(self) -> EndpointObservation:
        ids = [node.node_id for node in self.nodes] + [node.node_id for node in self.failures]
        if len(ids) != len(set(ids)):
            raise ValueError("node identities must be unique within an endpoint observation")
        return self

    @property
    def observation_complete(self) -> bool:
        return not self.failures and all(node.observation_complete for node in self.nodes)

    @property
    def gpus(self) -> list[TelemetryInput]:
        return [gpu for node in self.nodes for gpu in node.gpus]

    @property
    def processes(self) -> list[ProcessInput]:
        return [process for node in self.nodes for process in node.processes]


# ---- task sessions (v2) ----


class SessionOpen(StrictModel):
    session_id: str = Field(min_length=8, max_length=64)
    client: str = Field(min_length=1, max_length=120)
    client_version: str | None = Field(default=None, max_length=64)
    project: ProjectName


class AllocationNeeds(StrictModel):
    group_version: Version | None = None
    server_version: Version | None = None
    project: ProjectName
    duration_seconds: int | None = Field(default=None, ge=60, le=60 * 60 * 24 * 30)
    gpu_count: int = Field(default=1, ge=1, le=1024)
    server_group_id: str | None = None
    server_id: str | None = None
    min_available_cpu_cores: float | None = Field(default=None, ge=0, le=4096)
    min_available_memory_mib: int | None = Field(default=None, ge=0, le=16 * 1024 * 1024)


class ApplyBody(AllocationNeeds):
    task: str = Field(min_length=1, max_length=255)
    authorized_once: bool = Field(default=False, strict=True)


class JobSpec(StrictModel):
    """One command for the queue: run it, unattended, when its cards are free."""

    task: str = Field(min_length=1, max_length=255, description="What this run is, unique among your live tasks")
    command: str = Field(
        min_length=1, max_length=20_000,
        description="Shell command run with bash in cwd; CUDA_VISIBLE_DEVICES and SERVERPILOT_GPU_COUNT are set",
    )
    gpu_count: int = Field(default=1, ge=1, le=1024, description="Cards it needs; with max_gpus, the fewest it runs on")
    max_gpus: int | None = Field(
        default=None, ge=1, le=1024, description="Take up to this many free cards on one server",
    )
    duration_seconds: int | None = Field(
        default=None, ge=60, le=60 * 60 * 24 * 30,
        description="How long it runs; only estimates when the jobs behind it start",
    )
    group_version: Version | None = None
    server_version: Version | None = None
    server_group_id: str | None = Field(default=None, description="The target group from the directory")
    server_id: str | None = Field(default=None, description="One server, only when it must run there (its data or container lives there)")
    cwd: str | None = Field(
        default=None, min_length=1, max_length=4096,
        description="Working directory; the server's own when absent. Logs go to serverpilot-logs/ in it",
    )
    after: list[str] = Field(
        default_factory=list, max_length=50,
        description="Tasks of this project that must succeed first; if one fails, this job is skipped",
    )
    retries: int = Field(default=0, ge=0, le=5, description="Queue it again this many times if it fails")
    job_id: str | None = Field(default=None, min_length=1, max_length=64)
    attempt: int | None = Field(default=None, ge=1)
    version: str | None = Field(default=None, min_length=1, max_length=64)


class JobRef(StrictModel):
    job_id: str = Field(min_length=1, max_length=64)
    attempt: int = Field(ge=1)
    version: str = Field(min_length=1, max_length=64)


class JobsBody(StrictModel):
    project: ProjectName
    jobs: list[JobSpec] = Field(min_length=1, max_length=200)
    replace: bool = False
    authorized_once: bool = False


class JobCancelBody(JobRef):
    project: ProjectName
    task: str = Field(min_length=1, max_length=255)
    action: Literal["cancel_waiting", "stop_running"]


class JobReorderBody(StrictModel):
    project: ProjectName
    jobs: list[JobRef] = Field(min_length=2, max_length=200)


class HeartbeatBody(StrictModel):
    project: ProjectName


class LeaseChange(HeartbeatBody):
    expected_epoch: int = Field(ge=0, strict=True)


class StopBody(LeaseChange):
    expected_process_keys: list[str]


class OperatorReturnBody(StrictModel):
    reason: str
    expected_epoch: int = Field(ge=0, strict=True)
    expected_process_keys: list[str] | None = None


class ResizeBody(LeaseChange):
    group_version: Version | None = None
    server_version: Version | None = None
    gpu_count: int = Field(ge=1, le=1024)
    server_id: str | None = None
    server_group_id: str | None = None


class ReleaseBody(LeaseChange):
    outcome: Literal["completed", "failed", "abandoned", "cancelled"] = "completed"
    gpu_ids: list[str] | None = Field(default=None, min_length=1, max_length=1024)
