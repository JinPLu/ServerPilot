"""Single-owner domain service for inventory, telemetry, leases and audit events."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import math
import random
import re
import secrets
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import ValidationError
from sqlalchemy import Integer, Select, and_, case, cast, delete, func, or_, select, text
from sqlalchemy.orm import Session

from serverpilot import SCHEMA_VERSION, __version__, directory, retention
from serverpilot.agent_identity import project_slug
from serverpilot.config import (
    RESERVED_SYSTEM_ID,
    CollectorSettings,
    EndpointConfig,
    InventoryConfig,
    stale_after_seconds,
)
from serverpilot.database import Database, search_key
from serverpilot.delegation import Ledger, acknowledge, denied, policy_state
from serverpilot.freshness import Freshness, freshness_of
from serverpilot.host_identity import (
    HostKey,
    HostKeyError,
    HostTrust,
    normalize_host,
    parse_ssh,
    split_address,
)
from serverpilot.job_planner import Estimate, QueuedJob
from serverpilot.job_planner import Server as PlannedServer
from serverpilot.job_planner import estimate as estimate_jobs
from serverpilot.job_runner import log_name as job_log_name
from serverpilot.job_runner import parse_progress as parse_job_progress
from serverpilot.keepalive_protocol import KeepaliveTargets
from serverpilot.models import (
    Actor,
    ActorProject,
    AgentSession,
    AuditEvent,
    Endpoint,
    EndpointConnection,
    EndpointDeletion,
    EndpointObservationFact,
    EndpointTelemetryCurrent,
    EndpointTelemetrySnapshot,
    GPUDevice,
    IdempotencyRecord,
    Job,
    KeepaliveCurrent,
    Lease,
    LeaseEndpointCommitment,
    LeaseResource,
    NodeObservationState,
    OperatorReturn,
    ProcessObservation,
    Project,
    ProjectDelegation,
    ProviderState,
    ResourceAllocation,
    Revision,
    RuntimeSetting,
    ServerGroup,
    ServerQueue,
    TelemetryCurrent,
    TelemetrySnapshot,
    WorkloadBinding,
)
from serverpilot.process_stop import Card, StopPlan, StopTarget
from serverpilot.schemas import (
    CollectorSettingsUpdate,
    EndpointCreate,
    EndpointObservation,
    EndpointTrust,
    EndpointUpdate,
    JobRef,
    JobSpec,
    NodeObservation,
    ProjectUpdate,
    RequestCreate,
    ResourceConstraints,
    ServerGroupCreate,
    ServerGroupUpdate,
)
from serverpilot.short_window import ShortWindow
from serverpilot.timeutil import ensure_utc, json_dump, json_load, utcnow

ACTIVE_LEASE_STATES = {"HELD", "ACTIVE", "ORPHANED_BUSY", "CONFLICT"}
SYSTEM_ACTOR_ID = RESERVED_SYSTEM_ID
SYSTEM_PROJECT_ID = RESERVED_SYSTEM_ID
TERMINAL_LEASE_STATES = {"RELEASED", "EXPIRED_EMPTY"}
#: How long a holder may keep idle cards, in reclaim windows.
MAX_KEEP_IDLE_WINDOWS = 3
#: What a holder is told about on its next heartbeat.
LEASE_CHANGE_ACTIONS = (
    "lease.idle_gpu_reclaimed",
    "lease.idle_reclaimed",
    "lease.resized",
    "lease.taken_over",
    "lease.operator_released",
    "lease.reassigned",
)
#: A direct lease has no deadline, so saying how long it runs is optional.
UNDECLARED_DURATION_SECONDS = 60 * 60 * 24 * 30
#: A running queued job's cards are held by the job itself, as ``job:<id>``.
JOB_LEASE_OWNER_PREFIX = "job:"
#: The cards a server's queue may start its next jobs on, held as ``queue:<server>``.
QUEUE_LEASE_OWNER_PREFIX = "queue:"
#: The project those queue leases belong to; no claimant may use it.
QUEUE_PROJECT_ID = "serverpilot-queue"
#: How long an ended job stays in the views.
JOB_RECENT_SECONDS = 60 * 60 * 24
JobHistoryFilter = Literal["all", "succeeded", "failed", "other"]
ETA_SAMPLE_DAYS = 30
ETA_MIN_SAMPLES = 50
RETRY_MIN_SECONDS = 60
RETRY_MAX_SECONDS = 1800
TELEMETRY_HISTORY_INTERVAL_SECONDS = 60
TELEMETRY_RECENT_AVERAGE_WINDOW_SECONDS = 10 * 60
# What the App's server table shows: load over the last half minute, not one
# collection. Agents keep the ten-minute window above; this one is for reading.
SHORT_AVERAGE_WINDOW_SECONDS = 30
FLEET_TREND_WINDOW_SECONDS = retention.TELEMETRY_SECONDS
FLEET_TREND_BUCKET_SECONDS = 30 * 60
SERVER_TREND_WINDOW_SECONDS = 60 * 60
SERVER_TREND_BUCKET_SECONDS = 3 * 60
# `ps lstart` is the kernel's boot time plus the process's age, so a server whose
# clock is adjusted can report a running process a moment earlier or later.
# Preserve the already-observed identity across that small movement; otherwise a
# healthy long-running process can look new and lose its workload attribution.
PROCESS_START_TIME_JITTER_SECONDS = 2
# Below this an outage is a blip, and an idle streak waits it out. Beyond it a
# whole job could have come and gone unseen, so the streak starts over.
IDLE_OUTAGE_RESET_SECONDS = 300
MUTATING_ROLES = {"allocator", "operator", "admin"}
COLLECTOR_INTERVAL_PRESETS = {5, 10, 30}
logger = logging.getLogger(__name__)

COLLECTOR_INTERVAL_SETTING_KEY = "collector_interval_seconds"
REMOTE_COLLECTOR_PROFILES = frozenset({"server-script-v1"})
# Routine coordination is cooperative, not an administrative workflow.
# Endpoint inventory is shared on loopback; owner_project_id is attribution,
# not an endpoint-management permission boundary. Lease/request ownership still
# prevents one actor from changing another actor's active resource contract.
OPERATOR_ROLES = MUTATING_ROLES
ADMIN_ROLES = {"admin"}
CUDA_SELECTOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,159}$")
T = TypeVar("T")


class BrokerError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


@dataclass(frozen=True, slots=True)
class OperatorReturnPlan:
    targets: dict[str, StopPlan]
    skipped: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ActorContext:
    id: str
    role: str
    project_ids: frozenset[str]
    #: The MCP process asking. Absent for the App and CLI.
    session_id: str | None = None
    #: The project that session works in.
    session_project: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    return _as_utc(value).isoformat() if value is not None else None


def _gpu_history_series_label(*, gpu_index: int, gpu_uuid: str, index_count: int) -> str:
    """Keep the usual ``GPU N`` label unless two present cards share an index."""

    label = f"GPU {gpu_index}"
    if index_count > 1:
        return f"{label} ({gpu_uuid})"
    return label


def _external_datetime(value: str | None) -> datetime | None:
    if not value or value in {"Unknown", "N/A", "None"}:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return ensure_utc(parsed)


def resolve_effective_workspace(
    *,
    override: str | None,
    group_workspace: str | None,
) -> str | None:
    """Resolve the remote working directory: endpoint override, then group default."""

    if override:
        return override
    return group_workspace


class BrokerService:
    """The only component allowed to mutate the broker database.

    The service deliberately contains scheduling decisions, derived availability
    and audit writes together so REST, CLI, MCP and GUI cannot drift.
    """

    def __init__(
        self,
        database: Database,
        inventory: InventoryConfig,
    ) -> None:
        self.database = database
        self.inventory = inventory
        # What inventory.yaml says, and what the collector is doing, are two
        # values. `inventory.collector` stays exactly as the file was parsed;
        # this one carries the user's saved knob on top of it and is replaced,
        # never edited, so the file and the running configuration cannot drift.
        self.collector = CollectorSettings.resolved(inventory.collector)
        self._collector_settings_lock = threading.Lock()
        # One worker, created on first use. This is not a throughput
        # compromise: it is the `single_writer` contract this control plane
        # already publishes, kept inside the process instead of being fought
        # out in SQLite's busy handler by whichever threads happen to arrive.
        self._domain_executor: ThreadPoolExecutor | None = None
        self._short_window = ShortWindow(SHORT_AVERAGE_WINDOW_SECONDS)
        self._provider_operation_locks: dict[str, asyncio.Lock] = {}
        self._connection_locks: dict[str, asyncio.Lock] = {}
        self.host_trust = HostTrust()

    # ---- initialization, identity and transaction primitives -----------------

    async def in_domain(self, call: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
        """Run one domain call off the event loop.

        Every domain method is synchronous SQLite. Run on the event loop it
        stops every other request for the length of the transaction, and a
        `BEGIN IMMEDIATE` that has to wait can stop it for the whole busy
        timeout. Coroutines enter the domain through here and nowhere else.
        """

        if self._domain_executor is None:
            self._domain_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="serverpilot-domain"
            )
        return await asyncio.get_running_loop().run_in_executor(
            self._domain_executor, functools.partial(call, *args, **kwargs)
        )

    def shutdown(self) -> None:
        """Release the domain worker; safe to call more than once."""

        executor, self._domain_executor = self._domain_executor, None
        if executor is not None:
            executor.shutdown(wait=True)

    def initialize(self) -> None:
        """Initialize the loopback control-plane state."""
        self.database.migrate()

        def operation(session: Session) -> int | None:
            now = utcnow()
            revision = session.get(Revision, 1)
            if revision is None:
                session.add(Revision(id=1, value=0, updated_at=now))
            saved_interval = self._saved_collector_interval(session)
            # An empty server list after a removal is still a deliberate
            # inventory. Never resurrect deleted groups or undo their renames.
            if revision is None and session.scalar(select(Endpoint.id).limit(1)) is None:
                self._seed_from_inventory(session, now)
            self._ensure_system_identity(session, now)
            self._normalize_legacy_workload_conflicts(
                session,
                now,
                actor_id=SYSTEM_ACTOR_ID,
            )
            self._bump_revision(session, now)
            return saved_interval

        self.collector = CollectorSettings.resolved(
            self.inventory.collector, interval_seconds=self._write(operation)
        )

    def _saved_collector_interval(self, session: Session) -> int | None:
        """The interval the user last saved, or None to keep the file's."""

        setting = session.get(RuntimeSetting, COLLECTOR_INTERVAL_SETTING_KEY)
        if setting is None:
            return None
        try:
            interval_seconds = int(setting.value)
        except ValueError:
            return None
        if interval_seconds not in COLLECTOR_INTERVAL_PRESETS:
            return None
        return interval_seconds

    def collector_interval_seconds(self) -> int:
        return self.collector.interval_seconds

    def collector_settings(self, actor: ActorContext) -> dict[str, Any]:
        self._require_role(actor, {"viewer", "allocator", "operator", "admin"})

        def operation(session: Session) -> dict[str, Any]:
            return self.envelope(
                session,
                {
                    "interval_seconds": self.collector.interval_seconds,
                    "stale_after_seconds": self.collector.stale_after_seconds,
                    "allowed_intervals": sorted(COLLECTOR_INTERVAL_PRESETS),
                },
            )

        return self._read(operation)

    def update_collector_settings(
        self,
        actor: ActorContext,
        settings: CollectorSettingsUpdate,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> tuple[dict[str, Any], bool]:
            existing = self._idempotent(
                session,
                actor=actor,
                action="collector.settings.updated",
                key=idempotency_key,
            )
            if existing is not None:
                return existing, False
            now = utcnow()
            before = {
                "interval_seconds": self.collector.interval_seconds,
                "stale_after_seconds": self.collector.stale_after_seconds,
            }
            setting = session.get(RuntimeSetting, COLLECTOR_INTERVAL_SETTING_KEY)
            if setting is None:
                setting = RuntimeSetting(
                    key=COLLECTOR_INTERVAL_SETTING_KEY,
                    value=str(settings.interval_seconds),
                    updated_at=now,
                )
                session.add(setting)
            else:
                setting.value = str(settings.interval_seconds)
                setting.updated_at = now
            revision = self._bump_revision(session, now)
            after = {
                "interval_seconds": settings.interval_seconds,
                "stale_after_seconds": stale_after_seconds(settings.interval_seconds),
                "allowed_intervals": sorted(COLLECTOR_INTERVAL_PRESETS),
            }
            event = self._audit(
                session,
                actor_id=actor.id,
                action="collector.settings.updated",
                resource_type="runtime_setting",
                resource_id=COLLECTOR_INTERVAL_SETTING_KEY,
                result="success",
                before=before,
                after=after,
                now=now,
            )
            result = {
                "event_id": event.id,
                "snapshot_revision": revision,
                "settings": after,
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="collector.settings.updated",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result, True

        with self._collector_settings_lock:
            result, applied = self._write(operation)
            if applied:
                self.collector = CollectorSettings.resolved(
                    self.inventory.collector, interval_seconds=settings.interval_seconds
                )
            return result

    def _upsert_server_groups(self, session: Session, now: datetime) -> None:
        for configured in self.inventory.server_groups:
            if session.get(ServerGroup, configured.id) is not None:
                continue
            name = directory.single_line(configured.display_name)
            self._require_free_group_name(session, name)
            session.add(
                ServerGroup(
                    id=configured.id,
                    display_name=name,
                    workspace_path=configured.workspace_path,
                    environment_notes=configured.environment_notes,
                    description=configured.description,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()

    def _reject_group_workspace_change_if_keepalive(
        self,
        session: Session,
        group_id: str,
        *,
        fields: list[str],
    ) -> None:
        inheriting = session.scalars(
            select(Endpoint).where(
                Endpoint.server_group_id == group_id,
                Endpoint.workspace_path.is_(None),
            )
        ).all()
        blocked = [
            endpoint.id
            for endpoint in inheriting
            if self._active_keepalive_for_endpoint(session, endpoint.id) is not None
        ]
        if blocked:
            raise BrokerError(
                "keepalive_endpoint_connection_in_use",
                "stop active keepalive on inheriting members before changing the group workspace",
                status_code=409,
                details={"fields": fields, "endpoint_ids": blocked},
            )

    def _seed_from_inventory(self, session: Session, now: datetime) -> None:
        """Fill an empty endpoint table from inventory.yaml, once.

        `initialize` calls this only while no endpoint row exists, so no
        endpoint here can already be in the database and nothing this writes
        can overwrite an edit made in the app. It used to also update existing
        rows, which is how a file left from the first install kept putting back
        workspace paths, group membership and keepalive adapters a user had
        changed; the tombstone check below is what is left of that fight, and
        it still matters because deleting the last endpoint empties the table.
        """

        for configured_project in self.inventory.projects:
            project = session.get(Project, configured_project.id)
            if project is None:
                session.add(
                    Project(
                        id=configured_project.id,
                        display_name=configured_project.display_name,
                        weight=configured_project.weight,
                        quota_gpus=configured_project.quota_gpus,
                        concurrency_limit=configured_project.concurrency_limit,
                        enabled=True,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                project.display_name = configured_project.display_name
                project.weight = configured_project.weight
                project.quota_gpus = configured_project.quota_gpus
                project.concurrency_limit = configured_project.concurrency_limit
                project.updated_at = now

        session.flush()
        tombstoned_ids = set(session.scalars(select(EndpointDeletion.endpoint_id)))
        self._upsert_server_groups(session, now)
        for configured_endpoint in self.inventory.endpoints:
            if configured_endpoint.id in tombstoned_ids:
                continue
            assigned_group_id = configured_endpoint.server_group_id
            if (
                assigned_group_id is not None
                and session.get(ServerGroup, assigned_group_id) is None
            ):
                raise BrokerError(
                    "server_group_not_found",
                    f"endpoint {configured_endpoint.id} references unknown server_group_id",
                    status_code=422,
                )
            self._require_effective_workspace(
                override=configured_endpoint.workspace_path,
                group=session.get(ServerGroup, assigned_group_id)
                if assigned_group_id is not None
                else None,
            )
            session.add(
                Endpoint(
                    id=configured_endpoint.id,
                    host=configured_endpoint.host,
                    port=configured_endpoint.port,
                    ssh_user=configured_endpoint.ssh_user,
                    ssh_alias=configured_endpoint.ssh_alias,
                    workspace_path=configured_endpoint.workspace_path,
                    observation_profile=configured_endpoint.observation_profile,
                    keepalive_adapter_id=configured_endpoint.keepalive_adapter_id,
                    keepalive_policy=configured_endpoint.keepalive_policy,
                    keepalive_target_utilization_pct=configured_endpoint.keepalive_target_utilization_pct,
                    keepalive_target_gpu_memory_pct=configured_endpoint.keepalive_target_gpu_memory_pct,
                    keepalive_target_cpu_pct=configured_endpoint.keepalive_target_cpu_pct,
                    keepalive_target_memory_pct=configured_endpoint.keepalive_target_memory_pct,
                    labels_json=json_dump(configured_endpoint.labels),
                    server_group_id=assigned_group_id,
                    expected_gpu_count=configured_endpoint.expected_gpu_count,
                    expected_gpu_total_vram_mib=configured_endpoint.expected_gpu_total_vram_mib,
                    resource_kind="unknown",
                    owner_project_id=(
                        configured_endpoint.project_ids[0]
                        if configured_endpoint.project_ids
                        else None
                    ),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()

    @staticmethod
    def _ensure_system_identity(session: Session, now: datetime) -> tuple[Actor, Project]:
        """Create the tokenless identity reserved for internal keepalive records."""

        project = session.get(Project, SYSTEM_PROJECT_ID)
        actor = session.get(Actor, SYSTEM_ACTOR_ID)
        if project is not None or actor is not None:
            actor_project_ids = (
                set(
                    session.scalars(
                        select(ActorProject.project_id).where(
                            ActorProject.actor_id == SYSTEM_ACTOR_ID
                        )
                    ).all()
                )
                if actor is not None
                else set()
            )
            foreign_system_membership = session.scalar(
                select(ActorProject.actor_id)
                .where(
                    ActorProject.project_id == SYSTEM_PROJECT_ID,
                    ActorProject.actor_id != SYSTEM_ACTOR_ID,
                )
                .limit(1)
            )
            identity_is_exact = (
                project is not None
                and actor is not None
                and project.display_name == "ServerPilot internal"
                and project.weight == 1
                and project.quota_gpus is None
                and project.concurrency_limit is None
                and project.enabled
                and actor.display_name == "ServerPilot internal"
                and actor.role == "operator"
                and actor.enabled
                and actor_project_ids.issubset({SYSTEM_PROJECT_ID})
                and foreign_system_membership is None
            )
            if not identity_is_exact:
                raise BrokerError(
                    "reserved_system_identity_conflict",
                    "existing data conflicts with the tokenless ServerPilot internal identity",
                    status_code=409,
                )
        if project is None:
            project = Project(
                id=SYSTEM_PROJECT_ID,
                display_name="ServerPilot internal",
                weight=1,
                quota_gpus=None,
                concurrency_limit=None,
                enabled=True,
                created_at=now,
                updated_at=now,
            )
            session.add(project)
        if actor is None:
            actor = Actor(
                id=SYSTEM_ACTOR_ID,
                display_name="ServerPilot internal",
                role="operator",
                enabled=True,
                created_at=now,
                updated_at=now,
            )
            session.add(actor)
        session.flush()
        membership = session.get(
            ActorProject,
            {"actor_id": SYSTEM_ACTOR_ID, "project_id": SYSTEM_PROJECT_ID},
        )
        if membership is None:
            session.add(ActorProject(actor_id=SYSTEM_ACTOR_ID, project_id=SYSTEM_PROJECT_ID))
        return actor, project

    @staticmethod
    def _check_version(entry: directory.DirectoryEntry | None, expected: str | None) -> None:
        if expected is None:
            return
        if entry is None or directory.version(entry) != expected:
            scope = {}
            if isinstance(entry, ServerGroup):
                scope["group"] = entry.display_name
            elif isinstance(entry, Endpoint):
                scope["server"] = entry.id
            raise BrokerError(
                "state_changed", "this entry changed; read its current details before editing",
                status_code=409,
                details={"scope": scope, "version": directory.version(entry) if entry else None},
            )

    @classmethod
    def _check_target_versions(cls, session: Session, request: RequestCreate | JobSpec) -> None:
        if request.group_version is None and request.server_version is None:
            return
        if isinstance(request, RequestCreate):
            groups = request.constraints.server_group_ids
            servers = request.constraints.endpoint_ids
            group_id = groups[0] if len(groups) == 1 else None
            server_id = servers[0] if len(servers) == 1 else None
        else:
            group_id, server_id = request.server_group_id, request.server_id
        if request.group_version is not None:
            cls._check_version(session.get(ServerGroup, group_id) if group_id else None, request.group_version)
        if request.server_version is not None:
            cls._check_version(session.get(Endpoint, server_id) if server_id else None, request.server_version)

    @staticmethod
    def _update_guide(
        entry: directory.DirectoryEntry, patch: directory.GuidePatch | None, actor: ActorContext, now: datetime,
    ) -> bool:
        return directory.merge_guide(entry, patch, actor.session_project or actor.id, now)

    @staticmethod
    def _require_free_group_name(session: Session, name: str, *, except_id: str | None = None) -> None:
        # SQLite NOCASE only folds ASCII. This check runs under BEGIN IMMEDIATE.
        for key, current in session.execute(select(ServerGroup.id, ServerGroup.display_name)):
            if key != except_id and current.casefold() == name.casefold():
                raise BrokerError(
                    "server_group_name_exists", "a group already uses this name", status_code=409,
                    details={"name": current},
                )

    @classmethod
    def _resolve_group_name(cls, session: Session, name: str, expected_version: str | None = None) -> ServerGroup:
        try:
            name = directory.single_line(name)
        except ValueError as exc:
            raise BrokerError("invalid_group_name", "provide one group name", status_code=422) from exc
        group = session.scalar(select(ServerGroup).where(ServerGroup.display_name == name))
        if group is None:
            raise BrokerError(
                "server_group_not_found", "no group has that name", status_code=404,
                details={"groups": list(session.scalars(select(ServerGroup.display_name).order_by(ServerGroup.display_name)))},
            )
        cls._check_version(group, expected_version)
        return group

    @staticmethod
    def _resolve_server(session: Session, server: str) -> Endpoint:
        key = server.strip()
        user = None
        command = key.split(maxsplit=1)[:1] == ["ssh"] and len(key) > 3
        if command or ":" in key:
            try:
                if command:
                    host, port, user = parse_ssh(key)
                else:
                    host, port = split_address(key)
            except ValueError as exc:
                raise BrokerError("invalid_server", str(exc), status_code=422) from exc
            matches = []
            for endpoint in session.scalars(select(Endpoint).where(Endpoint.port == port)):
                try:
                    if normalize_host(endpoint.host) == host:
                        matches.append(endpoint)
                except ValueError:
                    continue
        else:
            matches = list(session.scalars(select(Endpoint).where(or_(Endpoint.id == key, Endpoint.ssh_alias == key))))
        if not matches:
            raise BrokerError("endpoint_not_found", "no registered server matches that address or name", status_code=404)
        if len(matches) != 1:
            raise BrokerError(
                "ambiguous_server", "more than one server matches; specify host:port", status_code=409,
                details={"servers": [item.id for item in matches]},
            )
        endpoint = matches[0]
        if user is not None and endpoint.ssh_user != user:
            raise BrokerError(
                "ssh_user_mismatch", "this address is registered under another SSH account", status_code=409,
                details={"server": endpoint.id, "user": endpoint.ssh_user},
            )
        return endpoint

    def directory(
        self, actor: ActorContext, *, group: str | None = None, server: str | None = None,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        """Resolve names strictly. Include agent facts only for the requested scope."""
        self._require_role(actor, {"viewer", "allocator", "operator", "admin"})
        if (server is not None and group is not None) or (
            server is None and group is None and expected_version is not None
        ):
            raise BrokerError("invalid_scope", "specify exactly one group or server for a detail query", status_code=422)

        def operation(session: Session) -> dict[str, Any]:
            # Resolve the selected entry, parent name and membership against
            # one revision, including when a second window is moving a server.
            session.execute(text("BEGIN"))
            result: dict[str, Any]
            if server is not None:
                endpoint = self._resolve_server(session, server)
                self._check_version(endpoint, expected_version)
                parent = session.get(ServerGroup, endpoint.server_group_id) if endpoint.server_group_id else None
                result = {"endpoint": {
                    **self._endpoint_dict(endpoint, server_groups={parent.id: parent} if parent else {}),
                    **directory.guide_detail(endpoint),
                }}
                if parent:
                    result["server_group"] = {**self._server_group_dict(parent), **directory.guide_detail(parent)}
                return result
            query = select(Endpoint).order_by(Endpoint.id)
            if group is not None:
                parent = self._resolve_group_name(session, group, expected_version)
                result = {"server_group": {**self._server_group_dict(parent), **directory.guide_detail(parent)}}
                query = query.where(Endpoint.server_group_id == parent.id)
            else:
                result = {"server_groups": [
                    {"id": item.id, "display_name": item.display_name, "workspace_path": item.workspace_path,
                     "version": directory.version(item)}
                    for item in self._server_groups_by_id(session).values()
                ]}
            result["endpoints"] = []
            for item in session.scalars(query):
                member = {
                    "id": item.id, "host": item.host, "port": item.port, "ssh_user": item.ssh_user,
                    "ssh_alias": item.ssh_alias, "server_group_id": item.server_group_id,
                    "version": directory.version(item),
                }
                if group is not None:
                    member["has_guide"] = bool(json_load(item.guide_json).get("topics"))
                result["endpoints"].append(member)
            return result

        return self._read(operation)

    @staticmethod
    def _server_groups_by_id(session: Session) -> dict[str, ServerGroup]:
        return {
            group.id: group
            for group in session.scalars(select(ServerGroup).order_by(ServerGroup.id)).all()
        }

    @staticmethod
    def _server_group_dict(group: ServerGroup) -> dict[str, Any]:
        return {
            "id": group.id,
            "display_name": group.display_name,
            "workspace_path": group.workspace_path,
            "version": directory.version(group),
            "description": group.description,
            "created_at": _iso(group.created_at),
            "updated_at": _iso(group.updated_at),
        }

    def _project_server_group(
        self,
        group: ServerGroup,
        *,
        endpoints: list[Endpoint],
        gpu_payloads: list[dict[str, Any]],
        endpoint_payloads: list[dict[str, Any]],
    ) -> dict[str, Any]:
        payload = self._server_group_dict(group)
        members = [endpoint for endpoint in endpoints if endpoint.server_group_id == group.id]
        payload.update(
            self._server_group_allocation_fields(
                members,
                gpu_payloads=gpu_payloads,
                endpoint_payloads=endpoint_payloads,
            )
        )
        return payload

    def _server_group_allocation_fields(
        self,
        members: list[Endpoint],
        *,
        gpu_payloads: list[dict[str, Any]],
        endpoint_payloads: list[dict[str, Any]],
    ) -> dict[str, Any]:
        from serverpilot.adapters import direct_claim_budget_seconds
        from serverpilot.plugins import DIRECT_PROFILE_LIMITS, get_plugin, is_plugin_profile

        delegated_endpoint: Endpoint | None = None
        delegated_plugin = None
        for endpoint in members:
            if not is_plugin_profile(endpoint.observation_profile):
                continue
            plugin = get_plugin(endpoint.observation_profile)
            if plugin is not None and "apply" in plugin.capabilities:
                delegated_endpoint = endpoint
                delegated_plugin = plugin
                break
        if delegated_plugin is not None and delegated_endpoint is not None:
            limits = {
                "max_gpus_per_lease": None,
                "max_lease_seconds": delegated_plugin.limits.get("max_lease_seconds"),
                "lease_ends": delegated_plugin.limits.get("lease_ends"),
                "cpu_cores_per_gpu": None,
                "memory_mib_per_gpu": None,
                "apply_max_seconds": delegated_plugin.limits.get("apply_max_seconds"),
                "queues": delegated_plugin.limits.get("queues", False),
            }
            capacity = next(
                (
                    item.get("scheduler_capacity")
                    for item in endpoint_payloads
                    if item.get("id") == delegated_endpoint.id
                ),
                None,
            )
            largest: int | None = None
            if isinstance(capacity, dict):
                for key in ("max_gpus_per_lease", "cpu_cores_per_gpu", "memory_mib_per_gpu"):
                    if key in capacity:
                        limits[key] = capacity[key]
                largest = capacity.get("largest_free_block")
                if largest is None:
                    free = capacity.get("free_gpu_count")
                    cap = limits.get("max_gpus_per_lease")
                    if isinstance(free, int) and isinstance(cap, int):
                        largest = min(free, cap)
            return {
                "allocation": "delegated",
                "limits": limits,
                "largest_allocatable_block": largest,
            }

        member_ids = {endpoint.id for endpoint in members}
        registered_by_host = Counter(
            gpu["endpoint_id"] for gpu in gpu_payloads
            if gpu["endpoint_id"] in member_ids and gpu.get("present") is not False
        )
        max_registered = max(registered_by_host.values(), default=0)
        max_allocatable = max((
            item["largest_allocatable_block"] for item in endpoint_payloads if item["id"] in member_ids
        ), default=0)
        limits = {
            **dict(DIRECT_PROFILE_LIMITS),
            "max_gpus_per_lease": max_registered,
            "cpu_cores_per_gpu": None,
            "memory_mib_per_gpu": None,
            # A direct claim's cost is one host's stop plus one observation, so
            # the group can publish it instead of leaving the caller to guess.
            "apply_max_seconds": direct_claim_budget_seconds(),
        }
        return {
            "allocation": "direct",
            "limits": limits,
            "largest_allocatable_block": max_allocatable,
        }

    def _endpoint_effective_workspace(
        self,
        session: Session,
        endpoint: Endpoint,
        *,
        groups: Mapping[str, ServerGroup] | None = None,
    ) -> str | None:
        group = None
        if endpoint.server_group_id is not None:
            if groups is not None:
                group = groups.get(endpoint.server_group_id)
            else:
                group = session.get(ServerGroup, endpoint.server_group_id)
        return resolve_effective_workspace(
            override=endpoint.workspace_path,
            group_workspace=group.workspace_path if group is not None else None,
        )

    @staticmethod
    def _require_effective_workspace(
        *,
        override: str | None,
        group: ServerGroup | None,
    ) -> str:
        value = resolve_effective_workspace(
            override=override,
            group_workspace=group.workspace_path if group is not None else None,
        )
        if value is None:
            raise BrokerError(
                "endpoint_workspace_required",
                "endpoint requires workspace_path or a server group default",
                status_code=422,
            )
        return value

    def collector_endpoints(self) -> list[EndpointConfig]:
        """Read current control-plane endpoint inventory for fixed-command collection."""

        def operation(session: Session) -> list[EndpointConfig]:
            values: list[EndpointConfig] = []
            unreadable: list[tuple[str, str]] = []
            endpoints = session.scalars(select(Endpoint).order_by(Endpoint.id)).all()
            groups = self._server_groups_by_id(session)
            for endpoint in endpoints:
                # Per row, not per list. One unreadable row used to raise out of
                # the whole comprehension, and the caller swallowed it, so a
                # single bad endpoint silently stopped every endpoint from being
                # probed at all until they all aged out together.
                try:
                    config = EndpointConfig(
                        id=endpoint.id,
                        host=endpoint.host,
                        port=endpoint.port,
                        ssh_user=endpoint.ssh_user,
                        ssh_alias=endpoint.ssh_alias,
                        workspace_path=self._endpoint_effective_workspace(
                            session, endpoint, groups=groups
                        ),
                        observation_profile=endpoint.observation_profile,
                        keepalive_adapter_id=endpoint.keepalive_adapter_id,
                        keepalive_policy=endpoint.keepalive_policy,
                        keepalive_target_utilization_pct=endpoint.keepalive_target_utilization_pct,
                        keepalive_target_gpu_memory_pct=endpoint.keepalive_target_gpu_memory_pct,
                        keepalive_target_cpu_pct=endpoint.keepalive_target_cpu_pct,
                        keepalive_target_memory_pct=endpoint.keepalive_target_memory_pct,
                        labels=json_load(endpoint.labels_json),
                        server_group_id=endpoint.server_group_id,
                        expected_gpu_count=endpoint.expected_gpu_count,
                        expected_gpu_total_vram_mib=endpoint.expected_gpu_total_vram_mib,
                        project_ids=[],
                    )
                except ValidationError as exc:
                    unreadable.append((endpoint.id, str(exc)))
                    continue
                config._record_version = directory.version(endpoint)
                values.append(config)
            for endpoint_id, detail in unreadable:
                logger.warning(
                    "endpoint row cannot be read as a config: %s",
                    detail.replace("\n", " ")[:300],
                    extra={"endpoint_id": endpoint_id},
                )
            return values

        return self._read(operation)

    def collector_endpoint(self, endpoint_id: str, *, expected_version: str | None = None) -> EndpointConfig:
        """Return one sealed endpoint configuration for targeted verification.

        A stop verification must remain possible after an endpoint is paused,
        so this single-endpoint path does not apply the regular collector filter.
        """

        def operation(session: Session) -> EndpointConfig:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError(
                    "endpoint_not_collectable", "endpoint does not exist", status_code=404
                )
            self._check_version(endpoint, expected_version)
            config = EndpointConfig(
                id=endpoint.id,
                host=endpoint.host,
                port=endpoint.port,
                ssh_user=endpoint.ssh_user,
                ssh_alias=endpoint.ssh_alias,
                workspace_path=self._endpoint_effective_workspace(session, endpoint),
                observation_profile=endpoint.observation_profile,
                keepalive_adapter_id=endpoint.keepalive_adapter_id,
                keepalive_policy=endpoint.keepalive_policy,
                keepalive_target_utilization_pct=endpoint.keepalive_target_utilization_pct,
                keepalive_target_gpu_memory_pct=endpoint.keepalive_target_gpu_memory_pct,
                keepalive_target_cpu_pct=endpoint.keepalive_target_cpu_pct,
                keepalive_target_memory_pct=endpoint.keepalive_target_memory_pct,
                labels=json_load(endpoint.labels_json),
                server_group_id=endpoint.server_group_id,
                expected_gpu_count=endpoint.expected_gpu_count,
                expected_gpu_total_vram_mib=endpoint.expected_gpu_total_vram_mib,
                project_ids=[],
            )
            config._record_version = directory.version(endpoint)
            return config

        return self._read(operation)

    def endpoint_reachability(self, endpoint_id: str) -> dict[str, Any]:
        """Report whether this endpoint has ever been observed, and what failed.

        Registering a host and reaching one are different events, and until
        now only the first had an answer. A registration whose SSH never
        succeeds -- an unknown host key, a withdrawn port, the wrong profile --
        was accepted, reported as created, and then sat as a red row nobody
        was told about. This is the second event, read from what collection
        already records.
        """

        def operation(session: Session) -> dict[str, Any]:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            state = session.scalar(
                select(ProviderState).where(
                    ProviderState.provider == "raw-ssh",
                    ProviderState.endpoint_id == endpoint_id,
                )
            )
            freshness = self._freshness(state, utcnow())
            gpu_count = (
                session.scalar(
                    select(func.count())
                    .select_from(GPUDevice)
                    .where(
                        GPUDevice.endpoint_id == endpoint_id,
                        GPUDevice.present.is_(True),
                    )
                )
                or 0
            )
            return {
                "observed": freshness.observed,
                "observed_at": _iso(freshness.observed_at),
                "fresh": freshness.fresh,
                "gpu_count": gpu_count,
                "resource_kind": endpoint.resource_kind,
                "error": freshness.error_detail,
                "error_code": freshness.error_code,
            }

        return self._read(operation)

    def _write(self, operation: Callable[[Session], T]) -> T:
        """Execute one serialized SQLite write."""

        from serverpilot.plugins import one_discovery

        with one_discovery(), self.database.session() as session:
            try:
                session.execute(text("BEGIN IMMEDIATE"))
                result = operation(session)
                session.commit()
                return result
            except Exception:
                session.rollback()
                raise

    def _read(self, operation: Callable[[Session], T]) -> T:
        from serverpilot.plugins import one_discovery

        with one_discovery(), self.database.session() as session:
            return operation(session)

    @staticmethod
    def _bump_revision(session: Session, now: datetime) -> int:
        revision = session.get(Revision, 1)
        if revision is None:
            revision = Revision(id=1, value=0, updated_at=now)
            session.add(revision)
            session.flush()
        revision.value += 1
        revision.updated_at = now
        return revision.value

    @staticmethod
    def _revision(session: Session) -> int:
        revision = session.get(Revision, 1)
        return revision.value if revision is not None else 0

    def local_actor(self, actor_id: str, *, register: bool = True) -> ActorContext:
        """Resolve a cooperative loopback label, never an administrator.

        The label is intentionally not a credential.  It records ownership so
        one local actor cannot mutate another actor's lease, request, or Slurm
        job.  Existing inventory projects are visible as cooperative project
        memberships; authenticated actors retain their explicit memberships.
        """

        normalized = actor_id.strip()
        if normalized == SYSTEM_ACTOR_ID:
            raise BrokerError(
                "reserved_system_identity",
                "the ServerPilot internal identity cannot be used as a local actor",
                status_code=403,
            )
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{1,127}", normalized):
            raise BrokerError(
                "invalid_actor_name",
                "actor name must start with a letter and contain 2-128 letters, numbers, '.', '_' or '-'",
                status_code=422,
            )

        def resolve(session: Session) -> ActorContext | None:
            stored_actor = session.get(Actor, normalized)
            if stored_actor is None and register:
                return None
            project_ids = frozenset(session.scalars(select(Project.id)).all())
            return ActorContext(id=normalized, role="allocator", project_ids=project_ids)

        existing = self._read(resolve)
        if existing is not None:
            return existing

        def create(session: Session) -> ActorContext:
            stored_actor = session.get(Actor, normalized)
            if stored_actor is None:
                now = utcnow()
                stored_actor = Actor(
                    id=normalized,
                    display_name=normalized,
                    role="allocator",
                    enabled=True,
                    created_at=now,
                    updated_at=now,
                )
                session.add(stored_actor)
                session.flush()
            project_ids = frozenset(session.scalars(select(Project.id)).all())
            return ActorContext(id=normalized, role="allocator", project_ids=project_ids)

        return self._write(create)

    @staticmethod
    def _require_role(actor: ActorContext, allowed: set[str]) -> None:
        if actor.role not in allowed:
            raise BrokerError(
                "forbidden_role",
                f"role {actor.role} is not allowed for this operation",
                status_code=403,
            )

    @staticmethod
    def _can_manage_lease(actor: ActorContext, lease: Lease) -> bool:
        # Sessions of one project are one person's agents on one piece of work:
        # a coordinator and the sessions it starts, or a restart of either.
        # Separating them only made them take leases from each other.
        if lease.owner_session_id is not None and actor.session_id is not None:
            return (
                lease.owner_session_id == actor.session_id
                or lease.project_id == actor.session_project
            )
        return lease.actor_id == actor.id

    @staticmethod
    def _reject_generic_keepalive_mutation(lease: Lease) -> None:
        if lease.kind == "keepalive":
            raise BrokerError(
                "keepalive_requires_dedicated_operation",
                "internal keepalive ownership can only be changed by the dedicated keepalive operation",
                status_code=409,
            )

    @staticmethod
    def _active_keepalive_for_endpoint(session: Session, endpoint_id: str) -> str | None:
        return session.scalar(
            select(Lease.id)
            .join(LeaseResource, LeaseResource.lease_id == Lease.id)
            .join(GPUDevice, GPUDevice.id == LeaseResource.gpu_id)
            .where(
                Lease.kind == "keepalive",
                Lease.state.in_(ACTIVE_LEASE_STATES),
                LeaseResource.active.is_(True),
                GPUDevice.endpoint_id == endpoint_id,
            )
            .limit(1)
        )

    def _freshness(self, state: ProviderState | None, now: datetime) -> Freshness:
        """The one reachability value, built from one provider-state row."""

        return freshness_of(
            observed_at=_as_utc(state.last_success_at) if state is not None else None,
            attempted_at=_as_utc(state.last_attempt_at) if state is not None else None,
            error_code=state.last_error_code if state is not None else None,
            error_detail=state.last_error if state is not None else None,
            now=now,
            stale_after_seconds=self.collector.stale_after_seconds,
        )

    def _endpoint_freshness(
        self, session: Session, endpoint_id: str, now: datetime
    ) -> Freshness:
        state = session.scalar(
            select(ProviderState).where(
                ProviderState.provider == "raw-ssh",
                ProviderState.endpoint_id == endpoint_id,
            )
        )
        return self._freshness(state, now)

    def _endpoint_is_unreachable(self, session: Session, endpoint_id: str, now: datetime) -> bool:
        """True when ServerPilot can no longer learn anything about this host.

        Every recovery path here asks the machine itself for proof, which is
        right for as long as the machine answers. When it stops -- a container
        destroyed from outside, a forwarded port withdrawn -- the same demand
        becomes a deadlock: the cards cannot be proved free, so the lease
        cannot be released, so the endpoint cannot be deleted, and the ledger
        goes on holding cards ServerPilot can neither hand out nor let go.

        Holding them protects nothing. ServerPilot never stops a workload, and
        it certainly cannot stop one it cannot reach; a stale ledger row keeps
        nobody off the card either. The only thing left to protect is the
        operator's ability to say what they already know. So the ledger can be
        settled, and the audit records that this is what happened rather than
        claiming the cards were observed empty.
        """

        return self._endpoint_freshness(session, endpoint_id, now).unreachable

    @staticmethod
    def _endpoint_active_lease_kinds(session: Session, endpoint_id: str) -> set[str]:
        """The kinds of live lease that hold this endpoint: ``workload`` and/or ``keepalive``.

        A keepalive hold is not on the tasks page, so the refusal to delete
        has to name it apart from a task, or a person is sent to return
        something they cannot find.
        """

        kinds = set(session.scalars(
            select(Lease.kind)
            .join(LeaseResource, LeaseResource.lease_id == Lease.id)
            .join(GPUDevice, GPUDevice.id == LeaseResource.gpu_id)
            .where(
                GPUDevice.endpoint_id == endpoint_id,
                Lease.state.in_(ACTIVE_LEASE_STATES),
                LeaseResource.active.is_(True),
            )
            .distinct()
        ).all())
        kinds.update(session.scalars(
            select(Lease.kind)
            .join(LeaseEndpointCommitment, LeaseEndpointCommitment.lease_id == Lease.id)
            .where(
                LeaseEndpointCommitment.endpoint_id == endpoint_id,
                Lease.state.in_(ACTIVE_LEASE_STATES),
            )
            .distinct()
        ).all())
        if session.scalar(select(ResourceAllocation.id).where(
            ResourceAllocation.endpoint_id == endpoint_id,
            ResourceAllocation.provider_id != "builtin",
            ResourceAllocation.state.in_(["applying", "unconfirmed", "active", "release_pending"]),
        ).limit(1)) is not None:
            kinds.add("workload")
        return kinds

    def _settle_leases_for_deleted_endpoint(
        self,
        session: Session,
        endpoint_id: str,
        actor: ActorContext,
        *,
        now: datetime,
    ) -> list[str]:
        """Close every live lease on a server being deleted while unreachable."""

        leases = (
            session.scalars(
                select(Lease)
                .join(LeaseResource, LeaseResource.lease_id == Lease.id)
                .join(GPUDevice, GPUDevice.id == LeaseResource.gpu_id)
                .where(
                    Lease.state.in_(ACTIVE_LEASE_STATES),
                    LeaseResource.active.is_(True),
                    GPUDevice.endpoint_id == endpoint_id,
                )
            )
            .unique()
            .all()
        )
        settled: list[str] = []
        for lease in leases:
            self._require_available_lease(lease)
            before = self._lease_dict(session, lease)
            reason = "server deleted while unreachable"
            active = session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease.id,
                    LeaseResource.active.is_(True),
                )
            ).all()
            on_server = [
                resource
                for resource in active
                if session.get(GPUDevice, resource.gpu_id).endpoint_id == endpoint_id
            ]
            self._settle_cards(lease, on_server, reason=reason, released_by=actor.id, now=now)
            if len(on_server) == len(active):
                lease.state = "RELEASED"
                lease.released_at = now
                lease.release_reason = reason
            self._audit(
                session,
                actor_id=actor.id,
                action="lease.released",
                resource_type="lease",
                resource_id=lease.id,
                result="success",
                before=before,
                after=self._lease_dict(session, lease),
                summary={"reason": lease.release_reason, "endpoint_id": endpoint_id},
                now=now,
            )
            settled.append(lease.id)
        settled_jobs = False
        for job in session.scalars(select(Job).where(
            Job.ended_at.is_(None),
            or_(
                Job.endpoint_id == endpoint_id,
                Job.pinned_endpoint_id == endpoint_id,
                Job.moving_to == endpoint_id,
            ),
        )).all():
            reason = "its server was deleted while unreachable"
            if job.endpoint_id != endpoint_id:
                if job.moving_to == endpoint_id:
                    job.moving_to = ""
                    settled_jobs = True
                if job.endpoint_id is None and job.pinned_endpoint_id == endpoint_id:
                    if job.pending_edit_json:
                        self._finish_edits(session, job.project_id, abort=True)
                    job.state = "failed"
                    job.ended_at = now
                    job.end_reason = reason
                    job.moving_to = None
                    settled_jobs = True
                    self._audit(
                        session,
                        actor_id=actor.id,
                        action="job.failed",
                        resource_type="job",
                        resource_id=job.id,
                        result="success",
                        summary={"reason": reason, "endpoint_id": endpoint_id, "attempt": job.attempts},
                        now=now,
                    )
                continue
            job.moving_to = None
            if job.pending_edit_json:
                self._finish_edits(session, job.project_id, abort=True)
            if job.state == "stopping":
                if job.started_at is not None:
                    job.attempts += 1
                job.state = "cancelled"
                job.ended_at = now
                job.end_reason = reason
                action = "job.cancelled"
            elif job.state == "queued":
                job.state = "lost" if job.delivered_hash is not None else "failed"
                job.ended_at = now
                job.end_reason = reason
                action = f"job.{job.state}"
            elif job.state in ("starting", "running"):
                job.attempts += 1
                if job.attempts <= job.retries and job.pinned_endpoint_id != endpoint_id:
                    job.state = "queued"
                    job.end_reason = f"attempt {job.attempts}: {reason}; queued again"[:500]
                    job.lease_id = job.endpoint_id = job.gpu_count = job.delivered_hash = None
                    job.pid = job.boot_id = job.start_ticks = job.started_at = None
                    job.reported_progress = job.reported_progress_text = None
                    action = "job.retried"
                else:
                    job.state = "lost"
                    job.ended_at = now
                    job.end_reason = reason
                    action = "job.lost"
            else:
                continue
            settled_jobs = True
            self._audit(
                session,
                actor_id=actor.id,
                action=action,
                resource_type="job",
                resource_id=job.id,
                result="success",
                summary={"reason": reason, "endpoint_id": endpoint_id, "attempt": job.attempts},
                now=now,
            )
        if settled or settled_jobs:
            session.flush()
        return settled

    @staticmethod
    def _purge_endpoint_restrict_history(
        session: Session, endpoint_id: str, *, now: datetime
    ) -> None:
        gpu_ids = list(
            session.scalars(select(GPUDevice.id).where(GPUDevice.endpoint_id == endpoint_id))
        )
        session.execute(
            delete(LeaseEndpointCommitment).where(
                LeaseEndpointCommitment.endpoint_id == endpoint_id
            )
        )
        session.execute(delete(ServerQueue).where(ServerQueue.endpoint_id == endpoint_id))
        if gpu_ids:
            session.execute(delete(LeaseResource).where(LeaseResource.gpu_id.in_(gpu_ids)))
        session.flush()

    @staticmethod
    def _can_manage_endpoint(actor: ActorContext, _endpoint: Endpoint) -> bool:
        # Endpoint inventory is a shared loopback control-plane resource.  The
        # actor label records who made the change for audit, but endpoint
        # lifecycle operations are intentionally not project-permission gated.
        return actor.role in MUTATING_ROLES

    @classmethod
    def _require_endpoint_manager(cls, actor: ActorContext, endpoint: Endpoint) -> None:
        if not cls._can_manage_endpoint(actor, endpoint):
            raise BrokerError(
                "endpoint_forbidden",
                "this actor cannot manage server inventory",
                status_code=403,
            )

    # ---- audit, idempotency and serialisation ---------------------------------

    def _audit(
        self,
        session: Session,
        *,
        actor_id: str | None,
        action: str,
        resource_type: str,
        resource_id: str,
        result: str,
        before: Any = None,
        after: Any = None,
        summary: dict[str, Any] | None = None,
        now: datetime,
    ) -> AuditEvent:
        event = AuditEvent(
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            result=result,
            before_json=json_dump(before) if before is not None else None,
            after_json=json_dump(after) if after is not None else None,
            summary_json=json_dump(summary or {}),
            created_at=now,
        )
        session.add(event)
        session.flush()
        return event

    def _idempotent(
        self,
        session: Session,
        *,
        actor: ActorContext,
        action: str,
        key: str,
    ) -> dict[str, Any] | None:
        if not key or len(key) > 255:
            raise BrokerError(
                "idempotency_key_required",
                "a non-empty Idempotency-Key of at most 255 characters is required",
                status_code=422,
            )
        prior = session.scalar(
            select(IdempotencyRecord).where(
                IdempotencyRecord.actor_id == actor.id,
                IdempotencyRecord.action == action,
                IdempotencyRecord.key == key,
            )
        )
        return (
            self._with_committed_revision(json_load(prior.response_json))
            if prior is not None
            else None
        )

    @staticmethod
    def _with_committed_revision(response: dict[str, Any]) -> dict[str, Any]:
        revision = response.get("snapshot_revision")
        if revision is not None:
            response.setdefault("committed", {"snapshot_revision": revision})
        return response

    def _remember_idempotency(
        self,
        session: Session,
        *,
        actor: ActorContext,
        action: str,
        key: str,
        response: dict[str, Any],
        now: datetime,
    ) -> None:
        self._with_committed_revision(response)
        session.add(
            IdempotencyRecord(
                actor_id=actor.id,
                action=action,
                key=key,
                response_json=json_dump(response),
                created_at=now,
            )
        )

    @staticmethod
    def _observation_fact(
        session: Session, endpoint_id: str, *, now: datetime
    ) -> EndpointObservationFact:
        fact = session.get(EndpointObservationFact, endpoint_id)
        if fact is None:
            fact = EndpointObservationFact(endpoint_id=endpoint_id, updated_at=now)
            session.add(fact)
        fact.updated_at = now
        return fact

    @staticmethod
    def _forget_observation_fact_if_empty(
        session: Session, fact: EndpointObservationFact
    ) -> None:
        if fact.plugin_capacity_json is None and fact.collector_version is None:
            session.delete(fact)

    def _persist_collector_implementation_version(
        self,
        session: Session,
        endpoint_id: str,
        version: str | None,
        *,
        now: datetime,
    ) -> None:
        if version is None:
            fact = session.get(EndpointObservationFact, endpoint_id)
            if fact is None:
                return
            fact.collector_version = None
            fact.updated_at = now
            self._forget_observation_fact_if_empty(session, fact)
            return
        self._observation_fact(session, endpoint_id, now=now).collector_version = version

    @staticmethod
    def _encode_plugin_capacity(capacity: Mapping[str, Any]) -> str:
        payload: dict[str, Any] = {}
        for key in (
            "free_gpu_count",
            "gpu_name",
            "largest_free_block",
            "vram_mib",
            "max_gpus_per_lease",
            "cpu_cores_per_gpu",
            "memory_mib_per_gpu",
            "note",
            "nodes", "observed_at",
        ):
            if key in capacity:
                payload[key] = capacity[key]
        return json_dump(payload)

    @staticmethod
    def _decode_plugin_capacity(value: str | None) -> dict[str, Any] | None:
        if not value:
            return None
        if value.startswith("{"):
            try:
                payload = json_load(value)
            except ValueError:
                return None
            if not isinstance(payload, dict):
                return None
            return BrokerService._validated_plugin_capacity(payload)
        if "|" not in value:
            return None
        count_text, name = value.split("|", 1)
        try:
            count = int(count_text)
        except ValueError:
            return None
        if count < 0 or not name:
            return None
        return {"free_gpu_count": count, "gpu_name": name}

    @staticmethod
    def _validated_plugin_capacity(payload: Mapping[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "free_gpu_count",
            "gpu_name",
            "largest_free_block",
            "vram_mib",
            "max_gpus_per_lease",
            "cpu_cores_per_gpu",
            "memory_mib_per_gpu",
            "note",
            "nodes", "observed_at",
        }
        if set(payload) - allowed:
            return None
        count = payload.get("free_gpu_count")
        name = payload.get("gpu_name")
        if type(count) is not int or isinstance(count, bool) or count < 0:
            return None
        if not isinstance(name, str) or not name:
            return None
        result: dict[str, Any] = {"free_gpu_count": count, "gpu_name": name}
        if "observed_at" in payload:
            try:
                if _external_datetime(payload["observed_at"]) is None:
                    return None
            except (ValueError, TypeError, AttributeError):
                return None
            result["observed_at"] = payload["observed_at"]
        if "largest_free_block" in payload:
            largest = payload["largest_free_block"]
            if (
                type(largest) is not int
                or isinstance(largest, bool)
                or largest < 0
                or largest > count
            ):
                return None
            result["largest_free_block"] = largest
        for key, minimum in (
            ("vram_mib", 1),
            ("max_gpus_per_lease", 1),
            ("cpu_cores_per_gpu", 1),
            ("memory_mib_per_gpu", 1),
        ):
            if key not in payload:
                continue
            value = payload[key]
            if type(value) is not int or isinstance(value, bool) or value < minimum:
                return None
            result[key] = value
        if "note" in payload:
            note = payload["note"]
            if not isinstance(note, str) or not note:
                return None
            result["note"] = note
        if "nodes" in payload:
            from serverpilot.schemas import scheduler_nodes

            try:
                result["nodes"] = scheduler_nodes(payload["nodes"])
            except ValueError:
                return None
        return result

    def _persist_plugin_capacity(
        self,
        session: Session,
        endpoint: Endpoint,
        capacity: Mapping[str, Any] | None,
        *,
        now: datetime,
    ) -> None:
        if capacity is None:
            return
        self._observation_fact(session, endpoint.id, now=now).plugin_capacity_json = (
            self._encode_plugin_capacity(capacity)
        )

    def _connection_dict(self, session: Session, endpoint: Endpoint) -> dict[str, Any]:
        from serverpilot.plugins import get_plugin

        plugin = get_plugin(endpoint.observation_profile)
        supported = plugin is not None and "connect" in plugin.capabilities
        record = session.get(EndpointConnection, endpoint.id)
        if record is None:
            return {"supported": supported, "enabled": False, "state": "unmanaged",
                    "error_code": None, "message": None, "last_attempt_at": None}
        return {"supported": supported, "enabled": record.desired, "state": record.state,
                "error_code": record.error_code, "message": record.message,
                "last_attempt_at": _iso(record.last_attempt_at), "connected_at": _iso(record.connected_at)}

    async def set_connection(self, actor: ActorContext, endpoint_id: str, *, enabled: bool) -> dict[str, Any]:
        from serverpilot.plugins import get_plugin

        self._require_role(actor, OPERATOR_ROLES)
        endpoint = await self.in_domain(self.collector_endpoint, endpoint_id)
        plugin = await asyncio.to_thread(get_plugin, endpoint.observation_profile)
        if plugin is None or "connect" not in plugin.capabilities:
            raise BrokerError("connection_management_unavailable", "this provider does not manage connections", status_code=409)
        async with self._connection_locks.setdefault(endpoint_id, asyncio.Lock()):
            def intent(session: Session) -> None:
                now = utcnow()
                record = session.get(EndpointConnection, endpoint_id)
                if record is None:
                    record = EndpointConnection(endpoint_id=endpoint_id, updated_at=now)
                    session.add(record)
                record.desired = enabled
                record.state = "connecting" if enabled else "disconnecting"
                record.error_code = None
                record.message = None
                record.updated_at = now
                self._bump_revision(session, now)
                self._audit(session, actor_id=actor.id, action="connection.intent", resource_type="endpoint",
                            resource_id=endpoint_id, result="success", summary={"enabled": enabled}, now=now)
            await self.in_domain(self._write, intent)
            await self._run_connection(endpoint_id, plugin.plugin_id, enabled)
        return await self.in_domain(self.connection_status, actor, endpoint_id)

    def connection_status(self, actor: ActorContext, endpoint_id: str) -> dict[str, Any]:
        def operation(session: Session) -> dict[str, Any]:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "no such server", status_code=404)
            return self.envelope(session, self._connection_dict(session, endpoint))
        return self._read(operation)

    async def _run_connection(self, endpoint_id: str, plugin_id: str, enabled: bool) -> None:
        from serverpilot.plugins import PluginError, set_plugin_connection

        def started(session: Session) -> None:
            record = session.get(EndpointConnection, endpoint_id)
            record.last_attempt_at = utcnow()
            record.updated_at = record.last_attempt_at
        await self.in_domain(self._write, started)
        try:
            fact = await asyncio.to_thread(set_plugin_connection, plugin_id, enabled=enabled)
        except PluginError:
            # Arbitrary authentication transcripts are never copied into control-plane logs.
            fact = {"state": "action_required", "error_code": "connection_failed",
                    "message": "连接操作失败；自动恢复已停止，请检查插件配置后重新连接。"}
        def finished(session: Session) -> None:
            record = session.get(EndpointConnection, endpoint_id)
            now = utcnow()
            record.state = fact["state"]
            record.error_code = fact["error_code"]
            record.message = fact["message"]
            record.updated_at = now
            if record.state == "connected":
                record.connected_at = now
            self._bump_revision(session, now)
            self._audit(session, actor_id=SYSTEM_ACTOR_ID, action="connection.result", resource_type="endpoint",
                        resource_id=endpoint_id, result="success" if record.state in {"connected", "disconnected"} else "failure",
                        summary={"state": record.state, "error_code": record.error_code}, now=now)
        await self.in_domain(self._write, finished)

    async def maintain_connections(self) -> None:
        """The sole owner of automatic session restoration after explicit opt-in."""
        def due(session: Session) -> list[tuple[str, str]]:
            rows = []
            for record in session.scalars(select(EndpointConnection).where(EndpointConnection.desired.is_(True))).all():
                if record.state == "action_required":
                    continue
                endpoint = session.get(Endpoint, record.endpoint_id)
                failure = session.scalar(select(ProviderState).where(
                    ProviderState.endpoint_id == endpoint.id, ProviderState.provider == "raw-ssh"
                ))
                recover = record.state in {"connecting", "recovering", "network_unavailable"}
                if record.state == "connected" and failure and failure.last_error_code == "session_missing":
                    attempted = _as_utc(failure.last_attempt_at)
                    connected = _as_utc(record.connected_at)
                    recover = attempted is not None and (connected is None or attempted > connected)
                if recover:
                    rows.append((endpoint.id, endpoint.observation_profile))
            return rows
        async def restore(endpoint_id: str, profile: str) -> None:
            lock = self._connection_locks.setdefault(endpoint_id, asyncio.Lock())
            if lock.locked():
                return
            async with lock:
                await self._run_connection(endpoint_id, profile, True)
        await asyncio.gather(*(restore(*item) for item in await self.in_domain(self._read, due)))

    def _external_allocations(self, session: Session, endpoint_id: str) -> list[dict[str, Any]]:
        record = session.get(EndpointObservationFact, endpoint_id)
        if record is None:
            return []
        owned = set(session.scalars(select(ResourceAllocation.allocation_ref).where(
            ResourceAllocation.endpoint_id == endpoint_id
        )).all())
        return [item for item in json_load(record.provider_allocations_json)
                if item["allocation_ref"] not in owned]

    def _allocations(self, session: Session, lease_id: str) -> list[ResourceAllocation]:
        return list(session.scalars(select(ResourceAllocation).where(
            ResourceAllocation.lease_id == lease_id
        ).order_by(ResourceAllocation.endpoint_id)).all())

    def _allocation_dict(self, allocation: ResourceAllocation, now: datetime) -> dict[str, Any]:
        confirmed = _as_utc(allocation.confirmed_at)
        workload_at = _as_utc(allocation.workload_observed_at)
        window = stale_after_seconds(self.collector.interval_seconds)
        return {
            "id": allocation.id, "lease_id": allocation.lease_id,
            "endpoint_id": allocation.endpoint_id, "provider_id": allocation.provider_id,
            "allocation_ref": allocation.allocation_ref, "state": allocation.state,
            "name": allocation.name, "owner": allocation.owner,
            "accounting": json_load(allocation.accounting_json) if allocation.accounting_json else None,
            "release_granularity": allocation.release_granularity,
            "locations": json_load(allocation.locations_json),
            "entry": json_load(allocation.entry_json) if allocation.entry_json else None,
            "requested_duration_seconds": allocation.requested_duration_seconds,
            "expires_at": _iso(allocation.expires_at), "confirmed_at": _iso(confirmed),
            "fresh": confirmed is not None and 0 <= (now - confirmed).total_seconds() <= window,
            "workload_observed_at": _iso(workload_at),
            "workload_fresh": workload_at is not None and 0 <= (now - workload_at).total_seconds() <= window,
            "last_error": allocation.last_error,
        }

    def _allocation_idle(self, allocation: ResourceAllocation, now: datetime) -> bool:
        fact = self._allocation_dict(allocation, now)
        expected = json_load(allocation.request_json)["constraints"].get("gpu_count", 1)
        locations = fact["locations"]
        return (allocation.state == "active" and fact["fresh"] and fact["workload_fresh"]
                and sum(location["gpu_count"] for location in locations) == expected
                and all(len(location["devices"]) == location["gpu_count"]
                        and location.get("running_process_count") == 0
                        and all(device.get("running_process_count") == 0 for device in location["devices"])
                        for location in locations))

    def _record_allocation_fact(self, allocation: ResourceAllocation, fact: dict[str, Any], now: datetime) -> None:
        observed = _external_datetime(fact["observed_at"])
        previous = _as_utc(allocation.confirmed_at)
        if observed is None or observed > now + timedelta(seconds=5) or (previous and observed < previous):
            return
        allocation.name = fact.get("name")
        allocation.owner = fact.get("owner")
        allocation.accounting_json = json_dump(fact["accounting"]) if fact.get("accounting") else None
        allocation.allocation_ref = fact["allocation_ref"]
        # A live remote observation does not cancel the user's pending release.
        if allocation.state != "release_pending" or fact["state"] in {"released", "expired", "failed"}:
            allocation.state = "unconfirmed" if fact["state"] == "unknown" else fact["state"]
        if fact["locations"] or not json_load(allocation.locations_json):
            allocation.locations_json = json_dump(fact["locations"])
        if fact["entry"] is not None:
            allocation.entry_json = json_dump(fact["entry"])
        allocation.expires_at = _external_datetime(fact["expires_at"])
        allocation.confirmed_at = observed
        allocation.workload_observed_at = _external_datetime(fact["workload_observed_at"])
        allocation.updated_at = now
        if allocation.state != "release_pending":
            allocation.last_error = None

    def _ingest_allocations(self, session: Session, endpoint: Endpoint, observation: EndpointObservation, now: datetime) -> None:
        facts = [item.model_dump(mode="json") for item in observation.allocations]
        nodes = {node.node_id: node for node in observation.nodes if node.observation_complete}
        capacities = {node["name"]: node["total_gpus"] for node in (observation.scheduler or {}).get("nodes", [])}
        for fact in facts:
            complete = bool(fact["locations"]) and fact["state"] == "active"
            for location in fact["locations"]:
                node = nodes.get(location["node"])
                # A whole-node GPU allocation identifies its device set without guessing GRES indices.
                declared = {device["gpu_uuid"]: device for device in location["devices"]}
                node_devices = {gpu.gpu_uuid: gpu for gpu in node.gpus} if node else {}
                if not declared and node and len(node.gpus) == location["gpu_count"] and capacities.get(location["node"]) == location["gpu_count"]:
                    declared = {uuid: {} for uuid in node_devices}
                mapped = node is not None and len(declared) == location["gpu_count"] and declared.keys() <= node_devices.keys()
                location["devices"] = []
                location["running_process_count"] = None
                if not mapped or fact["state"] != "active":
                    location["devices"] = [{**device, "gpu_utilization_pct": None, "memory_used_mib": None,
                                             "running_process_count": None} for device in declared.values() if device]
                    complete = False
                    continue
                for uuid in declared:
                    gpu = node_devices[uuid]
                    pids = {process.pid for process in node.processes if process.gpu_uuid == gpu.gpu_uuid}
                    location["devices"].append({"gpu_uuid": gpu.gpu_uuid, "physical_index": gpu.gpu_index,
                        "device_selector": declared[uuid].get("device_selector"), "name": gpu.name, "total_vram_mib": gpu.total_vram_mib,
                        "memory_used_mib": gpu.memory_used_mib, "gpu_utilization_pct": gpu.gpu_utilization_pct,
                        "running_process_count": len(pids)})
                location["running_process_count"] = len({process.pid for process in node.processes if process.gpu_uuid in declared})
            fact["workload_observed_at"] = _iso(min(nodes[location["node"]].observed_at for location in fact["locations"])) if complete else None
        self._observation_fact(session, endpoint.id, now=now).provider_allocations_json = json_dump(facts)
        references = {item["allocation_ref"]: item for item in facts}
        requests = {item["request_id"]: item for item in facts if item["request_id"]}
        for allocation in session.scalars(select(ResourceAllocation).where(
            ResourceAllocation.endpoint_id == endpoint.id,
            ResourceAllocation.provider_id != "builtin",
        )).all():
            fact = references.get(allocation.allocation_ref) or requests.get(allocation.id)
            if fact is None:
                # An absent row is not evidence of job completion (query can be partial).
                allocation.idle_since = None
                continue
            self._record_allocation_fact(allocation, fact, now)
            if allocation.state in {"released", "expired", "failed"} and allocation.lease_id:
                lease = session.get(Lease, allocation.lease_id)
                if lease and lease.state in ACTIVE_LEASE_STATES:
                    self._finish_provider_lease(session, lease, now, f"provider confirmed {allocation.state}")

    def _finish_provider_lease(self, session: Session, lease: Lease, now: datetime, reason: str) -> None:
        lease.state = "RELEASED"
        lease.released_at = now
        lease.release_reason = reason
        for resource in session.scalars(select(LeaseResource).where(
            LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
        )).all():
            resource.active = False
            resource.released_at = now

    async def claim_provider(
        self, actor: ActorContext, request_data: RequestCreate, *,
        idempotency_key: str | None, persistent_lease: bool,
    ) -> dict[str, Any] | None:
        """Apply outside the writer, with durable intent before any remote side effect."""
        from serverpilot.plugins import PluginError, apply_plugin, get_plugin

        self._require_role(actor, MUTATING_ROLES)
        constraints = request_data.constraints
        endpoints = await self.in_domain(self.collector_endpoints)
        selected = [endpoint for endpoint in endpoints if (
            (constraints.endpoint_ids == [endpoint.id]) or
            (not constraints.endpoint_ids and len(constraints.server_group_ids) == 1
             and endpoint.server_group_id == constraints.server_group_ids[0])
        ) and endpoint.id not in constraints.deny_endpoint_ids
          and set(constraints.endpoint_labels).issubset(endpoint.labels)]
        candidates = []
        for endpoint in selected:
            plugin = await asyncio.to_thread(get_plugin, endpoint.observation_profile)
            if plugin and "apply" in plugin.capabilities:
                candidates.append((endpoint, plugin))
        if not candidates:
            return None
        if len(candidates) != 1:
            raise BrokerError("provider_selection_ambiguous", "this group has more than one allocation provider, so none can be chosen", status_code=409)
        endpoint, plugin = candidates[0]
        if request_data.duration_seconds == UNDECLARED_DURATION_SECONDS:
            # A cluster ends the job at this limit, so nothing can stand in for it.
            raise BrokerError("duration_required", "cluster jobs need duration_seconds; the job ends when it runs out", status_code=422)
        maximum = plugin.limits["max_lease_seconds"]
        if maximum is not None and request_data.duration_seconds > maximum:
            raise BrokerError("duration_exceeds_provider_limit", "duration_seconds exceeds the provider's hard limit", status_code=422,
                              details={"max_lease_seconds": maximum})
        async with self._provider_operation_locks.setdefault(endpoint.id, asyncio.Lock()):
            def prepare(session: Session) -> tuple[dict[str, Any] | None, str, bool]:
                if idempotency_key:
                    previous = self._idempotent(session, actor=actor, action="request.create", key=idempotency_key)
                    if previous is not None:
                        return previous, "", False
                self._check_target_versions(session, request_data)
                now = utcnow()
                project = self._ensure_claim_project(session, request_data.project_id, now)
                if not project.enabled:
                    raise BrokerError("project_disabled", "project is disabled", status_code=409)
                key = idempotency_key or f"task:{request_data.project_id}:{request_data.task_ref}"
                existing = session.scalar(select(ResourceAllocation).where(
                    ResourceAllocation.actor_id == actor.id,
                    ResourceAllocation.request_key == key,
                    ResourceAllocation.endpoint_id == endpoint.id,
                ))
                if existing is None:
                    for candidate in session.scalars(select(ResourceAllocation).where(
                        ResourceAllocation.actor_id == actor.id,
                        ResourceAllocation.endpoint_id == endpoint.id,
                        ResourceAllocation.state.in_(["applying", "unconfirmed", "active", "release_pending"]),
                    )).all():
                        requested = json_load(candidate.request_json)
                        if (requested.get("project_id"), requested.get("task_ref")) == (request_data.project_id, request_data.task_ref):
                            existing = candidate
                            break
                if (existing and not idempotency_key
                        and existing.state in {"failed", "released", "expired"}):
                    # A task is stable across attempts; a confirmed terminal
                    # allocation must not permanently reserve its task key.
                    # Explicit transport idempotency keys still replay the old result.
                    existing.request_key = f"ended:{existing.id}"
                    session.flush()
                    existing = None
                if existing:
                    if json_load(existing.request_json) != request_data.model_dump(mode="json"):
                        raise BrokerError("idempotency_conflict", "this idempotency key was already used for a different request", status_code=409)
                    if existing.lease_id:
                        lease = session.get(Lease, existing.lease_id)
                        return {"lease": self._lease_dict(session, lease), "snapshot_revision": self._revision(session)}, "", False
                    if existing.state in {"failed", "released", "expired"}:
                        raise BrokerError("allocation_attempt_ended", "this request has ended; use a new idempotency key", status_code=409)
                    return None, existing.id, False
                self._check_project_request(session, request_data, now)
                gpu_usage, lease_usage = self._project_usage(session)
                blocked = self._project_can_allocate(session, project, constraints, gpu_usage, lease_usage)
                if blocked:
                    raise BrokerError("no_capacity", blocked, status_code=409)
                allocation = ResourceAllocation(
                    id=secrets.token_hex(16), endpoint_id=endpoint.id, provider_id=plugin.plugin_id,
                    actor_id=actor.id, request_key=key, request_json=json_dump(request_data.model_dump(mode="json")),
                    state="applying", release_granularity=plugin.release_granularity,
                    requested_duration_seconds=request_data.duration_seconds, created_at=now, updated_at=now,
                )
                session.add(allocation)
                self._bump_revision(session, now)
                return None, allocation.id, True
            previous, allocation_id, first_attempt = await self.in_domain(self._write, prepare)
            if previous is not None:
                return previous
            if not first_attempt:
                # Look up the original remote outcome through the read-only verb.
                from serverpilot.collector import parse_server_script_snapshot
                from serverpilot.plugins import observe_plugin
                try:
                    raw = await asyncio.to_thread(observe_plugin, plugin.plugin_id)
                    observed = parse_server_script_snapshot(raw, endpoint_id=endpoint.id, observed_at=utcnow())
                    await self.in_domain(self.ingest_observation, observed)
                except (PluginError, ValueError) as exc:
                    raise BrokerError("allocation_unconfirmed", "the earlier request's outcome is unconfirmed, so it was not sent again", status_code=409,
                                      details={"allocation_id": allocation_id}) from exc
                def recovered(session: Session) -> dict[str, Any] | None:
                    allocation = session.get(ResourceAllocation, allocation_id)
                    if allocation and allocation.state == "active" and allocation.entry_json:
                        return self._allocation_dict(allocation, utcnow())
                    return None
                fact = await self.in_domain(self._read, recovered)
                if fact is None:
                    raise BrokerError("allocation_unconfirmed", "the earlier request's outcome is unconfirmed, so it was not sent again", status_code=409,
                                      details={"allocation_id": allocation_id})
            else:
                try:
                    fact = await asyncio.to_thread(
                        apply_plugin, plugin.plugin_id, gpu_count=constraints.gpu_count,
                        task_ref=request_data.task_ref, duration_seconds=request_data.duration_seconds,
                        request_id=allocation_id, requirements=constraints.model_dump(mode="json"),
                    )
                except PluginError as exc:
                    error_text = str(exc)[:1500]
                    rejected = exc.no_capacity or exc.code == "invalid_request"
                    def failed(session: Session) -> None:
                        allocation = session.get(ResourceAllocation, allocation_id)
                        allocation.state = "failed" if rejected else "unconfirmed"
                        allocation.last_error = error_text
                        allocation.updated_at = utcnow()
                        self._bump_revision(session, allocation.updated_at)
                    await self.in_domain(self._write, failed)
                    raise BrokerError("no_capacity" if exc.no_capacity else "invalid_request" if rejected else "allocation_unconfirmed", str(exc),
                                      status_code=409, details={"allocation_id": allocation_id}) from exc
                def remember(session: Session) -> None:
                    self._record_allocation_fact(session.get(ResourceAllocation, allocation_id), fact, utcnow())
                    self._bump_revision(session, utcnow())
                await self.in_domain(self._write, remember)
            def finish(session: Session) -> dict[str, Any]:
                allocation = session.get(ResourceAllocation, allocation_id)
                now = utcnow()
                revision = self._bump_revision(session, now)
                lease = Lease(
                    id=secrets.token_hex(16), actor_id=actor.id, project_id=request_data.project_id,
                    kind="workload", task_ref=request_data.task_ref, purpose=request_data.purpose,
                    constraints_json=json_dump(constraints.model_dump(mode="json")),
                    duration_seconds=request_data.duration_seconds, state="HELD", issued_at=now,
                    expires_at=allocation.expires_at, last_heartbeat_at=now, issued_revision=revision,
                    owner_session_id=actor.session_id,
                )
                session.add(lease)
                session.flush()
                allocation.lease_id = lease.id
                session.flush()
                event = self._audit(session, actor_id=actor.id, action="lease.issued", resource_type="lease",
                                    resource_id=lease.id, result="success", after=self._lease_dict(session, lease),
                                    summary={"allocation_id": allocation.id}, now=now)
                result = {"event_id": event.id, "snapshot_revision": revision, "lease": self._lease_dict(session, lease),
                          "authority": "The allocation exists; run inside it as its entry describes. ServerPilot does not start your job."}
                if idempotency_key:
                    self._remember_idempotency(session, actor=actor, action="request.create", key=idempotency_key,
                                               response=result, now=now)
                return result
            return await self.in_domain(self._write, finish)

    @staticmethod
    def _lease_constraints(lease: Lease) -> ResourceConstraints:
        return ResourceConstraints.model_validate(json_load(lease.constraints_json))

    def _plugin_allocation_payload(self, session: Session, lease: Lease) -> dict[str, str] | None:
        allocation = session.scalar(select(ResourceAllocation).where(
            ResourceAllocation.lease_id == lease.id, ResourceAllocation.provider_id != "builtin",
        ))
        if allocation is None or allocation.allocation_ref is None:
            return None
        return {"id": allocation.id, "plugin_id": allocation.provider_id,
                "allocation_ref": allocation.allocation_ref}

    def _release_plugin_allocations(self, allocations: list[dict[str, str]]) -> None:
        from serverpilot.plugins import PluginError, release_plugin

        for allocation in {item["id"]: item for item in allocations}.values():
            error = None
            try:
                release_plugin(allocation["plugin_id"], allocation_ref=allocation["allocation_ref"])
            except PluginError as exc:
                error = str(exc)
            def finish(session: Session, allocation=allocation, error=error) -> None:
                record = session.get(ResourceAllocation, allocation["id"])
                if record is None:
                    return
                now = utcnow()
                record.updated_at = now
                record.last_error = error
                record.state = "release_pending" if error else "released"
                if not error:
                    record.confirmed_at = now
                    lease = session.get(Lease, record.lease_id) if record.lease_id else None
                    if lease and lease.state in ACTIVE_LEASE_STATES:
                        self._finish_provider_lease(session, lease, now, "provider release confirmed")
                self._bump_revision(session, now)
                self._audit(session, actor_id=SYSTEM_ACTOR_ID, action="allocation.release",
                            resource_type="allocation", resource_id=record.id,
                            result="failure" if error else "success",
                            summary={"state": record.state, "error": error}, now=now)
            self._write(finish)

    @staticmethod
    def _endpoint_dict(
        endpoint: Endpoint,
        *,
        scheduler_capacity: dict[str, Any] | None = None,
        server_groups: Mapping[str, ServerGroup] | None = None,
    ) -> dict[str, Any]:
        group = None
        if endpoint.server_group_id is not None and server_groups is not None:
            group = server_groups.get(endpoint.server_group_id)
        effective = resolve_effective_workspace(
            override=endpoint.workspace_path,
            group_workspace=group.workspace_path if group is not None else None,
        )
        return {
            "id": endpoint.id,
            "version": directory.version(endpoint),
            "host": endpoint.host,
            "port": endpoint.port,
            "ssh_user": endpoint.ssh_user,
            "ssh_alias": endpoint.ssh_alias,
            "workspace_path": effective,
            "workspace_path_override": endpoint.workspace_path,
            "server_group_id": endpoint.server_group_id,
            "server_group_name": group.display_name if group else None,
            "observation_profile": endpoint.observation_profile,
            "keepalive_adapter_id": endpoint.keepalive_adapter_id,
            "keepalive_policy": endpoint.keepalive_policy,
            "keepalive_target_utilization_pct": endpoint.keepalive_target_utilization_pct,
            "keepalive_target_gpu_memory_pct": endpoint.keepalive_target_gpu_memory_pct,
            "keepalive_target_cpu_pct": endpoint.keepalive_target_cpu_pct,
            "keepalive_target_memory_pct": endpoint.keepalive_target_memory_pct,
            "labels": json_load(endpoint.labels_json),
            "expected_gpu_count": endpoint.expected_gpu_count,
            "expected_gpu_total_vram_mib": endpoint.expected_gpu_total_vram_mib,
            "resource_kind": endpoint.resource_kind,
            "scheduler_capacity": scheduler_capacity,
            "owner_project_id": endpoint.owner_project_id,
            "created_at": _iso(endpoint.created_at),
            "updated_at": _iso(endpoint.updated_at),
        }

    def _project_endpoint(
        self,
        session: Session,
        endpoint: Endpoint,
        *,
        scheduler_capacity: dict[str, Any] | None = None,
        server_groups: Mapping[str, ServerGroup] | None = None,
    ) -> dict[str, Any]:
        groups = server_groups if server_groups is not None else self._server_groups_by_id(session)
        return self._endpoint_dict(
            endpoint,
            scheduler_capacity=scheduler_capacity,
            server_groups=groups,
        )

    def _sync_direct_allocations(self, session: Session, lease: Lease, gpus: list[GPUDevice], now: datetime) -> None:
        existing = {item.endpoint_id: item for item in self._allocations(session, lease.id)
                    if item.provider_id == "builtin"}
        endpoint_ids = {gpu.endpoint_id for gpu in gpus}
        for endpoint_id in endpoint_ids | set(existing):
            endpoint = session.get(Endpoint, endpoint_id)
            devices = [gpu for gpu in gpus if gpu.endpoint_id == endpoint_id]
            allocation = existing.get(endpoint_id)
            if allocation is None:
                allocation = ResourceAllocation(
                    id=secrets.token_hex(16), lease_id=lease.id, endpoint_id=endpoint_id,
                    provider_id="builtin", actor_id=lease.actor_id, request_key=lease.id,
                    allocation_ref=lease.id, release_granularity="device",
                    requested_duration_seconds=lease.duration_seconds, created_at=now, updated_at=now,
                    request_json=json_dump({"project_id": lease.project_id, "task_ref": lease.task_ref,
                                            "duration_seconds": lease.duration_seconds,
                                            "constraints": json_load(lease.constraints_json)}),
                )
                session.add(allocation)
            allocation.state = "active" if devices else "released"
            allocation.updated_at = now
            allocation.confirmed_at = now
            allocation.expires_at = lease.expires_at
            allocation.locations_json = json_dump([{"node": endpoint.host, "gpu_count": len(devices), "devices": [
                {"gpu_uuid": gpu.gpu_uuid, "physical_index": gpu.gpu_index,
                 "device_selector": str(gpu.cuda_ordinal) if gpu.cuda_ordinal is not None else None,
                 "name": gpu.name, "total_vram_mib": gpu.total_vram_mib} for gpu in devices
            ]}]) if devices else "[]"
            allocation.entry_json = json_dump({"kind": "ssh", "host": endpoint.host, "port": endpoint.port,
                "user": endpoint.ssh_user, "workspace_path": self._endpoint_effective_workspace(session, endpoint),
                "argv": [], "verified": True,
                "instructions": "SSH to the host, enter the working directory, and set CUDA_DEVICE_ORDER and CUDA_VISIBLE_DEVICES as allocated."})
        session.flush()

    def _lease_dict(
        self,
        session: Session,
        lease: Lease,
        *,
        resources: list[LeaseResource] | None = None,
        bindings: list[WorkloadBinding] | None = None,
    ) -> dict[str, Any]:
        if resources is None:
            resources = session.scalars(
                select(LeaseResource)
                .where(LeaseResource.lease_id == lease.id)
                .order_by(LeaseResource.gpu_id)
            ).all()
        if bindings is None:
            bindings = session.scalars(
                select(WorkloadBinding).where(WorkloadBinding.lease_id == lease.id)
            ).all()
        active_resources = [resource for resource in resources if resource.active]
        gpu_by_id = (
            {
                gpu.id: gpu
                for gpu in session.scalars(
                    select(GPUDevice).where(
                        GPUDevice.id.in_([resource.gpu_id for resource in active_resources])
                    )
                ).all()
            }
            if active_resources
            else {}
        )
        endpoints = (
            {
                endpoint.id: endpoint
                for endpoint in session.scalars(
                    select(Endpoint).where(
                        Endpoint.id.in_({gpu.endpoint_id for gpu in gpu_by_id.values()})
                    )
                ).all()
            }
            if gpu_by_id
            else {}
        )
        commitments = {
            commitment.endpoint_id: commitment
            for commitment in session.scalars(
                select(LeaseEndpointCommitment).where(LeaseEndpointCommitment.lease_id == lease.id)
            ).all()
        }
        by_endpoint: dict[str, list[GPUDevice]] = defaultdict(list)
        absent_gpu_ids: list[str] = []
        absent_endpoint_ids: set[str] = set()
        for resource in active_resources:
            gpu = gpu_by_id.get(resource.gpu_id)
            if gpu is not None:
                if gpu.present:
                    by_endpoint[gpu.endpoint_id].append(gpu)
                else:
                    absent_gpu_ids.append(gpu.id)
                    absent_endpoint_ids.add(gpu.endpoint_id)
        executable_resources: list[dict[str, Any]] = []
        now = utcnow()
        direct_ids = [
            endpoint_id for endpoint_id in by_endpoint if endpoint_id not in absent_endpoint_ids
        ]
        host_telemetry_by_id = (
            {
                item.endpoint_id: item
                for item in session.scalars(
                    select(EndpointTelemetryCurrent).where(
                        EndpointTelemetryCurrent.endpoint_id.in_(direct_ids),
                        EndpointTelemetryCurrent.node_id == "self",
                    )
                ).all()
            }
            if direct_ids
            else {}
        )
        provider_states_by_id = (
            {
                item.endpoint_id: item
                for item in session.scalars(
                    select(ProviderState).where(
                        ProviderState.endpoint_id.in_(direct_ids),
                        ProviderState.provider == "raw-ssh",
                    )
                ).all()
                if item.endpoint_id is not None
            }
            if direct_ids
            else {}
        )
        for endpoint_id, gpus in sorted(by_endpoint.items()):
            # A missing card makes its own server's selector unsafe, not
            # another server's.
            if endpoint_id in absent_endpoint_ids:
                continue
            endpoint = endpoints.get(endpoint_id)
            if endpoint is None:
                continue
            gpus.sort(
                key=lambda item: (
                    item.cuda_ordinal if item.cuda_ordinal is not None else 1025,
                    item.gpu_index,
                )
            )
            if any(gpu.cuda_ordinal is None for gpu in gpus):
                continue
            selectors = [str(gpu.cuda_ordinal) for gpu in gpus]
            # Admission rejects unsafe selectors, but never emit an unvalidated
            # value should historical telemetry predate that invariant.
            if not all(CUDA_SELECTOR_RE.fullmatch(selector) for selector in selectors):
                continue
            commitment = commitments.get(endpoint_id)
            workspace_path = self._endpoint_effective_workspace(session, endpoint)
            host_sample = host_telemetry_by_id.get(endpoint_id)
            host_capacity: dict[str, Any] = {}
            if host_sample is not None:
                freshness = self._freshness(provider_states_by_id.get(endpoint_id), now)
                observed_at = _as_utc(host_sample.observed_at)
                host_fresh = bool(
                    freshness.status == "ONLINE"
                    and observed_at is not None
                    and (now - observed_at).total_seconds() <= self.collector.stale_after_seconds
                )
                host_capacity = self._host_capacity_view(
                    self._host_capacity(host_sample),
                    fresh=host_fresh,
                    telemetry=self._host_telemetry_dict(host_sample, workspace_path=workspace_path),
                )
            resource_entry: dict[str, Any] = {
                "endpoint": {
                    "id": endpoint.id,
                    "host": endpoint.host,
                    "port": endpoint.port,
                    "ssh_user": endpoint.ssh_user,
                    "workspace_path": workspace_path,
                },
                "gpus": [
                    {
                        "id": gpu.id,
                        "gpu_uuid": gpu.gpu_uuid,
                        "gpu_index": gpu.gpu_index,
                        "cuda_ordinal": gpu.cuda_ordinal,
                        "name": gpu.name,
                        "total_vram_mib": gpu.total_vram_mib,
                        **(
                            {"compute_capability": gpu.compute_capability}
                            if gpu.compute_capability
                            else {}
                        ),
                    }
                    for gpu in gpus
                ],
                "cuda_visible_devices": ",".join(selectors),
                "cuda_device_order": "PCI_BUS_ID",
                "commitment": {
                    "cpu_cores": commitment.cpu_cores if commitment else 0.0,
                    "memory_mib": commitment.memory_mib if commitment else 0,
                },
            }
            if host_capacity:
                resource_entry["host_capacity"] = host_capacity
            executable_resources.append(resource_entry)
        allocations = [self._allocation_dict(item, utcnow()) for item in self._allocations(session, lease.id)]
        for allocation in allocations:
            if allocation["provider_id"] == "builtin":
                allocation["state"] = "released" if lease.state in TERMINAL_LEASE_STATES else "active"
                endpoint_id = allocation["endpoint_id"]
                endpoint = session.get(Endpoint, endpoint_id)
                held = [gpu for gpu in gpu_by_id.values() if gpu.endpoint_id == endpoint_id]
                if not held:
                    allocation["state"] = "released"
                allocation["locations"] = [{"node": endpoint.host, "gpu_count": len(held), "devices": [
                    {"gpu_uuid": gpu.gpu_uuid, "physical_index": gpu.gpu_index,
                     "device_selector": str(gpu.cuda_ordinal) if gpu.cuda_ordinal is not None else None,
                     "name": gpu.name, "total_vram_mib": gpu.total_vram_mib} for gpu in held
                ]}] if endpoint and held else []
                allocation["expires_at"] = _iso(lease.expires_at)
                provider_state = session.scalar(select(ProviderState).where(
                    ProviderState.endpoint_id == endpoint_id, ProviderState.provider == "raw-ssh"))
                freshness = self._freshness(provider_state, utcnow())
                allocation["fresh"] = freshness.fresh
                allocation["confirmed_at"] = _iso(freshness.observed_at)
                continue
            entry = allocation["entry"]
            executable_resources.append({
                "endpoint": {"id": allocation["endpoint_id"],
                             "host": entry["host"] if entry else None,
                             "port": entry["port"] if entry else None,
                             "ssh_user": entry["user"] if entry else None,
                             "workspace_path": entry["workspace_path"] if entry else None},
                "allocation_id": allocation["id"], "entry": entry,
                "locations": allocation["locations"], "gpus": [],
            })
        return {
            "id": lease.id,
            "allocations": allocations,
            "return_pending": lease.pending_return is not None,
            "actor_id": lease.actor_id,
            "project_id": lease.project_id,
            "kind": lease.kind,
            "state": lease.state,
            "gpu_ids": [resource.gpu_id for resource in active_resources],
            "absent_gpu_ids": absent_gpu_ids,
            "resources": [] if lease.pending_return else executable_resources,
            "issued_at": _iso(lease.issued_at),
            "resource_epoch": lease.resource_epoch,
            "owner_session_id": lease.owner_session_id,
            "expires_at": _iso(lease.expires_at),
            "last_heartbeat_at": _iso(lease.last_heartbeat_at),
            "activated_at": _iso(lease.activated_at),
            "released_at": _iso(lease.released_at),
            "release_reason": lease.release_reason,
            "issued_revision": lease.issued_revision,
            "task_ref": lease.task_ref,
            "purpose": lease.purpose,
            "constraints": json_load(lease.constraints_json),
            "duration_seconds": lease.duration_seconds,
            "duration_declared": lease.duration_seconds != UNDECLARED_DURATION_SECONDS,
            "workloads": (
                []
                if lease.kind == "keepalive"
                else [
                    {"run_id": binding.run_id, "process_keys": json_load(binding.process_keys_json)}
                    for binding in bindings
                ]
            ),
        }

    # ---- read models and derived GPU state ------------------------------------

    def _latest_telemetry(
        self, session: Session, gpu_id: str
    ) -> TelemetryCurrent | TelemetrySnapshot | None:
        current = session.get(TelemetryCurrent, gpu_id)
        if current is not None:
            return current
        return session.scalar(
            select(TelemetrySnapshot)
            .where(TelemetrySnapshot.gpu_id == gpu_id)
            .order_by(TelemetrySnapshot.observed_at.desc(), TelemetrySnapshot.id.desc())
            .limit(1)
        )

    @staticmethod
    def _telemetry_dict(
        telemetry: TelemetryCurrent | TelemetrySnapshot | None,
    ) -> dict[str, Any] | None:
        if telemetry is None:
            return None
        return {
            "observed_at": _iso(telemetry.observed_at),
            "collected_at": _iso(telemetry.collected_at),
            "memory_used_mib": telemetry.memory_used_mib,
            "memory_free_mib": telemetry.memory_free_mib,
            "gpu_utilization_pct": telemetry.gpu_utilization_pct,
            "memory_utilization_pct": telemetry.memory_utilization_pct,
            "temperature_c": telemetry.temperature_c,
            "power_watts": telemetry.power_watts,
            "pstate": telemetry.pstate,
            "health": telemetry.health,
            "provider": telemetry.provider,
        }

    @staticmethod
    def _recent_telemetry_average(
        gpu: GPUDevice,
        samples: list[TelemetryCurrent | TelemetrySnapshot],
    ) -> dict[str, Any] | None:
        """Summarize the recent observed history for one GPU.

        The current sample is included only when it is newer than the last
        persisted history point, matching :meth:`endpoint_history` and
        avoiding a duplicate observation in the rolling average.
        """

        if not samples:
            return None

        def average(name: str) -> float | None:
            values = [getattr(sample, name) for sample in samples]
            present = [float(value) for value in values if value is not None]
            return round(sum(present) / len(present), 2) if present else None

        memory_used_mib = average("memory_used_mib")
        return {
            "window_seconds": TELEMETRY_RECENT_AVERAGE_WINDOW_SECONDS,
            "sample_count": len(samples),
            "first_observed_at": _iso(samples[0].observed_at),
            "last_observed_at": _iso(samples[-1].observed_at),
            "memory_used_mib": memory_used_mib,
            "memory_free_mib": average("memory_free_mib"),
            "memory_used_pct": (
                round(memory_used_mib * 100 / gpu.total_vram_mib, 2)
                if memory_used_mib is not None and gpu.total_vram_mib > 0
                else None
            ),
            "gpu_utilization_pct": average("gpu_utilization_pct"),
            "memory_utilization_pct": average("memory_utilization_pct"),
            "temperature_c": average("temperature_c"),
        }

    def _short_telemetry_average(
        self, gpu: GPUDevice, telemetry: TelemetryCurrent
    ) -> dict[str, Any]:
        """One card's load over the short window that ends at its current reading."""

        average = self._short_window.average(
            ("gpu", gpu.id),
            _as_utc(telemetry.observed_at) or utcnow(),
            {"gpu_utilization_pct": telemetry.gpu_utilization_pct, "memory_used_mib": telemetry.memory_used_mib},
        )
        used = average["memory_used_mib"]
        average["memory_used_pct"] = (
            round(used * 100 / gpu.total_vram_mib, 2) if used is not None and gpu.total_vram_mib > 0 else None
        )
        return average

    @staticmethod
    def _recent_host_telemetry_average(
        samples: list[EndpointTelemetryCurrent | EndpointTelemetrySnapshot],
    ) -> dict[str, Any] | None:
        """Summarize one endpoint's host pressure over the standard 10-minute window."""

        if not samples:
            return None

        def average(values: list[float | None]) -> float | None:
            present = [value for value in values if value is not None]
            return round(sum(present) / len(present), 2) if present else None

        cpu_utilization_pct = average([sample.cpu_utilization_pct for sample in samples])
        cpu_load_fraction = (
            round(cpu_utilization_pct / 100, 2) if cpu_utilization_pct is not None else None
        )
        memory_used_pct = average(
            [BrokerService._host_memory_used_pct(sample) for sample in samples]
        )
        return {
            "window_seconds": TELEMETRY_RECENT_AVERAGE_WINDOW_SECONDS,
            "sample_count": len(samples),
            "first_observed_at": _iso(samples[0].observed_at),
            "last_observed_at": _iso(samples[-1].observed_at),
            "cpu_utilization_pct": cpu_utilization_pct,
            "cpu_load_fraction": cpu_load_fraction,
            "memory_used_pct": memory_used_pct,
        }

    @staticmethod
    def _host_capacity(
        sample: EndpointTelemetryCurrent | EndpointTelemetrySnapshot,
    ) -> dict[str, Any]:
        """Resolve how much CPU and memory this endpoint may actually use.

        A container reports the whole node's CPU count and MemTotal, so those
        readings describe the machine rather than the share this endpoint owns.
        The cgroup budget is that share; the host figures stand in only where no
        cgroup limit is in force.  Every surface reads capacity from here so the
        machine-wide reading is never mistaken for the endpoint's own.
        """

        quota = sample.cpu_quota_usec
        period = sample.cpu_period_usec
        if quota is not None and quota > 0 and period is not None and period > 0:
            cpu_scope = "container"
            cpu_cores = round(quota / period, 2)
        else:
            cpu_scope = "host"
            cpu_cores = float(sample.cpu_count)
        utilization = sample.cpu_utilization_pct
        if utilization is not None:
            cpu_available_cores = round(max(cpu_cores * (1 - utilization / 100), 0.0), 2)
        elif cpu_scope == "host":
            # The 1-minute load average is machine-wide, so it only describes an
            # endpoint that owns the whole machine.
            cpu_available_cores = round(max(cpu_cores - sample.load_1m, 0.0), 2)
        else:
            cpu_available_cores = None

        limit = sample.memory_limit_mib
        current = sample.memory_current_mib
        if limit is not None and limit > 0 and current is not None:
            memory_scope = "container"
            memory_total_mib = limit
            memory_used_mib = min(current, limit)
        else:
            memory_scope = "host"
            memory_total_mib = sample.memory_total_mib
            memory_used_mib = max(sample.memory_total_mib - sample.memory_available_mib, 0)
        return {
            "cpu_scope": cpu_scope,
            "cpu_cores": cpu_cores,
            "cpu_available_cores": cpu_available_cores,
            "memory_scope": memory_scope,
            "memory_total_mib": memory_total_mib,
            "memory_used_mib": memory_used_mib,
            "memory_available_mib": memory_total_mib - memory_used_mib,
        }

    @staticmethod
    def _host_memory_used_pct(
        sample: EndpointTelemetryCurrent | EndpointTelemetrySnapshot,
    ) -> float | None:
        capacity = BrokerService._host_capacity(sample)
        total = capacity["memory_total_mib"]
        if total > 0:
            return capacity["memory_used_mib"] * 100 / total
        return None

    @staticmethod
    def _decode_disks(raw: str | None) -> list[dict[str, Any]]:
        if not raw:
            return []
        try:
            decoded = json_load(raw)
        except ValueError:
            return []
        if not isinstance(decoded, list):
            return []
        disks: list[dict[str, Any]] = []
        for item in decoded:
            if (
                isinstance(item, dict)
                and isinstance(item.get("mount"), str)
                and item["mount"].startswith("/")
                and isinstance(item.get("total_mib"), int)
                and item["total_mib"] >= 1
                and isinstance(item.get("available_mib"), int)
                and item["available_mib"] >= 0
            ):
                disks.append({
                    "mount": item["mount"],
                    "total_mib": item["total_mib"],
                    "available_mib": min(item["available_mib"], item["total_mib"]),
                })
        return disks

    @staticmethod
    def _resolve_mount_disk(
        disks: list[dict[str, Any]],
        path: str | None,
    ) -> dict[str, Any] | None:
        """Pick the observed mount point whose prefix best covers ``path``."""

        if not disks:
            return None
        target = (path or "/").strip()
        if not target.startswith("/"):
            target = "/"
        if len(target) > 1:
            target = target.rstrip("/") or "/"
        best: dict[str, Any] | None = None
        best_len = -1
        for disk in disks:
            mount = disk["mount"]
            norm = mount.rstrip("/") or "/" if len(mount) > 1 else mount
            matched = (
                norm == "/"
                or target == norm
                or target.startswith(norm + "/")
            )
            if matched and len(norm) > best_len:
                best = disk
                best_len = len(norm)
        return best

    @staticmethod
    def _host_telemetry_dict(
        telemetry: EndpointTelemetryCurrent | EndpointTelemetrySnapshot | None,
        *,
        workspace_path: str | None = None,
    ) -> dict[str, Any] | None:
        if telemetry is None:
            return None
        payload: dict[str, Any] = {
            "observed_at": _iso(telemetry.observed_at),
            "collected_at": _iso(telemetry.collected_at),
            "cpu_count": telemetry.cpu_count,
            "load_1m": telemetry.load_1m,
            "cpu_utilization_pct": telemetry.cpu_utilization_pct,
            "cpu_total_ticks": telemetry.cpu_total_ticks,
            "cpu_idle_ticks": telemetry.cpu_idle_ticks,
            "cpu_usage_usec": telemetry.cpu_usage_usec,
            "cpu_quota_usec": telemetry.cpu_quota_usec,
            "cpu_period_usec": telemetry.cpu_period_usec,
            "memory_total_mib": telemetry.memory_total_mib,
            "memory_available_mib": telemetry.memory_available_mib,
            "memory_limit_mib": telemetry.memory_limit_mib,
            "memory_current_mib": telemetry.memory_current_mib,
            "capacity": BrokerService._host_capacity(telemetry),
            "provider": telemetry.provider,
        }
        cpu_arch = getattr(telemetry, "cpu_arch", None)
        if cpu_arch:
            payload["cpu_arch"] = cpu_arch
        shm_total = getattr(telemetry, "shm_total_mib", None)
        shm_avail = getattr(telemetry, "shm_available_mib", None)
        if shm_total is not None:
            payload["shm_total_mib"] = shm_total
            payload["shm_available_mib"] = shm_avail
        disks = BrokerService._decode_disks(getattr(telemetry, "disks_json", None))
        if disks:
            payload["disks"] = disks
            workspace_disk = BrokerService._resolve_mount_disk(disks, workspace_path)
            if workspace_disk is not None:
                payload["workspace_disk"] = workspace_disk
            tmp_disk = BrokerService._resolve_mount_disk(disks, "/tmp")
            if tmp_disk is not None:
                payload["tmp_disk"] = tmp_disk
        gpu_driver_version = getattr(telemetry, "gpu_driver_version", None)
        if gpu_driver_version:
            payload["gpu_driver_version"] = gpu_driver_version
        gpu_interconnect = getattr(telemetry, "gpu_interconnect", None)
        if gpu_interconnect:
            payload["gpu_interconnect"] = gpu_interconnect
        return payload

    @staticmethod
    def _host_cpu_utilization_pct(
        previous: EndpointTelemetryCurrent | None,
        *,
        observed_at: datetime,
        cpu_count: int,
        cpu_total_ticks: int | None,
        cpu_idle_ticks: int | None,
        cpu_usage_usec: int | None,
        cpu_quota_usec: int | None,
        cpu_period_usec: int | None,
    ) -> float | None:
        previous_observed_at = _as_utc(previous.observed_at) if previous is not None else None
        if cpu_quota_usec is None and previous is not None:
            values = (cpu_total_ticks, cpu_idle_ticks, previous.cpu_total_ticks, previous.cpu_idle_ticks)
            if all(value is not None for value in values):
                total = cpu_total_ticks - previous.cpu_total_ticks
                idle = cpu_idle_ticks - previous.cpu_idle_ticks
                if total > 0 and 0 <= idle <= total:
                    return round(100 * (total - idle) / total, 2)
                return None
        if (
            previous is None
            or previous_observed_at is None
            or previous.cpu_usage_usec is None
            or cpu_usage_usec is None
        ):
            return None
        elapsed_seconds = (ensure_utc(observed_at) - previous_observed_at).total_seconds()
        usage_delta = cpu_usage_usec - previous.cpu_usage_usec
        if elapsed_seconds <= 0 or usage_delta < 0:
            return None
        if cpu_quota_usec is None:
            quota_cores = float(cpu_count)
        else:
            if cpu_period_usec is None or cpu_period_usec <= 0:
                return None
            quota_cores = cpu_quota_usec / cpu_period_usec
        if quota_cores <= 0:
            return None
        used_cores = usage_delta / 1_000_000 / elapsed_seconds
        return round(used_cores / quota_cores * 100, 2)

    def _advance_process_absence(
        self, session: Session, *, endpoint_id: str, node_id: str, complete: bool, now: datetime
    ) -> None:
        """Move this endpoint's absence clock, and retire what has run it out.

        A process is retired by an unbroken run of the endpoint's own complete
        observations leaving it out, never by one listing: the GPU query and
        the compute-app query are separate probes, so an endpoint whose
        namespace cannot see its own compute processes reports a complete GPU
        snapshot with an empty process list, which in that single reading is
        indistinguishable from a genuinely idle card.

        The clock is the evidence chain, not the wall.  An incomplete or failed
        collection clears ``absent_since``, so an outage restarts the absence
        rather than counting toward it -- which is what makes the window short
        enough for a released card to come back quickly without a collector
        hiccup ever retiring a running job.
        """

        active = session.scalars(
            select(ProcessObservation).join(GPUDevice, GPUDevice.id == ProcessObservation.gpu_id).where(
                ProcessObservation.endpoint_id == endpoint_id,
                GPUDevice.node_id == node_id,
                ProcessObservation.active.is_(True),
            )
        ).all()
        if not complete:
            for process in active:
                process.absent_since = None
            return
        grace = timedelta(seconds=self.collector.process_absence_grace_seconds)
        for process in active:
            # Everything this cycle observed was just stamped with `now` and
            # had its absence cleared, so a still-empty clock on an older
            # sighting is exactly a row this observation left out.
            if process.absent_since is None:
                if (_as_utc(process.last_seen_at) or now) < now:
                    process.absent_since = now
                continue
            if now - (_as_utc(process.absent_since) or now) >= grace:
                process.active = False
                process.absent_since = None

    def _current_processes(
        self, session: Session, gpu_id: str, now: datetime
    ) -> list[ProcessObservation]:
        """Return the compute processes this GPU is currently known to run.

        One question, one owner.  Whether a sighting is still a fact is decided
        where the evidence arrives -- ``ingest_observation`` retires a row once
        the endpoint's own unbroken complete observations have left it out for
        the whole absence grace -- so every reader here asks only ``active``.
        A second, wall-clock filter on this side would answer the same question
        with a different clock, and would silently retire the processes of an
        endpoint that has merely stopped answering, which is the fail-open this
        control plane must not have.
        """

        return session.scalars(
            select(ProcessObservation)
            .where(
                ProcessObservation.gpu_id == gpu_id,
                ProcessObservation.active.is_(True),
            )
            .order_by(ProcessObservation.pid)
        ).all()

    def _resources_have_fresh_telemetry(
        self, session: Session, resources: Iterable[LeaseResource], now: datetime
    ) -> bool:
        cutoff = now - timedelta(seconds=self.collector.stale_after_seconds)
        for resource in resources:
            gpu = session.get(GPUDevice, resource.gpu_id)
            if gpu is None or not gpu.present:
                return False
            telemetry = session.get(TelemetryCurrent, resource.gpu_id)
            observed_at = _as_utc(telemetry.observed_at) if telemetry is not None else None
            if observed_at is None or observed_at < cutoff:
                return False
        return True

    def _keepalive_ttl_seconds(self) -> int:
        """Return the compatibility duration stored on the internal request.

        The request schema still requires a positive duration, but keepalive
        ownership itself is persistent and therefore has no lease expiry.  A
        missed collection may change the current process state; it must never
        erase the fact that ServerPilot owns this worker.
        """

        return max(60, self.collector.stale_after_seconds * 3)

    def _validate_keepalive_observation(
        self,
        session: Session,
        *,
        endpoint_id: str,
        gpu_ids: Iterable[str],
        observation_not_before: datetime,
    ) -> list[ProcessObservation]:
        """Require one post-operation endpoint snapshot covering every leased GPU."""

        threshold = ensure_utc(observation_not_before)
        host = session.get(EndpointTelemetryCurrent, (endpoint_id, "self"))
        host_observed_at = _as_utc(host.observed_at) if host is not None else None
        host_collected_at = _as_utc(host.collected_at) if host is not None else None
        provider_state = session.scalar(
            select(ProviderState).where(
                ProviderState.provider == "raw-ssh",
                ProviderState.endpoint_id == endpoint_id,
            )
        )
        last_success_at = (
            _as_utc(provider_state.last_success_at) if provider_state is not None else None
        )
        if (
            host_observed_at is None
            or host_collected_at is None
            or host_collected_at < threshold
            or provider_state is None
            or last_success_at is None
            or last_success_at < threshold
        ):
            raise BrokerError(
                "keepalive_observation_stale",
                "a complete endpoint observation after the keepalive operation is required",
                status_code=409,
            )
        processes: list[ProcessObservation] = []
        for gpu_id in gpu_ids:
            gpu = session.get(GPUDevice, gpu_id)
            telemetry = session.get(TelemetryCurrent, gpu_id)
            telemetry_at = _as_utc(telemetry.observed_at) if telemetry is not None else None
            telemetry_collected_at = (
                _as_utc(telemetry.collected_at) if telemetry is not None else None
            )
            if gpu is None or gpu.endpoint_id != endpoint_id:
                raise BrokerError(
                    "keepalive_observation_incomplete",
                    "the post-operation observation did not cover every endpoint GPU",
                    status_code=409,
                    details={"gpu_id": gpu_id},
                )
            if not gpu.present:
                # A vanished GPU cannot still be running this endpoint's
                # processes. The host snapshot above already proved the
                # observation is complete and fresh.
                continue
            if (
                telemetry_at is None
                or telemetry_at != host_observed_at
                or telemetry_collected_at is None
                or telemetry_collected_at < threshold
            ):
                raise BrokerError(
                    "keepalive_observation_incomplete",
                    "the post-operation observation did not cover every endpoint GPU",
                    status_code=409,
                    details={"gpu_id": gpu_id},
                )
            processes.extend(self._current_processes(session, gpu_id, utcnow()))
        return processes

    @staticmethod
    def _validate_keepalive_worker_confirmation(
        *,
        gpu_ids: Iterable[str],
        processes_by_gpu: Mapping[str, list[ProcessObservation]],
        confirmed_worker_identities: Mapping[str, tuple[int, str]],
    ) -> None:
        """Match sealed-helper worker evidence to one fresh observed process per GPU.

        The service deliberately accepts only the narrow, internal result of
        adapter attestation: ``gpu_id -> (pid, boot_id)``.  It never treats
        this as enough by itself.  The caller must have collected after the
        helper operation, and this method requires that collection to show
        exactly one current process on every target and that it matches the
        attested identity.  The authoritative process start time remains in
        the Broker's own observation before it is persisted as expected
        keepalive identity.
        """

        target_ids = list(gpu_ids)
        if set(confirmed_worker_identities) != set(target_ids):
            raise BrokerError(
                "keepalive_confirmation_scope_mismatch",
                "sealed keepalive confirmation must cover exactly the target GPUs",
                status_code=409,
            )
        for gpu_id in target_ids:
            identity = confirmed_worker_identities[gpu_id]
            if (
                not isinstance(identity, tuple)
                or len(identity) != 2
                or type(identity[0]) is not int
                or identity[0] <= 0
                or not isinstance(identity[1], str)
                or not identity[1]
            ):
                raise BrokerError(
                    "keepalive_confirmation_invalid",
                    "sealed keepalive confirmation identity is invalid",
                    status_code=409,
                    details={"gpu_id": gpu_id},
                )
            processes = processes_by_gpu[gpu_id]
            if len(processes) != 1:
                raise BrokerError(
                    "keepalive_confirmation_conflict",
                    "fresh collection must show exactly one process per confirmed GPU",
                    status_code=409,
                    details={"gpu_id": gpu_id},
                )
            process = processes[0]
            if (process.pid, process.boot_id) != identity:
                raise BrokerError(
                    "keepalive_confirmation_mismatch",
                    "sealed keepalive worker identity does not match fresh collection",
                    status_code=409,
                    details={"gpu_id": gpu_id},
                )

    def _record_observed_keepalive(
        self,
        session: Session,
        *,
        endpoint_id: str,
        observation_complete: bool,
        now: datetime,
    ) -> None:
        """Record liveness without turning it into expiring ownership."""

        if not observation_complete:
            return
        leases = session.scalars(
            select(Lease)
            .join(LeaseResource, LeaseResource.lease_id == Lease.id)
            .join(GPUDevice, GPUDevice.id == LeaseResource.gpu_id)
            .where(
                Lease.kind == "keepalive",
                Lease.state == "ACTIVE",
                LeaseResource.active.is_(True),
                GPUDevice.endpoint_id == endpoint_id,
            )
            .distinct()
        ).all()
        for lease in leases:
            resources = session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
                )
            ).all()
            if len(resources) != 1:
                continue
            processes = [
                process
                for resource in resources
                for process in self._current_processes(session, resource.gpu_id, now)
            ]
            resource = resources[0]
            current = session.get(KeepaliveCurrent, resource.gpu_id)
            expected_key = self._keepalive_expected_process_key(current)
            observed_keys = {self._process_key(process) for process in processes}
            if expected_key is not None and observed_keys == {expected_key}:
                lease.last_heartbeat_at = now
                lease.expires_at = None
                self._set_keepalive_current(session, resource.gpu_id, "ON", now=now)
            elif processes:
                self._set_keepalive_current(
                    session,
                    resource.gpu_id,
                    "ERROR",
                    error_reason=(
                        "占卡进程身份尚未建立"
                        if expected_key is None
                        else "检测到不属于占卡程序的进程"
                    ),
                    now=now,
                )
            else:
                self._set_keepalive_current(session, resource.gpu_id, "OFF", now=now)

    def _clear_keepalive_errors_for_assigned_workloads(
        self,
        session: Session,
        *,
        endpoint_id: str,
        observation_complete: bool,
        now: datetime,
    ) -> None:
        """Forget only stale keepalive errors superseded by an assigned workload.

        A failed keepalive transition can leave a ``KeepaliveCurrent`` ERROR
        row after its internal lease is gone.  Once a complete, current
        endpoint observation proves that every active GPU in this endpoint's
        portion of a workload lease has an observed compute process, that
        historical display state no longer describes those GPUs. Process
        identities are telemetry facts, not workload-ownership proof, so a
        normal worker restart must not retain the obsolete keepalive error.
        Clear the current rows only; workload ownership and observed processes
        are deliberately untouched.
        """

        if not observation_complete:
            return
        session.flush()
        leases = (
            session.scalars(
                select(Lease)
                .join(LeaseResource, LeaseResource.lease_id == Lease.id)
                .join(GPUDevice, GPUDevice.id == LeaseResource.gpu_id)
                .where(
                    Lease.kind == "workload",
                    Lease.state == "ACTIVE",
                    LeaseResource.active.is_(True),
                    GPUDevice.endpoint_id == endpoint_id,
                )
            )
            .unique()
            .all()
        )
        for lease in leases:
            resources = session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease.id,
                    LeaseResource.active.is_(True),
                )
            ).all()
            gpu_by_id = {
                gpu.id: gpu
                for gpu in session.scalars(
                    select(GPUDevice).where(
                        GPUDevice.id.in_([resource.gpu_id for resource in resources])
                    )
                ).all()
            }
            endpoint_resources = [
                resource
                for resource in resources
                if gpu_by_id.get(resource.gpu_id) is not None
                and gpu_by_id[resource.gpu_id].endpoint_id == endpoint_id
            ]
            active_leases_by_gpu = {
                resource.gpu_id: self._active_lease_for_gpu(session, resource.gpu_id)
                for resource in endpoint_resources
            }
            if not endpoint_resources or any(
                gpu_by_id.get(resource.gpu_id) is None
                or gpu_by_id[resource.gpu_id].endpoint_id != endpoint_id
                or active_leases_by_gpu[resource.gpu_id] is None
                or active_leases_by_gpu[resource.gpu_id].id != lease.id
                for resource in endpoint_resources
            ):
                continue
            if not self._resources_have_fresh_telemetry(session, endpoint_resources, now):
                continue
            processes_by_gpu = {
                resource.gpu_id: self._current_processes(session, resource.gpu_id, now)
                for resource in endpoint_resources
            }
            if any(not processes for processes in processes_by_gpu.values()):
                continue
            for resource in endpoint_resources:
                current = session.get(KeepaliveCurrent, resource.gpu_id)
                if current is not None and current.actual == "ERROR":
                    self._set_keepalive_current(session, resource.gpu_id, "OFF", now=now)

    # ---- per-GPU keepalive policy and ownership --------------------------------

    @staticmethod
    def _keepalive_resources(session: Session, lease_id: str) -> list[LeaseResource]:
        return session.scalars(
            select(LeaseResource).where(
                LeaseResource.lease_id == lease_id,
                LeaseResource.active.is_(True),
            )
        ).all()

    def _keepalive_gpu_status(
        self,
        session: Session,
        gpu: GPUDevice,
        lease: Lease | None,
        now: datetime,
    ) -> tuple[str, str | None]:
        """Describe keepalive ownership without exposing the system actor.

        Freshness is the first rule. A card the collector cannot currently see
        says nothing about whether our keeper is still running, so the honest
        answer is ERROR rather than replaying the last recorded value.
        """

        telemetry = session.get(TelemetryCurrent, gpu.id)
        observed_at = _as_utc(telemetry.observed_at) if telemetry is not None else None
        cutoff = now - timedelta(seconds=self.collector.stale_after_seconds)
        if not gpu.present or observed_at is None or observed_at < cutoff:
            return "ERROR", "采集数据已过期，无法确认占卡进程是否还在运行"
        current = session.get(KeepaliveCurrent, gpu.id)
        if lease is None or lease.kind != "keepalive":
            if current is not None:
                return current.actual, current.error_reason
            return "OFF", None
        resources = self._keepalive_resources(session, lease.id)
        if len(resources) != 1 or resources[0].gpu_id != gpu.id:
            return "ERROR", "占卡记录没有准确对应这一张 GPU"
        if lease.state != "ACTIVE":
            return "ERROR", "占卡记录未处于可用状态"
        if current is not None:
            return current.actual, current.error_reason
        if self._current_processes(session, gpu.id, now):
            return "ERROR", "占卡进程身份尚未建立"
        return "OFF", None

    @staticmethod
    def _set_keepalive_current(
        session: Session,
        gpu_id: str,
        actual: str,
        *,
        error_reason: str | None = None,
        expected_process: ProcessObservation | None = None,
        clear_expected_process: bool = False,
        cleanup_pending: bool | None = None,
        now: datetime,
    ) -> None:
        if actual not in {"ON", "OFF", "ERROR"}:
            raise ValueError("invalid keepalive actual state")
        if actual == "ON":
            # A confirmed worker is the helper's one worker for this card, so
            # whatever an earlier failed start left behind is now owned.
            cleanup_pending = False
        current = session.get(KeepaliveCurrent, gpu_id)
        if current is None:
            session.add(
                KeepaliveCurrent(
                    gpu_id=gpu_id,
                    actual=actual,
                    error_reason=error_reason,
                    cleanup_pending=bool(cleanup_pending),
                    expected_pid=(expected_process.pid if expected_process is not None else None),
                    expected_boot_id=(
                        expected_process.boot_id if expected_process is not None else None
                    ),
                    expected_process_started_at=(
                        expected_process.process_started_at
                        if expected_process is not None
                        else None
                    ),
                    updated_at=now,
                )
            )
            return
        current.actual = actual
        current.error_reason = error_reason
        if cleanup_pending is not None:
            current.cleanup_pending = cleanup_pending
        if clear_expected_process:
            current.expected_pid = None
            current.expected_boot_id = None
            current.expected_process_started_at = None
        elif expected_process is not None:
            current.expected_pid = expected_process.pid
            current.expected_boot_id = expected_process.boot_id
            current.expected_process_started_at = expected_process.process_started_at
        current.updated_at = now

    @staticmethod
    def _keepalive_expected_process_key(current: KeepaliveCurrent | None) -> str | None:
        if (
            current is None
            or current.expected_pid is None
            or current.expected_boot_id is None
            or current.expected_process_started_at is None
        ):
            return None
        started = _as_utc(current.expected_process_started_at)
        assert started is not None
        return (
            f"{current.gpu_id}:{current.expected_pid}:"
            f"{current.expected_boot_id}:{int(started.timestamp())}"
        )

    @staticmethod
    def _policy_keepalive_status(
        endpoint: Endpoint,
        gpu_state: str,
        state: str,
        reason: str | None,
    ) -> tuple[str, str | None]:
        """Keep desired policy independent from the current worker state."""

        return state, reason

    @staticmethod
    def _gpu_payload_is_publicly_available(gpu: dict[str, Any]) -> bool:
        return gpu.get("allocation_kind") != "delegated" and gpu.get("state") in {"AVAILABLE", "KEEPALIVE"}

    @classmethod
    def _gpu_public_projection(
        cls,
        gpu: dict[str, Any],
        *,
        monitor_status: str,
    ) -> dict[str, Any]:
        """Return the canonical short capacity and the App's Chinese status label."""

        available = cls._gpu_payload_is_publicly_available(gpu)
        keepalive = gpu.get("keepalive")
        keepalive = keepalive if isinstance(keepalive, dict) else {}
        cooldown = keepalive.get("cooldown_remaining_seconds") or 0
        if monitor_status in {"ERROR", "STALE"}:
            status = "连接失败"
        elif available and (gpu.get("state") == "KEEPALIVE" or keepalive.get("actual") == "ON"):
            status = "空闲 · 占卡中"
        elif available and keepalive.get("actual") == "ERROR":
            status = f"空闲 · 占卡异常：{keepalive.get('reason') or '未知原因'}"
        elif available and keepalive.get("desired") == "ON" and cooldown > 0:
            minutes = max(1, math.ceil(cooldown / 60))
            status = f"空闲 · 占卡冷却中（约 {minutes} 分钟）"
        elif available and keepalive.get("desired") == "ON":
            status = "空闲 · 占卡未运行"
        elif available:
            status = "空闲"
        elif keepalive.get("actual") == "ERROR":
            status = "占卡校验失败，暂不可申请"
        elif gpu.get("state") == "CONFLICT":
            status = "归属冲突"
        elif gpu.get("state") in {"BUSY_UNMANAGED", "ORPHANED_BUSY"}:
            status = "外部进程"
        elif gpu.get("state") == "SCHEDULER_MANAGED":
            status = "需调度申请"
        elif gpu.get("state") == "RUNNING_MANAGED":
            status = "运行中"
        elif gpu.get("state") in {"HELD", "LEASED_IDLE"}:
            # Claimed, but no compute process has been observed.  The design
            # contract keeps this distinct from a running task so an idle claim
            # is visible instead of reading as work in progress.
            status = "已分配未运行"
        elif gpu.get("lease") is not None:
            status = "运行中"
        else:
            status = "连接失败"
        return {
            "publicly_available": available,
            "public_status": status,
        }

    @staticmethod
    def _keepalive_aggregate(
        endpoint: Endpoint,
        gpu_keepalive: Iterable[dict[str, Any]],
        *,
        eligible_idle_gpu_count: int,
        cooldown_remaining_seconds: int = 0,
    ) -> dict[str, Any]:
        values = list(gpu_keepalive)
        status_counts: dict[str, int] = defaultdict(int)
        reasons: list[dict[str, str]] = []
        for item in values:
            status = str(item["state"])
            status_counts[status] += 1
            reason = item.get("reason")
            if reason:
                reasons.append({"gpu_id": str(item["gpu_id"]), "reason": str(reason)})

        active = status_counts["ON"]
        errors = status_counts["ERROR"]
        if errors:
            state = "ERROR"
        elif active:
            state = "ON"
        else:
            state = "OFF"
        desired = "ON" if endpoint.keepalive_policy == "idle_keepalive" else "OFF"
        result = {
            "configured": endpoint.keepalive_adapter_id is not None,
            "policy": endpoint.keepalive_policy,
            **BrokerService._endpoint_keepalive_targets(endpoint).as_dict(),
            "desired": desired,
            "actual": state,
            "state": state,
            "active_gpu_count": active,
            "error_gpu_count": errors,
            "eligible_idle_gpu_count": eligible_idle_gpu_count,
            "reasons": reasons,
        }
        if cooldown_remaining_seconds > 0:
            result["cooldown_remaining_seconds"] = int(cooldown_remaining_seconds)
        return result

    def _endpoint_keepalive_summary(
        self, session: Session, endpoint: Endpoint, now: datetime
    ) -> dict[str, Any]:
        gpus = session.scalars(
            select(GPUDevice)
            .where(GPUDevice.endpoint_id == endpoint.id)
            .order_by(GPUDevice.gpu_index)
        ).all()
        statuses = []
        eligible_idle_gpu_count = 0
        max_cooldown = 0
        for gpu in gpus:
            lease = self._active_lease_for_gpu(session, gpu.id)
            gpu_state, _gpu_reason = self._gpu_state(session, gpu, now)
            state, reason = self._keepalive_gpu_status(session, gpu, lease, now)
            state, reason = self._policy_keepalive_status(
                endpoint,
                gpu_state,
                state,
                reason,
            )
            statuses.append(
                {
                    "gpu_id": gpu.id,
                    "state": state,
                    "reason": reason,
                }
            )
            if (
                endpoint.keepalive_policy == "idle_keepalive"
                and endpoint.keepalive_adapter_id is not None
                and gpu_state == "AVAILABLE"
            ):
                # Same question as the transition planner's, so the same
                # answer: a card still inside its post-release cooldown is not
                # somewhere occupancy is about to start.
                cooldown = math.ceil(
                    self._workload_release_cooldown_remaining_seconds(session, gpu.id, now)
                )
                if cooldown <= 0:
                    eligible_idle_gpu_count += 1
                else:
                    max_cooldown = max(max_cooldown, cooldown)
        return self._keepalive_aggregate(
            endpoint,
            statuses,
            eligible_idle_gpu_count=eligible_idle_gpu_count,
            cooldown_remaining_seconds=max_cooldown,
        )

    @staticmethod
    def _endpoint_keepalive_targets(endpoint: Endpoint) -> KeepaliveTargets:
        return KeepaliveTargets(
            target_utilization_pct=endpoint.keepalive_target_utilization_pct,
            target_gpu_memory_pct=endpoint.keepalive_target_gpu_memory_pct,
            target_cpu_pct=endpoint.keepalive_target_cpu_pct,
            target_memory_pct=endpoint.keepalive_target_memory_pct,
        )

    def set_keepalive_targets(
        self, actor: ActorContext, endpoint_id: str, targets: KeepaliveTargets,
        *, expected_version: str | None = None,
    ) -> bool:
        """Store what this server's held cards are driven to; True when running workers hold other targets.

        A worker keeps the targets it started with, so a changed target reaches
        a card only when its worker is stopped and started again. The answer
        says whether that has to happen now: a target moved and workers are up.
        """

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> bool:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            self._check_version(endpoint, expected_version)
            before = self._endpoint_keepalive_targets(endpoint)
            if before == targets:
                return False
            now = utcnow()
            endpoint.keepalive_target_utilization_pct = targets.target_utilization_pct
            endpoint.keepalive_target_gpu_memory_pct = targets.target_gpu_memory_pct
            endpoint.keepalive_target_cpu_pct = targets.target_cpu_pct
            endpoint.keepalive_target_memory_pct = targets.target_memory_pct
            endpoint.updated_at = now
            self._bump_revision(session, now)
            self._audit(
                session, actor_id=actor.id, action="keepalive.target.configure",
                resource_type="endpoint", resource_id=endpoint.id, result="success",
                summary={"before": before.as_dict(), "after": targets.as_dict()}, now=now,
            )
            return session.scalar(
                select(Lease.id)
                .join(LeaseResource, LeaseResource.lease_id == Lease.id)
                .join(GPUDevice, GPUDevice.id == LeaseResource.gpu_id)
                .where(
                    GPUDevice.endpoint_id == endpoint.id,
                    Lease.kind == "keepalive",
                    Lease.state.in_(ACTIVE_LEASE_STATES),
                    LeaseResource.active.is_(True),
                )
                .limit(1)
            ) is not None

        return self._write(operation)

    def configure_keepalive_policy(
        self,
        actor: ActorContext,
        endpoint_id: str,
        policy: str,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Persist desired per-GPU policy; remote execution is deliberately external.

        Disabling does not release leases or signal helpers. Callers must first
        use the stop transitions and fresh collector evidence, preventing a
        policy write from making an unobserved helper allocatable.
        """

        self._require_role(actor, MUTATING_ROLES)
        if policy not in {"disabled", "idle_keepalive"}:
            raise BrokerError(
                "invalid_keepalive_policy",
                "keepalive policy must be disabled or idle_keepalive",
                status_code=422,
            )

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session, actor=actor, action="keepalive.policy.configure", key=idempotency_key
            )
            if existing is not None:
                return existing
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            now = utcnow()
            before = endpoint.keepalive_policy
            before_adapter = endpoint.keepalive_adapter_id
            # ``server-script-v1`` is a sealed, code-owned helper.  Enabling
            # the user-facing occupancy action is the explicit authorization
            # to attach that helper; callers never supply an adapter, command,
            # path, or remote arguments.  This also repairs endpoints created
            # by older GUI builds that selected server-script-v1 observation
            # but left the adapter column empty.
            adapter_changed = policy == "idle_keepalive" and endpoint.keepalive_adapter_id is None
            if adapter_changed:
                endpoint.keepalive_adapter_id = "server-script-v1"
            changed = before != policy or adapter_changed
            if changed:
                endpoint.keepalive_policy = policy
                endpoint.updated_at = now
                if policy == "disabled":
                    for gpu in session.scalars(
                        select(GPUDevice).where(GPUDevice.endpoint_id == endpoint.id)
                    ).all():
                        lease = self._active_lease_for_gpu(session, gpu.id)
                        if lease is None or lease.kind != "keepalive":
                            self._set_keepalive_current(session, gpu.id, "OFF", now=now)
                revision = self._bump_revision(session, now)
                event = self._audit(
                    session,
                    actor_id=actor.id,
                    action="keepalive.policy_configured",
                    resource_type="endpoint",
                    resource_id=endpoint.id,
                    result="success",
                    before={"policy": before, "keepalive_adapter_id": before_adapter},
                    after={
                        "policy": policy,
                        "keepalive_adapter_id": endpoint.keepalive_adapter_id,
                    },
                    now=now,
                )
                event_id: int | None = event.id
            else:
                revision = self._revision(session)
                event_id = None
            result = {
                "event_id": event_id,
                "snapshot_revision": revision,
                "version": directory.version(endpoint),
                "changed": changed,
                "keepalive": self._endpoint_keepalive_summary(session, endpoint, now),
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="keepalive.policy.configure",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    def _workload_release_cooldown_remaining_seconds(
        self,
        session: Session,
        gpu_id: str,
        now: datetime,
    ) -> float:
        """Seconds left before this GPU may start a fresh keepalive worker.

        A workload lease's own release is the only "the owner is done" signal
        the control plane has, and a staged job's gap between two batches of
        shards can look exactly like it.  This reads the cooldown straight off
        ``lease_resources.released_at`` instead of tracking a separate timer,
        so it can only ever fire after a real, already-recorded release and
        never drifts from the ledger.  A GPU that has never held a released
        workload lease has nothing to wait for.
        """

        cooldown = self.inventory.keepalive_start_cooldown_seconds
        if cooldown <= 0:
            return 0.0
        released_at = session.scalar(
            select(LeaseResource.released_at)
            .join(Lease, Lease.id == LeaseResource.lease_id)
            .where(
                LeaseResource.gpu_id == gpu_id,
                LeaseResource.released_at.isnot(None),
                Lease.kind == "workload",
            )
            .order_by(LeaseResource.released_at.desc())
            .limit(1)
        )
        if released_at is None:
            return 0.0
        elapsed = (now - (_as_utc(released_at) or now)).total_seconds()
        return max(0.0, cooldown - elapsed)

    def list_keepalive_transitions(
        self, endpoint_id: str | None = None, *, ignore_cooldown: bool = False
    ) -> dict[str, Any]:
        """Return policy-driven start/stop work without starting remote processes.

        The result is a point-in-time work list. A start is written only after
        the helper starts and a fresh observation sees its process, so this
        planner never creates a persistent half-started keepalive lease.
        """

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            endpoints = (
                [session.get(Endpoint, endpoint_id)]
                if endpoint_id is not None
                else session.scalars(select(Endpoint).order_by(Endpoint.id)).all()
            )
            if endpoint_id is not None and endpoints[0] is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            transitions: list[dict[str, Any]] = []
            for endpoint in endpoints:
                assert endpoint is not None
                gpus = session.scalars(
                    select(GPUDevice)
                    .where(GPUDevice.endpoint_id == endpoint.id)
                    .order_by(GPUDevice.gpu_index)
                ).all()
                by_id = {gpu.id: gpu for gpu in gpus}
                active_leases = session.scalars(
                    select(Lease)
                    .join(LeaseResource, LeaseResource.lease_id == Lease.id)
                    .where(
                        Lease.kind == "keepalive",
                        Lease.state.in_(ACTIVE_LEASE_STATES),
                        LeaseResource.active.is_(True),
                        LeaseResource.gpu_id.in_(by_id) if by_id else text("0 = 1"),
                    )
                    .distinct()
                ).all()
                for lease in active_leases:
                    resources = self._keepalive_resources(session, lease.id)
                    owned = [by_id[item.gpu_id] for item in resources if item.gpu_id in by_id]
                    if len(owned) != 1 or len(resources) != 1:
                        continue
                    gpu = owned[0]
                    if endpoint.keepalive_policy == "disabled":
                        transitions.append(
                            {
                                "action": "stop",
                                "endpoint_id": endpoint.id,
                                "gpu_id": gpu.id,
                                "gpu_uuid": gpu.gpu_uuid,
                                "lease_id": lease.id,
                                "state": lease.state,
                            }
                        )
                leased_keepalive_gpu_ids = {
                    item.gpu_id
                    for lease in active_leases
                    for item in self._keepalive_resources(session, lease.id)
                }
                cleanup_gpu_ids: set[str] = set()
                if endpoint.keepalive_adapter_id is not None:
                    for gpu in gpus:
                        current = session.get(KeepaliveCurrent, gpu.id)
                        if (
                            current is not None
                            and current.cleanup_pending
                            and gpu.id not in leased_keepalive_gpu_ids
                        ):
                            # Whatever the policy: a worker no lease points
                            # at is never adopted from here, only stopped, and
                            # the helper stops only a worker it recorded.
                            cleanup_gpu_ids.add(gpu.id)
                            transitions.append(
                                {
                                    "action": "cleanup",
                                    "endpoint_id": endpoint.id,
                                    "gpu_id": gpu.id,
                                    "gpu_uuid": gpu.gpu_uuid,
                                    "reason": "a failed start's cleanup did not finish",
                                }
                            )
                if endpoint.keepalive_policy != "idle_keepalive":
                    continue
                if endpoint.keepalive_adapter_id is None:
                    for gpu in gpus:
                        transitions.append(
                            {
                                "action": "ineligible",
                                "endpoint_id": endpoint.id,
                                "gpu_id": gpu.id,
                                "gpu_uuid": gpu.gpu_uuid,
                                "reason": "endpoint has no sealed keepalive adapter configured",
                            }
                        )
                    continue
                for gpu in gpus:
                    if gpu.id in cleanup_gpu_ids:
                        continue
                    lease = self._active_lease_for_gpu(session, gpu.id)
                    if lease is not None:
                        current = session.get(KeepaliveCurrent, gpu.id)
                        processes = self._current_processes(session, gpu.id, now)
                        expected_key = self._keepalive_expected_process_key(current)
                        observed_keys = {self._process_key(process) for process in processes}
                        needs_confirmation = (
                            lease.kind == "keepalive"
                            and bool(processes)
                            and (
                                current is None
                                or current.actual == "ERROR"
                                or expected_key is None
                                or observed_keys != {expected_key}
                            )
                        )
                        if needs_confirmation and len(processes) == 1:
                            # A live worker with an unknown/replaced identity
                            # is never normal free capacity.  The API can only
                            # execute this after sealed helper attestation and
                            # a matching fresh collection.
                            transitions.append(
                                {
                                    "action": "recover",
                                    "endpoint_id": endpoint.id,
                                    "gpu_id": gpu.id,
                                    "gpu_uuid": gpu.gpu_uuid,
                                    "reason": "requires sealed helper attestation",
                                }
                            )
                        elif needs_confirmation:
                            transitions.append(
                                {
                                    "action": "ineligible",
                                    "endpoint_id": endpoint.id,
                                    "gpu_id": gpu.id,
                                    "gpu_uuid": gpu.gpu_uuid,
                                    "reason": "occupancy has additional processes; automatic recovery is blocked",
                                }
                            )
                        elif lease.kind == "keepalive" and (
                            lease.state != "ACTIVE" or not processes
                        ):
                            transitions.append(
                                {
                                    "action": "start",
                                    "endpoint_id": endpoint.id,
                                    "gpu_id": gpu.id,
                                    "gpu_uuid": gpu.gpu_uuid,
                                }
                            )
                        continue
                    state, reason = self._gpu_state(session, gpu, now)
                    cooldown_remaining = (
                        0.0
                        if ignore_cooldown
                        else self._workload_release_cooldown_remaining_seconds(session, gpu.id, now)
                        if state == "AVAILABLE"
                        else 0.0
                    )
                    if state == "AVAILABLE" and cooldown_remaining > 0:
                        # The previous holder let this card go moments ago, and
                        # a gap between two batches of its work looks the same
                        # as the end of it.  Occupancy waits the cooldown out
                        # rather than taking most of the VRAM on top of a job
                        # that is about to continue.
                        transitions.append(
                            {
                                "action": "ineligible",
                                "endpoint_id": endpoint.id,
                                "gpu_id": gpu.id,
                                "gpu_uuid": gpu.gpu_uuid,
                                "state": state,
                                "reason": (
                                    "workload lease released recently; keepalive start "
                                    f"cooldown has {int(cooldown_remaining)}s remaining"
                                ),
                            }
                        )
                    elif state == "AVAILABLE":
                        transitions.append(
                            {
                                "action": "start",
                                "endpoint_id": endpoint.id,
                                "gpu_id": gpu.id,
                                "gpu_uuid": gpu.gpu_uuid,
                            }
                        )
                    elif reason:
                        # Rejections are useful to a reconciliation loop but
                        # do not become executable work.
                        transitions.append(
                            {
                                "action": "ineligible",
                                "endpoint_id": endpoint.id,
                                "gpu_id": gpu.id,
                                "gpu_uuid": gpu.gpu_uuid,
                                "state": state,
                                "reason": reason,
                            }
                        )
            return {"snapshot_revision": self._revision(session), "transitions": transitions}

        return self._read(operation)

    def get_endpoint_keepalive_summary(self, endpoint_id: str) -> dict[str, Any]:
        """Return the public no-actor aggregate after a transition batch."""

        def operation(session: Session) -> dict[str, Any]:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            return {
                "snapshot_revision": self._revision(session),
                "keepalive": self._endpoint_keepalive_summary(session, endpoint, utcnow()),
            }

        return self._read(operation)

    def set_keepalive_error(
        self,
        endpoint_id: str,
        gpu_ids: Iterable[str],
        reason: str,
        *,
        cleanup_pending: bool = False,
    ) -> None:
        """Persist an operation failure as current state without changing policy.

        ``cleanup_pending`` marks a start whose remote cleanup failed too; it is
        only ever set here, so an unrelated later error cannot clear it.
        """

        def operation(session: Session) -> None:
            now = utcnow()
            for gpu_id in gpu_ids:
                gpu = session.get(GPUDevice, gpu_id)
                if gpu is not None and gpu.endpoint_id == endpoint_id:
                    self._set_keepalive_current(
                        session,
                        gpu.id,
                        "ERROR",
                        error_reason=reason,
                        cleanup_pending=True if cleanup_pending else None,
                        now=now,
                    )

        self._write(operation)

    def finish_keepalive_cleanup(
        self,
        actor: ActorContext,
        endpoint_id: str,
        gpu_ids: Iterable[str],
    ) -> None:
        """Record that the helper confirmed no worker of its own remains on these cards."""

        def operation(session: Session) -> None:
            now = utcnow()
            for gpu_id in gpu_ids:
                gpu = session.get(GPUDevice, gpu_id)
                current = session.get(KeepaliveCurrent, gpu_id)
                if (
                    gpu is None
                    or gpu.endpoint_id != endpoint_id
                    or current is None
                    or not current.cleanup_pending
                ):
                    continue
                self._set_keepalive_current(
                    session,
                    gpu.id,
                    "OFF",
                    clear_expected_process=True,
                    cleanup_pending=False,
                    now=now,
                )
                self._audit(
                    session,
                    actor_id=actor.id,
                    action="keepalive.orphan_cleaned",
                    resource_type="gpu",
                    resource_id=gpu.id,
                    result="success",
                    summary={"endpoint_id": endpoint_id},
                    now=now,
                )

        self._write(operation)

    def activate_keepalives(
        self,
        actor: ActorContext,
        endpoint_id: str,
        gpu_ids: list[str],
        *,
        observation_not_before: datetime,
        idempotency_key: str,
        confirmed_worker_identities: Mapping[str, tuple[int, str]] | None = None,
    ) -> dict[str, Any]:
        """Atomically record one freshly observed keepalive for every target GPU."""

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session, actor=actor, action="keepalive.activate_gpus", key=idempotency_key
            )
            if existing is not None:
                return existing
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            if endpoint.keepalive_policy != "idle_keepalive":
                raise BrokerError(
                    "keepalive_policy_disabled",
                    "per-GPU keepalive may start only under idle_keepalive policy",
                    status_code=409,
                )
            if endpoint.keepalive_adapter_id is None:
                raise BrokerError(
                    "keepalive_not_configured",
                    "endpoint has no sealed keepalive adapter configured",
                    status_code=409,
                )
            if not gpu_ids or len(gpu_ids) != len(set(gpu_ids)):
                raise BrokerError(
                    "keepalive_gpu_invalid",
                    "keepalive targets must be a non-empty set of GPUs",
                    status_code=409,
                )

            targets: list[tuple[GPUDevice, Lease | None]] = []
            for gpu_id in gpu_ids:
                gpu = session.get(GPUDevice, gpu_id)
                if gpu is None or gpu.endpoint_id != endpoint.id:
                    raise BrokerError(
                        "keepalive_gpu_mismatch",
                        "GPU does not belong to the endpoint",
                        status_code=409,
                    )
                existing_lease = self._active_lease_for_gpu(session, gpu.id)
                if existing_lease is not None and existing_lease.kind != "keepalive":
                    raise BrokerError(
                        "keepalive_gpu_ineligible",
                        "a workload already owns the target GPU",
                        status_code=409,
                        details={"gpu_id": gpu.id},
                    )
                if existing_lease is not None:
                    resources = self._keepalive_resources(session, existing_lease.id)
                    if len(resources) != 1 or resources[0].gpu_id != gpu.id:
                        raise BrokerError(
                            "keepalive_gpu_invalid",
                            "per-GPU keepalive record does not match the target GPU",
                            status_code=409,
                        )
                targets.append((gpu, existing_lease))

            processes = self._validate_keepalive_observation(
                session,
                endpoint_id=endpoint_id,
                gpu_ids=gpu_ids,
                observation_not_before=observation_not_before,
            )
            observed_gpu_ids = {process.gpu_id for process in processes}
            missing_gpu_ids = [gpu_id for gpu_id in gpu_ids if gpu_id not in observed_gpu_ids]
            if missing_gpu_ids:
                raise BrokerError(
                    "keepalive_process_missing",
                    "fresh collection did not find every occupancy process",
                    status_code=409,
                    details={"gpu_ids": missing_gpu_ids},
                )
            processes_by_gpu: dict[str, list[ProcessObservation]] = defaultdict(list)
            for process in processes:
                processes_by_gpu[process.gpu_id].append(process)
            conflicted_gpu_ids = [
                gpu_id for gpu_id in gpu_ids if len(processes_by_gpu[gpu_id]) != 1
            ]
            if conflicted_gpu_ids:
                raise BrokerError(
                    "keepalive_process_conflict",
                    "fresh collection found additional processes on an occupancy GPU",
                    status_code=409,
                    details={"gpu_ids": conflicted_gpu_ids},
                )
            if confirmed_worker_identities is not None:
                self._validate_keepalive_worker_confirmation(
                    gpu_ids=gpu_ids,
                    processes_by_gpu=processes_by_gpu,
                    confirmed_worker_identities=confirmed_worker_identities,
                )

            now = utcnow()
            revision = self._bump_revision(session, now)
            keepalives: list[dict[str, Any]] = []
            event_ids: list[int] = []
            for gpu, existing_lease in targets:
                if existing_lease is None:
                    lease = Lease(
                        id=secrets.token_hex(16),
                        actor_id=SYSTEM_ACTOR_ID,
                        project_id=SYSTEM_PROJECT_ID,
                        kind="keepalive",
                        task_ref=f"keepalive:{endpoint.id}:{gpu.id}",
                        purpose="ServerPilot idle GPU keepalive",
                        constraints_json=json_dump(
                            {"gpu_count": 1, "endpoint_ids": [endpoint.id], "gpu_ids": [gpu.id]}
                        ),
                        duration_seconds=self._keepalive_ttl_seconds(),
                        state="ACTIVE",
                        issued_at=now,
                        expires_at=None,
                        last_heartbeat_at=now,
                        activated_at=now,
                        released_at=None,
                        release_reason=None,
                        issued_revision=revision,
                    )
                    session.add(lease)
                    session.flush()
                    session.add(
                        LeaseResource(
                            lease_id=lease.id, gpu_id=gpu.id, active=True, released_at=None
                        )
                    )
                else:
                    lease = existing_lease
                    lease.state = "ACTIVE"
                    lease.activated_at = lease.activated_at or now
                    lease.last_heartbeat_at = now
                    lease.expires_at = None
                self._set_keepalive_current(
                    session,
                    gpu.id,
                    "ON",
                    expected_process=processes_by_gpu[gpu.id][0],
                    now=now,
                )
                event = self._audit(
                    session,
                    actor_id=actor.id,
                    action="keepalive.gpu_activated",
                    resource_type="gpu",
                    resource_id=gpu.id,
                    result="success",
                    summary={"lease_id": lease.id, "endpoint_id": endpoint.id},
                    now=now,
                )
                event_ids.append(event.id)
                keepalives.append(self._keepalive_lease_summary(lease, endpoint.id, gpu.id))
            result = {
                "event_ids": event_ids,
                "snapshot_revision": revision,
                "keepalives": keepalives,
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="keepalive.activate_gpus",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    def confirm_keepalive_workers(
        self,
        actor: ActorContext,
        endpoint_id: str,
        gpu_ids: list[str],
        *,
        confirmed_worker_identities: Mapping[str, tuple[int, str]],
        observation_not_before: datetime,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Persist a sealed-helper confirmation after matching fresh collection.

        This is the only path that may rebind a desired keepalive whose live
        worker no longer matches the last stored PID/start identity.  The API
        obtains the identities from the fixed helper protocol and must collect
        after that proof.  This service method then verifies the observed
        process itself before it can rebind the keepalive lease, so an ordinary
        process observation alone can never make a foreign workload available.

        It intentionally shares the activation transaction: a just-started
        worker and a recovered worker both become ``actual=ON`` only after the
        same exact observation checks.
        """

        return self.activate_keepalives(
            actor,
            endpoint_id,
            gpu_ids,
            observation_not_before=observation_not_before,
            idempotency_key=idempotency_key,
            confirmed_worker_identities=confirmed_worker_identities,
        )

    @staticmethod
    def _keepalive_lease_summary(lease: Lease, endpoint_id: str, gpu_id: str) -> dict[str, Any]:
        return {
            "endpoint_id": endpoint_id,
            "gpu_id": gpu_id,
            "enabled": lease.state == "ACTIVE",
            "lease_id": lease.id,
            "state": lease.state,
        }

    def prepare_keepalive_stop(
        self, actor: ActorContext, endpoint_id: str, gpu_id: str
    ) -> dict[str, Any]:
        """Resolve one per-GPU occupancy stop target."""

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            gpu = session.get(GPUDevice, gpu_id)
            if gpu is None or gpu.endpoint_id != endpoint.id:
                raise BrokerError(
                    "keepalive_gpu_mismatch", "GPU does not belong to the endpoint", status_code=409
                )
            lease = self._active_lease_for_gpu(session, gpu.id)
            if lease is None or lease.kind != "keepalive":
                return {
                    "event_id": None,
                    "snapshot_revision": self._revision(session),
                    "keepalive": {
                        "endpoint_id": endpoint.id,
                        "gpu_id": gpu.id,
                        "enabled": False,
                        "lease_id": None,
                        "state": "OFF",
                    },
                }
            return {
                "event_id": None,
                "snapshot_revision": self._revision(session),
                "keepalive": self._keepalive_lease_summary(lease, endpoint.id, gpu.id),
            }

        return self._read(operation)

    def finalize_keepalive_stop(
        self,
        actor: ActorContext,
        endpoint_id: str,
        lease_id: str,
        *,
        observation_not_before: datetime,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        """Release one stopped GPU occupancy worker."""

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            if idempotency_key is not None:
                existing = self._idempotent(
                    session,
                    actor=actor,
                    action="keepalive.finalize_stop_gpu",
                    key=idempotency_key,
                )
                if existing is not None:
                    return existing
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            lease = session.get(Lease, lease_id)
            if lease is None or lease.kind != "keepalive":
                raise BrokerError(
                    "keepalive_not_found", "keepalive lease does not exist", status_code=404
                )
            if lease.state not in {"HELD", "ACTIVE", "CONFLICT", "ORPHANED_BUSY"}:
                raise BrokerError(
                    "keepalive_not_stoppable",
                    "keepalive lease is already terminal",
                    status_code=409,
                )
            resources = self._keepalive_resources(session, lease.id)
            if len(resources) != 1:
                raise BrokerError(
                    "keepalive_gpu_invalid",
                    "keepalive lease has an invalid active resource scope",
                    status_code=409,
                )
            gpus = [session.get(GPUDevice, resource.gpu_id) for resource in resources]
            if any(gpu is None or gpu.endpoint_id != endpoint.id for gpu in gpus):
                raise BrokerError(
                    "keepalive_endpoint_mismatch",
                    "keepalive lease does not belong to this endpoint",
                    status_code=409,
                )
            gpu_ids = [resource.gpu_id for resource in resources]
            processes = self._validate_keepalive_observation(
                session,
                endpoint_id=endpoint.id,
                gpu_ids=gpu_ids,
                observation_not_before=observation_not_before,
            )
            # A sighting stays a current fact for the whole absence grace, so
            # the worker this call just stopped is still on the target's list.
            # Only that worker's own row is settled by the barrier: seen in the
            # post-stop observation means the stop did not take.  Every other
            # process still blocks the release, including one that this single
            # snapshot happened not to list.
            barrier = ensure_utc(observation_not_before)
            expected_key = self._keepalive_expected_process_key(
                session.get(KeepaliveCurrent, gpu_ids[0])
            )
            if any(
                self._process_key(process) != expected_key
                or (_as_utc(process.last_seen_at) or barrier) >= barrier
                for process in processes
            ):
                raise BrokerError(
                    "keepalive_process_still_running",
                    "keepalive ownership remains held while target processes are observed",
                    status_code=409,
                )
            now = utcnow()
            revision = self._bump_revision(session, now)
            lease.state = "RELEASED"
            lease.released_at = now
            lease.release_reason = "keepalive stopped and target GPU observed empty"
            for resource in resources:
                resource.active = False
                resource.released_at = now
            # This is the one validated stop boundary: fresh collection proved
            # the target empty, so retaining the old PID/start identity would
            # make a later keeper restart look foreign.
            #
            # The same proof retires the worker's own sighting. A sighting
            # normally ages out because one listing that leaves a process out
            # is ambiguous -- the probe cannot always see its own namespace.
            # Here it is not ambiguous: ServerPilot asked this exact worker to
            # stop and then watched a complete observation that no longer
            # carries it. Leaving the row to expire on the clock would hold the
            # card out of the pool for minutes after the stop that frees it,
            # which is the whole point of the stop.
            for process in processes:
                process.active = False
            self._set_keepalive_current(
                session,
                gpu_ids[0],
                "OFF",
                clear_expected_process=True,
                now=now,
            )
            event = self._audit(
                session,
                actor_id=actor.id,
                action="keepalive.gpu_stopped",
                resource_type="gpu",
                resource_id=gpu_ids[0],
                result="success",
                summary={"lease_id": lease.id},
                now=now,
            )
            keepalive = self._keepalive_lease_summary(lease, endpoint.id, gpu_ids[0])
            result = {"event_id": event.id, "snapshot_revision": revision, "keepalive": keepalive}
            if idempotency_key is not None:
                self._remember_idempotency(
                    session,
                    actor=actor,
                    action="keepalive.finalize_stop_gpu",
                    key=idempotency_key,
                    response=result,
                    now=now,
                )
            return result

        return self._write(operation)

    def _active_lease_for_gpu(self, session: Session, gpu_id: str) -> Lease | None:
        return session.scalar(
            select(Lease)
            .join(LeaseResource, LeaseResource.lease_id == Lease.id)
            .where(LeaseResource.gpu_id == gpu_id, LeaseResource.active.is_(True))
            .order_by(Lease.issued_at.desc())
            .limit(1)
        )

    def _node_observation_error(self, session: Session, gpu: GPUDevice) -> str | None:
        state = session.get(NodeObservationState, (gpu.endpoint_id, gpu.node_id))
        return state.message or state.error_code if state and state.error_code else None

    def _gpu_state(self, session: Session, gpu: GPUDevice, now: datetime) -> tuple[str, str | None]:
        node_error = self._node_observation_error(session, gpu)
        if node_error:
            return "UNKNOWN_STALE", node_error
        if not gpu.present:
            return "UNKNOWN_STALE", "GPU absent from latest complete endpoint observation"
        telemetry = self._latest_telemetry(session, gpu.id)
        if telemetry is None:
            return "UNKNOWN_RECOVERING", "no fresh telemetry after service start"
        age = (now - (_as_utc(telemetry.observed_at) or now)).total_seconds()
        if age > self.collector.stale_after_seconds:
            return "UNKNOWN_STALE", f"telemetry age {age:.1f}s exceeds stale threshold"
        if telemetry.health.upper() not in {"OK", "HEALTHY"} or gpu.health.upper() not in {
            "OK",
            "HEALTHY",
        }:
            return "UNHEALTHY", telemetry.health
        lease = self._active_lease_for_gpu(session, gpu.id)
        if lease is not None and lease.kind != "workload" and lease.state == "CONFLICT":
            return "CONFLICT", "lease/process attribution conflict"
        if lease is not None and lease.state == "ORPHANED_BUSY":
            return "ORPHANED_BUSY", "lease expired while a compute process remains"
        if lease is not None and lease.kind == "keepalive":
            keepalive_state, keepalive_reason = self._keepalive_gpu_status(session, gpu, lease, now)
            if keepalive_state == "ON":
                return "KEEPALIVE", "per-GPU keepalive is active"
            if keepalive_state == "OFF" and not self._current_processes(session, gpu.id, now):
                return "AVAILABLE", None
            return "CONFLICT", keepalive_reason
        processes = self._current_processes(session, gpu.id, now)
        if processes:
            if lease is not None and lease.kind == "workload":
                return "RUNNING_MANAGED", "compute process observed on assigned GPU"
            return "BUSY_UNMANAGED", "compute process observed; admission blocked"
        if lease is not None:
            return ("HELD" if lease.state == "HELD" else "LEASED_IDLE"), "exclusive lease active"
        from serverpilot.plugins import get_plugin
        endpoint = session.get(Endpoint, gpu.endpoint_id)
        plugin = get_plugin(endpoint.observation_profile) if endpoint else None
        if plugin is not None and "apply" in plugin.capabilities:
            return "SCHEDULER_MANAGED", "resource admission is owned by the provider"
        return "AVAILABLE", None

    @staticmethod
    def _process_key(process: ProcessObservation) -> str:
        started = _as_utc(process.process_started_at)
        assert started is not None
        return f"{process.gpu_id}:{process.pid}:{process.boot_id}:{int(started.timestamp())}"

    @classmethod
    def _process_dict(cls, process: ProcessObservation) -> dict[str, Any]:
        return {
            "pid": process.pid,
            "boot_id": process.boot_id,
            "process_started_at": _iso(process.process_started_at),
            "process_key": cls._process_key(process),
            "username": process.username,
            "executable": process.executable,
            "used_memory_mib": process.used_memory_mib,
            "observations": process.observations,
            "first_seen_at": _iso(process.first_seen_at),
            "last_seen_at": _iso(process.last_seen_at),
        }

    def envelope(self, session: Session, data: Any) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "snapshot_revision": self._revision(session),
            "server_time": _iso(utcnow()),
            "data": data,
        }

    def _resource_node_snapshots(self, session: Session, endpoint: Endpoint,
                                 gpus: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
        hosts = {host.node_id: host for host in session.scalars(select(EndpointTelemetryCurrent).where(
            EndpointTelemetryCurrent.endpoint_id == endpoint.id)).all()}
        states = {state.node_id: state for state in session.scalars(select(NodeObservationState).where(
            NodeObservationState.endpoint_id == endpoint.id)).all()}
        result = []
        from serverpilot.plugins import get_plugin
        plugin = get_plugin(endpoint.observation_profile)
        delegated = plugin is not None and "apply" in plugin.capabilities
        for node_id in sorted(set(hosts) | set(states)):
            if delegated and node_id == "self":
                continue
            host, state = hosts.get(node_id), states.get(node_id)
            at = _as_utc(state.last_success_at) if state else None
            fresh = bool(at and 0 <= (now - at).total_seconds() <= self.collector.stale_after_seconds
                         and state.error_code is None)
            cards = [gpu for gpu in gpus if gpu["node_id"] == node_id and gpu["present"]]
            sampled = [gpu for gpu in cards if gpu["telemetry"] is not None]
            gpu_complete = len(sampled) == len(cards) and bool(cards)
            utils = [gpu["telemetry"]["gpu_utilization_pct"] for gpu in sampled]
            total_vram = sum(gpu["total_vram_mib"] for gpu in sampled)
            last_usage = {
                "gpu_utilization_pct": sum(utils) / len(utils) if gpu_complete and all(x is not None for x in utils) else None,
                "gpu_memory_used_pct": 100 * sum(gpu["telemetry"]["memory_used_mib"] for gpu in sampled) / total_vram if gpu_complete and total_vram else None,
                "cpu_utilization_pct": host.cpu_utilization_pct if host else None,
                "memory_used_pct": self._host_memory_used_pct(host) if host else None,
            }
            # `usage` is what anything may decide from, so a quiet node has none.
            # `last_usage` is only for a person to read, greyed, beside its age.
            usage = last_usage if fresh else dict.fromkeys(last_usage)
            workspace_path = self._endpoint_effective_workspace(session, endpoint)
            result.append({"node_id": node_id, "observed_at": _iso(at), "fresh": fresh,
                "last_attempt_at": _iso(_as_utc(state.last_attempt_at)) if state else None,
                "error_code": state.error_code if state else None, "message": state.message if state else None,
                "host_telemetry": self._host_telemetry_dict(host, workspace_path=workspace_path),
                "gpu_ids": [gpu["id"] for gpu in cards], "usage": usage, "last_usage": last_usage,
                "short_usage": self._short_node_usage(endpoint, node_id, host, sampled, gpu_complete)
                if fresh else None})
        return result

    def _short_node_usage(
        self,
        endpoint: Endpoint,
        node_id: str,
        host: EndpointTelemetryCurrent | None,
        sampled: list[dict[str, Any]],
        gpu_complete: bool,
    ) -> dict[str, Any]:
        """`usage` over the short window: what the server table prints and sorts by."""

        cards = [gpu["telemetry"]["short_average"] for gpu in sampled]
        utils = [card["gpu_utilization_pct"] for card in cards]
        used = [card["memory_used_mib"] for card in cards]
        total_vram = sum(gpu["total_vram_mib"] for gpu in sampled)
        host_average = (
            self._short_window.average(
                ("host", endpoint.id, node_id),
                _as_utc(host.observed_at) or utcnow(),
                {
                    "cpu_utilization_pct": host.cpu_utilization_pct,
                    "memory_used_pct": self._host_memory_used_pct(host),
                },
            )
            if host
            else {}
        )
        return {
            "window_seconds": self._short_window.seconds,
            "gpu_utilization_pct": (
                round(sum(utils) / len(utils), 2) if gpu_complete and all(x is not None for x in utils) else None
            ),
            "gpu_memory_used_pct": (
                round(100 * sum(used) / total_vram, 2)
                if gpu_complete and total_vram and all(x is not None for x in used)
                else None
            ),
            "cpu_utilization_pct": host_average.get("cpu_utilization_pct"),
            "memory_used_pct": host_average.get("memory_used_pct"),
        }

    def snapshot(
        self,
        actor: ActorContext,
        *,
        compact: bool = False,
        endpoint_id: str | None = None,
        state: str | None = None,
        only_available: bool = False,
        job_scope: Literal["none", "active", "recent"] = "recent",
    ) -> dict[str, Any]:
        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            groups = self._server_groups_by_id(session)
            endpoints = session.scalars(select(Endpoint).order_by(Endpoint.id)).all()
            from serverpilot.plugins import get_plugin
            delegated_ids = {endpoint.id for endpoint in endpoints
                if (plugin := get_plugin(endpoint.observation_profile)) is not None and "apply" in plugin.capabilities}
            provider_states = {
                provider_state.endpoint_id: provider_state
                for provider_state in session.scalars(
                    select(ProviderState).where(ProviderState.provider == "raw-ssh")
                ).all()
                if provider_state.endpoint_id is not None
            }
            visible_endpoints = [
                endpoint
                for endpoint in endpoints
                if endpoint_id is None or endpoint.id == endpoint_id
            ]
            visible_ids = {endpoint.id for endpoint in visible_endpoints}
            host_telemetry_by_endpoint = (
                {
                    item.endpoint_id: item
                    for item in session.scalars(
                        select(EndpointTelemetryCurrent).where(
                            EndpointTelemetryCurrent.endpoint_id.in_(visible_ids),
                            EndpointTelemetryCurrent.node_id == "self",
                        )
                    ).all()
                }
                if visible_ids
                else {}
            )
            recent_host_telemetry_samples_by_endpoint: dict[
                str, list[EndpointTelemetryCurrent | EndpointTelemetrySnapshot]
            ] = defaultdict(list)
            if visible_ids:
                recent_cutoff = now - timedelta(seconds=TELEMETRY_RECENT_AVERAGE_WINDOW_SECONDS)
                for sample in session.scalars(
                    select(EndpointTelemetrySnapshot)
                    .where(
                        EndpointTelemetrySnapshot.endpoint_id.in_(visible_ids),
                        EndpointTelemetrySnapshot.node_id == "self",
                        EndpointTelemetrySnapshot.observed_at >= recent_cutoff,
                    )
                    .order_by(
                        EndpointTelemetrySnapshot.endpoint_id,
                        EndpointTelemetrySnapshot.observed_at,
                        EndpointTelemetrySnapshot.id,
                    )
                ).all():
                    recent_host_telemetry_samples_by_endpoint[sample.endpoint_id].append(sample)
                for host_endpoint_id, current in host_telemetry_by_endpoint.items():
                    observed_at = _as_utc(current.observed_at)
                    samples = recent_host_telemetry_samples_by_endpoint[host_endpoint_id]
                    last_observed_at = _as_utc(samples[-1].observed_at) if samples else None
                    if (
                        observed_at is not None
                        and observed_at >= recent_cutoff
                        and (last_observed_at is None or observed_at > last_observed_at)
                    ):
                        samples.append(current)
            endpoint_gpus = (
                session.scalars(
                    select(GPUDevice)
                    .where(GPUDevice.endpoint_id.in_(visible_ids))
                    .order_by(GPUDevice.endpoint_id, GPUDevice.gpu_index)
                ).all()
                if visible_ids
                else []
            )
            gpus = [gpu for gpu in endpoint_gpus if gpu.present]
            absent_gpu_ids = [gpu.id for gpu in endpoint_gpus if not gpu.present]
            gpu_ids = {gpu.id for gpu in gpus}
            gpu_counts: dict[str, int] = defaultdict(int)
            for gpu in gpus:
                gpu_counts[gpu.endpoint_id] += 1

            telemetry_by_gpu: dict[str, TelemetryCurrent | TelemetrySnapshot] = {}
            current_telemetry_by_gpu: dict[str, TelemetryCurrent] = {}
            if gpu_ids:
                current_telemetry_by_gpu = {
                    item.gpu_id: item
                    for item in session.scalars(
                        select(TelemetryCurrent).where(TelemetryCurrent.gpu_id.in_(gpu_ids))
                    ).all()
                }
                telemetry_by_gpu.update(current_telemetry_by_gpu)
                missing = gpu_ids.difference(telemetry_by_gpu)
                if missing:
                    latest_ids = (
                        select(func.max(TelemetrySnapshot.id))
                        .where(TelemetrySnapshot.gpu_id.in_(missing))
                        .group_by(TelemetrySnapshot.gpu_id)
                    )
                    telemetry_by_gpu.update(
                        {
                            item.gpu_id: item
                            for item in session.scalars(
                                select(TelemetrySnapshot).where(
                                    TelemetrySnapshot.id.in_(latest_ids)
                                )
                            ).all()
                        }
                    )

            recent_telemetry_samples_by_gpu: dict[
                str, list[TelemetryCurrent | TelemetrySnapshot]
            ] = defaultdict(list)
            if gpu_ids:
                recent_cutoff = now - timedelta(seconds=TELEMETRY_RECENT_AVERAGE_WINDOW_SECONDS)
                for sample in session.scalars(
                    select(TelemetrySnapshot)
                    .where(
                        TelemetrySnapshot.gpu_id.in_(gpu_ids),
                        TelemetrySnapshot.observed_at >= recent_cutoff,
                    )
                    .order_by(
                        TelemetrySnapshot.gpu_id,
                        TelemetrySnapshot.observed_at,
                        TelemetrySnapshot.id,
                    )
                ).all():
                    recent_telemetry_samples_by_gpu[sample.gpu_id].append(sample)
                for gpu_id, current in current_telemetry_by_gpu.items():
                    observed_at = _as_utc(current.observed_at)
                    samples = recent_telemetry_samples_by_gpu[gpu_id]
                    last_observed_at = _as_utc(samples[-1].observed_at) if samples else None
                    if (
                        observed_at is not None
                        and observed_at >= recent_cutoff
                        and (last_observed_at is None or observed_at > last_observed_at)
                    ):
                        samples.append(current)

            processes_by_gpu: dict[str, list[ProcessObservation]] = defaultdict(list)
            if gpu_ids:
                for process in session.scalars(
                    select(ProcessObservation)
                    .where(
                        ProcessObservation.gpu_id.in_(gpu_ids),
                        ProcessObservation.active.is_(True),
                    )
                    .order_by(ProcessObservation.gpu_id, ProcessObservation.pid)
                ).all():
                    processes_by_gpu[process.gpu_id].append(process)

            all_leases = session.scalars(
                select(Lease)
                .where(Lease.state.in_(ACTIVE_LEASE_STATES))
                .order_by(Lease.issued_at.desc())
            ).all()
            visible_leases = [lease for lease in all_leases if lease.kind != "keepalive"]
            lease_by_id = {lease.id: lease for lease in all_leases}
            lease_ids = set(lease_by_id)
            resources_by_lease: dict[str, list[LeaseResource]] = defaultdict(list)
            lease_by_gpu: dict[str, Lease] = {}
            bindings_by_lease: dict[str, list[WorkloadBinding]] = defaultdict(list)
            if lease_ids:
                for resource in session.scalars(
                    select(LeaseResource)
                    .where(LeaseResource.lease_id.in_(lease_ids))
                    .order_by(LeaseResource.gpu_id)
                ).all():
                    resources_by_lease[resource.lease_id].append(resource)
                    if resource.active:
                        lease_by_gpu[resource.gpu_id] = lease_by_id[resource.lease_id]
                for binding in session.scalars(
                    select(WorkloadBinding).where(WorkloadBinding.lease_id.in_(lease_ids))
                ).all():
                    bindings_by_lease[binding.lease_id].append(binding)

            lease_payloads = {
                lease.id: self._lease_dict(
                    session,
                    lease,
                    resources=resources_by_lease[lease.id],
                    bindings=bindings_by_lease[lease.id],
                )
                for lease in all_leases
            }
            endpoint_payloads: list[dict[str, Any]] = []
            plugin_capacity_values = {
                fact.endpoint_id: fact.plugin_capacity_json
                for fact in session.scalars(select(EndpointObservationFact)).all()
            }

            def endpoint_snapshot(endpoint: Endpoint) -> dict[str, Any]:
                provider_state = provider_states.get(endpoint.id)
                capacity = self._decode_plugin_capacity(plugin_capacity_values.get(endpoint.id)) or {}
                capacity_at = _external_datetime(capacity.get("observed_at"))
                capacity_fresh = capacity_at is not None and 0 <= (now - capacity_at).total_seconds() <= self.collector.stale_after_seconds
                freshness = self._freshness(provider_state, now)
                if (
                    freshness.error_detail == "incomplete endpoint observation"
                    and gpu_counts[endpoint.id] == 0
                    and endpoint.expected_gpu_count is None
                    and host_telemetry_by_endpoint.get(endpoint.id) is not None
                ):
                    # A host-only probe remains useful and healthy even when
                    # NVIDIA runtime data is unavailable.  Keepalive-enabled
                    # GPU endpoints still require a complete observation.
                    monitor_status = "ONLINE"
                else:
                    monitor_status = freshness.status
                endpoint_dict = self._endpoint_dict(
                    endpoint,
                    scheduler_capacity=(
                        {key: value for key, value in capacity.items() if key != "nodes"}
                        if freshness.fresh and capacity_fresh
                        else None
                    ),
                    server_groups=groups,
                )
                host_telemetry = host_telemetry_by_endpoint.get(endpoint.id) if endpoint.id not in delegated_ids else None
                host_telemetry_payload = self._host_telemetry_dict(
                    host_telemetry, workspace_path=endpoint_dict.get("workspace_path")
                )
                if host_telemetry_payload is not None:
                    host_telemetry_payload["recent_average"] = self._recent_host_telemetry_average(
                        recent_host_telemetry_samples_by_endpoint[endpoint.id]
                    )
                return {
                    **endpoint_dict,
                    # Filled from the final per-GPU projection below, so a
                    # busy sibling GPU never invalidates an independent
                    # keepalive worker.
                    "keepalive": self._keepalive_aggregate(endpoint, (), eligible_idle_gpu_count=0),
                    "connection": self._connection_dict(session, endpoint),
                    "nodes": [{**node, "gpu_name": capacity.get("gpu_name")} for node in capacity.get("nodes", [])],
                    "nodes_observed_at": _iso(capacity_at),
                    "external_allocations": self._external_allocations(session, endpoint.id),
                    "host_telemetry": host_telemetry_payload,
                    "monitor": {
                        "status": monitor_status,
                        "gpu_count": gpu_counts[endpoint.id],
                        "absent_gpu_count": sum(
                            1
                            for gpu in endpoint_gpus
                            if gpu.endpoint_id == endpoint.id and not gpu.present
                        ),
                        "last_success_at": _iso(freshness.observed_at),
                        "last_attempt_at": _iso(freshness.attempted_at),
                        # Age is computed here, against the clock that wrote the
                        # timestamp, so a client never subtracts two clocks to
                        # decide how stale a host is.
                        "last_success_age_seconds": (
                            None
                            if freshness.age_seconds is None
                            else round(freshness.age_seconds, 1)
                        ),
                        "stale_after_seconds": freshness.stale_after_seconds,
                        # The closed code is what a client reads. The free text
                        # beside it is detail for a log line or a tooltip.
                        "error_code": freshness.error_code,
                        "last_error": freshness.error_detail,
                    },
                }

            endpoint_payloads = [endpoint_snapshot(endpoint) for endpoint in visible_endpoints]

            def derive_state(gpu: GPUDevice) -> tuple[str, str | None]:
                node_error = self._node_observation_error(session, gpu)
                if node_error:
                    return "UNKNOWN_STALE", node_error
                if not gpu.present:
                    return "UNKNOWN_STALE", "GPU absent from latest complete endpoint observation"
                telemetry = telemetry_by_gpu.get(gpu.id)
                if telemetry is None:
                    return "UNKNOWN_RECOVERING", "no fresh telemetry after service start"
                age = (now - (_as_utc(telemetry.observed_at) or now)).total_seconds()
                if age > self.collector.stale_after_seconds:
                    return "UNKNOWN_STALE", f"telemetry age {age:.1f}s exceeds stale threshold"
                if telemetry.health.upper() not in {"OK", "HEALTHY"} or gpu.health.upper() not in {
                    "OK",
                    "HEALTHY",
                }:
                    return "UNHEALTHY", telemetry.health
                lease = lease_by_gpu.get(gpu.id)
                if lease is not None and lease.kind != "workload" and lease.state == "CONFLICT":
                    return "CONFLICT", "lease/process attribution conflict"
                if lease is not None and lease.state == "ORPHANED_BUSY":
                    return "ORPHANED_BUSY", "lease expired while a compute process remains"
                if lease is not None and lease.kind == "keepalive":
                    keepalive_state, keepalive_reason = self._keepalive_gpu_status(
                        session, gpu, lease, now
                    )
                    if keepalive_state == "ON":
                        return "KEEPALIVE", "occupancy is active"
                    if keepalive_state == "OFF" and not processes_by_gpu[gpu.id]:
                        return "AVAILABLE", None
                    return "CONFLICT", keepalive_reason
                processes = processes_by_gpu[gpu.id]
                if processes:
                    if lease is not None and lease.kind == "workload":
                        return "RUNNING_MANAGED", "compute process observed on assigned GPU"
                    return "BUSY_UNMANAGED", "compute process observed; admission blocked"
                if lease is not None:
                    return (
                        "HELD" if lease.state == "HELD" else "LEASED_IDLE"
                    ), "exclusive lease active"
                if gpu.endpoint_id in delegated_ids:
                    return "SCHEDULER_MANAGED", "resource admission is owned by the provider"
                return "AVAILABLE", None

            gpu_payloads: list[dict[str, Any]] = []
            for gpu in gpus:
                telemetry = telemetry_by_gpu.get(gpu.id)
                telemetry_payload = self._telemetry_dict(telemetry)
                if telemetry_payload is not None:
                    telemetry_payload["recent_average"] = self._recent_telemetry_average(
                        gpu,
                        recent_telemetry_samples_by_gpu[gpu.id],
                    )
                    telemetry_payload["short_average"] = self._short_telemetry_average(gpu, telemetry)
                processes = processes_by_gpu[gpu.id]
                lease = lease_by_gpu.get(gpu.id)
                if telemetry_payload is not None and lease is not None and lease.kind == "workload":
                    # A holder may only be shown its own load. The plain window
                    # starts ten minutes ago, so a card claimed a moment ago
                    # reported the previous holder's work — or ServerPilot's own
                    # keepalive hold — as the caller's, and an agent sizing a
                    # batch from it would size it against somebody else's job.
                    lease_started = _as_utc(lease.issued_at) or recent_cutoff
                    telemetry_payload["lease_recent_average"] = self._recent_telemetry_average(
                        gpu,
                        [
                            sample
                            for sample in recent_telemetry_samples_by_gpu[gpu.id]
                            if (_as_utc(sample.observed_at) or now) >= lease_started
                        ],
                    )
                gpu_state, reason = derive_state(gpu)
                keepalive_state, keepalive_reason = self._keepalive_gpu_status(
                    session, gpu, lease, now
                )
                endpoint = next(item for item in visible_endpoints if item.id == gpu.endpoint_id)
                keepalive_state, keepalive_reason = self._policy_keepalive_status(
                    endpoint,
                    gpu_state,
                    keepalive_state,
                    keepalive_reason,
                )
                cooldown_remaining_seconds = (
                    math.ceil(
                        self._workload_release_cooldown_remaining_seconds(session, gpu.id, now)
                    )
                    if (
                        endpoint.keepalive_policy == "idle_keepalive"
                        and endpoint.keepalive_adapter_id is not None
                        and gpu_state == "AVAILABLE"
                    )
                    else 0
                )
                payload = {
                    "id": gpu.id,
                    "endpoint_id": gpu.endpoint_id,
                    "node_id": gpu.node_id,
                    "gpu_uuid": gpu.gpu_uuid,
                    "gpu_index": gpu.gpu_index,
                    "cuda_ordinal": gpu.cuda_ordinal,
                    "name": gpu.name,
                    "total_vram_mib": gpu.total_vram_mib,
                    "compute_capability": gpu.compute_capability,
                    "allocation_kind": "delegated" if endpoint.id in delegated_ids else "direct",
                    "labels": json_load(gpu.labels_json),
                    "health": gpu.health,
                    "present": gpu.present,
                    "state": gpu_state,
                    "state_reason": reason,
                    "first_seen_at": _iso(gpu.first_seen_at),
                    "last_seen_at": _iso(gpu.last_seen_at),
                    "absent_at": _iso(gpu.absent_at),
                    "telemetry": telemetry_payload,
                    "processes": [self._process_dict(process) for process in processes],
                    "lease": (
                        lease_payloads.get(lease.id)
                        if lease is not None and lease.kind != "keepalive"
                        else None
                    ),
                    "keepalive": {
                        "configured": endpoint.keepalive_adapter_id is not None,
                        "policy": endpoint.keepalive_policy,
                        "desired": (
                            "ON" if endpoint.keepalive_policy == "idle_keepalive" else "OFF"
                        ),
                        "actual": keepalive_state,
                        "state": keepalive_state,
                        "reason": keepalive_reason,
                        "lease_id": (
                            lease.id if lease is not None and lease.kind == "keepalive" else None
                        ),
                        **(
                            {"cooldown_remaining_seconds": cooldown_remaining_seconds}
                            if cooldown_remaining_seconds > 0
                            else {}
                        ),
                    },
                }
                gpu_payloads.append(payload)

            endpoint_monitor_by_id = {
                endpoint["id"]: endpoint["monitor"]["status"] for endpoint in endpoint_payloads
            }
            for payload in gpu_payloads:
                payload.update(
                    self._gpu_public_projection(
                        payload,
                        monitor_status=endpoint_monitor_by_id[payload["endpoint_id"]],
                    )
                )

            queue_order = self._queue_order(session)
            free_by_host = Counter(
                gpu["endpoint_id"] for gpu in gpu_payloads if gpu["present"] and gpu["publicly_available"]
            )
            allocatable = self._outside_queue_capacity(session, free_by_host, queue_order)
            endpoint_by_id = {endpoint.id: endpoint for endpoint in visible_endpoints}
            for endpoint_payload in endpoint_payloads:
                endpoint_id_value = endpoint_payload["id"]
                endpoint = endpoint_by_id[endpoint_id_value]
                if endpoint_id_value not in delegated_ids:
                    endpoint_payload["largest_allocatable_block"] = allocatable[endpoint_id_value]
                endpoint_gpu_payloads = [
                    item for item in gpu_payloads if item["endpoint_id"] == endpoint_id_value
                ]
                endpoint_payload["resource_nodes"] = self._resource_node_snapshots(
                    session, endpoint, endpoint_gpu_payloads, now)
                endpoint_payload["keepalive"] = self._keepalive_aggregate(
                    endpoint,
                    [
                        {
                            "gpu_id": item["id"],
                            "state": item["keepalive"]["state"],
                            "reason": item["keepalive"]["reason"],
                        }
                        for item in endpoint_gpu_payloads
                    ],
                    eligible_idle_gpu_count=(
                        sum(
                            item["state"] == "AVAILABLE"
                            and item["keepalive"].get("cooldown_remaining_seconds", 0) == 0
                            for item in endpoint_gpu_payloads
                        )
                        if (
                            endpoint.keepalive_policy == "idle_keepalive"
                            and endpoint.keepalive_adapter_id is not None
                        )
                        else 0
                    ),
                    cooldown_remaining_seconds=max(
                        (
                            item["keepalive"].get("cooldown_remaining_seconds", 0)
                            for item in endpoint_gpu_payloads
                        ),
                        default=0,
                    ),
                )

            running_lease_ids = {
                item["lease"]["id"]
                for item in gpu_payloads
                if item["state"] == "RUNNING_MANAGED" and item["lease"] is not None
            }
            # "No process right now" is what release-empty already proves, and
            # it is not the same as "this lease is finished": a job between two
            # batches looks exactly like one that ended. Publishing when a
            # process was last seen lets whoever is about to clear a lease see
            # that difference. It is read-only and never gates the release --
            # a gate here would wedge the very leases this path exists to
            # recover, whose resources stop being timestamped once they leave
            # the states that update them.
            last_process_by_lease: dict[str, datetime | None] = defaultdict(lambda: None)
            # Deliberately not the current-process set: the moment this matters
            # is the moment a lease looks empty, and a process that has gone is
            # exactly the one whose timing has to survive. The bound is when
            # each process was *first seen*, not last seen: only a process that
            # appeared after the cards were handed over can be this holder's, and
            # a card is routinely re-let seconds after its previous job -- or
            # after ServerPilot's own keepalive worker -- stopped. Its reported
            # start time cannot answer this: that is the server's clock, and
            # the lease's is this machine's.
            own_processes = [
                and_(
                    ProcessObservation.gpu_id == gpu_id,
                    ProcessObservation.first_seen_at >= started,
                )
                for gpu_id, lease in lease_by_gpu.items()
                if (started := _as_utc(lease.issued_at)) is not None
            ]
            if own_processes:
                for gpu_id, last_seen in session.execute(
                    select(
                        ProcessObservation.gpu_id,
                        func.max(ProcessObservation.last_seen_at),
                    )
                    .where(or_(*own_processes))
                    .group_by(ProcessObservation.gpu_id)
                ).all():
                    lease = lease_by_gpu.get(gpu_id)
                    seen = _as_utc(last_seen)
                    if lease is None or seen is None:
                        continue
                    known = last_process_by_lease[lease.id]
                    if known is None or seen > known:
                        last_process_by_lease[lease.id] = seen
            # Whether a person may clear a lease by hand is the broker's answer,
            # published next to the facts it is drawn from. The App used to
            # derive it from GPU states, which reads a claim between two batches
            # of shards as finished; `manual_release.blocked_reason` is the very
            # error code the release would raise, so the button and the 409
            # cannot drift apart.
            gpu_endpoint_by_id = {gpu.id: gpu.endpoint_id for gpu in endpoint_gpus}
            unreachable_by_endpoint: dict[str, bool] = {}

            def lease_endpoints_unreachable(lease_resources: list[LeaseResource]) -> bool:
                owning_endpoints = {
                    owner
                    for resource in lease_resources
                    if resource.active
                    and (owner := gpu_endpoint_by_id.get(resource.gpu_id)) is not None
                }
                if not owning_endpoints:
                    return False
                for owner in owning_endpoints:
                    if owner not in unreachable_by_endpoint:
                        unreachable_by_endpoint[owner] = self._endpoint_is_unreachable(
                            session, owner, now
                        )
                return all(unreachable_by_endpoint[owner] for owner in owning_endpoints)

            for lease_id, payload in lease_payloads.items():
                lease_resources = resources_by_lease[lease_id]
                payload["runtime_state"] = (
                    "RUNNING" if lease_id in running_lease_ids else "ASSIGNED"
                )
                delegated = [item for item in payload["allocations"] if item["provider_id"] != "builtin"]
                if delegated:
                    known = all(item["workload_fresh"] for item in delegated)
                    running = any(location.get("running_process_count", 0) for item in delegated
                                  for location in item["locations"])
                    payload["runtime_state"] = "UNKNOWN" if not known else "RUNNING" if running else "ASSIGNED"
                payload["last_process_observed_at"] = _iso(last_process_by_lease[lease_id])
                owner = lease_by_id[lease_id].owner_session_id or ""
                payload["job_id"] = (
                    owner.removeprefix(JOB_LEASE_OWNER_PREFIX)
                    if owner.startswith(JOB_LEASE_OWNER_PREFIX) else None
                )
                payload["queue_server_id"] = (
                    owner.removeprefix(QUEUE_LEASE_OWNER_PREFIX)
                    if owner.startswith(QUEUE_LEASE_OWNER_PREFIX) else None
                )
                payload["manual_release"] = self._manual_release_verdict(
                    session,
                    lease_by_id[lease_id],
                    lease_resources,
                    processes_by_gpu,
                    now,
                    endpoint_unreachable=lease_endpoints_unreachable(lease_resources),
                )

            all_gpu_payloads = gpu_payloads
            counts = defaultdict(int)
            for gpu in all_gpu_payloads:
                counts[gpu["state"]] += 1
            workload_claimed_gpu_count = sum(item["lease"] is not None for item in all_gpu_payloads)
            keepalive_owned_gpu_count = sum(
                item["keepalive"]["lease_id"] is not None for item in all_gpu_payloads
            )
            claimed_states = {
                "HELD",
                "LEASED_IDLE",
                "RUNNING_MANAGED",
                "ORPHANED_BUSY",
                "CONFLICT",
            }
            abnormal_states = {
                "UNKNOWN_RECOVERING",
                "UNKNOWN_STALE",
                "UNHEALTHY",
                "CONFLICT",
                "ORPHANED_BUSY",
            }
            endpoint_attention_statuses = {"ERROR", "STALE"}
            endpoint_attention_status_counts: dict[str, int] = defaultdict(int)
            for endpoint in endpoint_payloads:
                status = endpoint["monitor"]["status"]
                if status in endpoint_attention_statuses:
                    endpoint_attention_status_counts[status] += 1
            gpu_attention_states = abnormal_states | {"BUSY_UNMANAGED"}
            gpu_attention_state_counts = {
                state: counts[state] for state in sorted(gpu_attention_states) if counts[state]
            }
            attention_endpoint_count = sum(endpoint_attention_status_counts.values())
            attention_gpu_count = sum(gpu_attention_state_counts.values())
            summary = {
                "online_servers": sum(
                    endpoint["monitor"]["status"] == "ONLINE" for endpoint in endpoint_payloads
                ),
                "total_servers": len(endpoint_payloads),
                "total_gpus": len(all_gpu_payloads),
                "available_gpus": sum(
                    self._gpu_payload_is_publicly_available(item) for item in all_gpu_payloads
                ),
                "busy_gpus": counts["BUSY_UNMANAGED"] + counts["RUNNING_MANAGED"],
                "claimed_gpus": sum(
                    item["state"] in claimed_states
                    and not self._gpu_payload_is_publicly_available(item)
                    for item in all_gpu_payloads
                ),
                "workload_claimed_gpus": workload_claimed_gpu_count,
                "keepalive_owned_gpus": keepalive_owned_gpu_count,
                "verified_keepalive_gpus": counts["KEEPALIVE"],
                "abnormal_gpus": sum(counts[item] for item in abnormal_states),
                "attention": {
                    "endpoint_count": attention_endpoint_count,
                    "endpoint_status_counts": dict(
                        sorted(endpoint_attention_status_counts.items())
                    ),
                    "gpu_count": attention_gpu_count,
                    "absent_gpu_count": len(absent_gpu_ids),
                    "gpu_state_counts": gpu_attention_state_counts,
                    "unmanaged_gpu_count": counts["BUSY_UNMANAGED"],
                    "total_resource_count": attention_endpoint_count
                    + attention_gpu_count
                    + len(absent_gpu_ids),
                },
            }
            if not absent_gpu_ids:
                summary["attention"].pop("absent_gpu_count")
            ages = [
                max(0.0, (now - (_as_utc(item.observed_at) or now)).total_seconds())
                for item in telemetry_by_gpu.values()
            ]

            requested_state = "AVAILABLE" if only_available else state.upper() if state else None
            if requested_state == "AVAILABLE":
                gpu_payloads = [
                    item for item in gpu_payloads if self._gpu_payload_is_publicly_available(item)
                ]
            elif requested_state:
                gpu_payloads = [item for item in gpu_payloads if item["state"] == requested_state]
            if compact:
                gpu_payloads = [
                    {
                        "id": item["id"],
                        "endpoint_id": item["endpoint_id"],
                        "gpu_index": item["gpu_index"],
                        "name": item["name"],
                        "total_vram_mib": item["total_vram_mib"],
                        "state": item["state"],
                        "state_reason": item["state_reason"],
                        "publicly_available": item["publicly_available"],
                        "public_status": item["public_status"],
                        "telemetry": (
                            {
                                "observed_at": item["telemetry"]["observed_at"],
                                "memory_used_mib": item["telemetry"]["memory_used_mib"],
                                "memory_free_mib": item["telemetry"]["memory_free_mib"],
                                "gpu_utilization_pct": item["telemetry"]["gpu_utilization_pct"],
                                "temperature_c": item["telemetry"]["temperature_c"],
                            }
                            if item["telemetry"]
                            else None
                        ),
                        "process_count": len(item["processes"]),
                        "owner": item["lease"]["actor_id"] if item["lease"] else None,
                        "task_ref": item["lease"]["task_ref"] if item["lease"] else None,
                        "expires_at": item["lease"]["expires_at"] if item["lease"] else None,
                    }
                    for item in gpu_payloads
                ]

            visible_gpu_ids = {gpu.id for gpu in endpoint_gpus}

            endpoint_payload_by_id = {item["id"]: item for item in endpoint_payloads}
            direct_commitments_by_endpoint = self._endpoint_commitment_usage(session)
            host_capacity_payloads: list[dict[str, Any]] = []
            for endpoint in visible_endpoints:
                telemetry = host_telemetry_by_endpoint.get(endpoint.id)
                endpoint_payload = endpoint_payload_by_id[endpoint.id]
                monitor_status = endpoint_payload["monitor"]["status"]
                observed_at = _as_utc(telemetry.observed_at) if telemetry is not None else None
                telemetry_stale = (
                    telemetry is None
                    or observed_at is None
                    or now - observed_at
                    > timedelta(seconds=self.collector.stale_after_seconds)
                )
                direct_cpu, direct_memory = direct_commitments_by_endpoint.get(
                    endpoint.id, (0.0, 0)
                )
                # `_host_capacity` owns what this endpoint may actually use.
                # Reading `cpu_count`/`load_1m` here would describe the whole
                # node, which is a different machine than a container endpoint.
                capacity = self._host_capacity(telemetry) if telemetry is not None else None
                if capacity is None:
                    available_cpu = None
                    available_memory = None
                else:
                    observed_cpu = capacity["cpu_available_cores"]
                    available_cpu = (
                        None if observed_cpu is None else max(0.0, observed_cpu - direct_cpu)
                    )
                    available_memory = max(
                        0,
                        capacity["memory_available_mib"] - direct_memory,
                    )
                monitor_reason = {
                    "PENDING": "no successful collector observation",
                    "STALE": "collector success is stale",
                }.get(monitor_status)
                if monitor_status == "ERROR":
                    monitor_reason = (
                        endpoint_payload["monitor"].get("last_error")
                        or "collector has no successful observation"
                    )
                admission_state = "available"
                admission_reason = None
                if monitor_status != "ONLINE":
                    admission_state = "blocked"
                    admission_reason = monitor_reason or monitor_status.lower()
                elif telemetry_stale:
                    admission_state = "blocked"
                    admission_reason = "host telemetry is stale"
                elif available_cpu is None:
                    admission_state = "blocked"
                    admission_reason = "this endpoint's own CPU share is not observable yet"
                elif available_cpu == 0 and available_memory == 0:
                    admission_state = "blocked"
                    admission_reason = "no uncommitted CPU or memory capacity"
                host_capacity_payloads.append(
                    {
                        "provider": None,
                        "unit": None,
                        "endpoint": self._endpoint_dict(endpoint, server_groups=groups),
                        "monitor_status": monitor_status,
                        "admission_state": admission_state,
                        "admission_reason": admission_reason,
                        "telemetry": self._host_telemetry_dict(telemetry),
                        "capacity": {
                            "total_cpu_cores": capacity["cpu_cores"] if capacity else None,
                            "observed_available_cpu_cores": round(
                                capacity["cpu_available_cores"], 1
                            )
                            if capacity and capacity["cpu_available_cores"] is not None
                            else None,
                            "available_cpu_cores": round(available_cpu, 1)
                            if available_cpu is not None
                            else None,
                            "total_memory_mib": capacity["memory_total_mib"] if capacity else None,
                            "observed_available_memory_mib": capacity["memory_available_mib"]
                            if capacity
                            else None,
                            "available_memory_mib": available_memory,
                            "committed_cpu_cores": round(direct_cpu, 1),
                            "committed_memory_mib": direct_memory,
                            "direct_lease_cpu_cores": round(direct_cpu, 1),
                            "direct_lease_memory_mib": direct_memory,
                        },
                    }
                )

            pending_allocations = []
            for item in session.scalars(select(ResourceAllocation).where(
                ResourceAllocation.lease_id.is_(None),
                ResourceAllocation.endpoint_id.in_(visible_ids),
                ResourceAllocation.state.in_(["applying", "unconfirmed", "active", "release_pending"]),
            )):
                request = json_load(item.request_json)
                if actor.is_admin or item.actor_id == actor.id or request.get("project_id") in actor.project_ids:
                    pending_allocations.append({**self._allocation_dict(item, now), "request": request})

            visible_lease_payloads = [
                lease_payloads[lease.id]
                for lease in visible_leases
                if any(
                    resource.active and resource.gpu_id in visible_gpu_ids
                    for resource in resources_by_lease[lease.id]
                ) or any(item["endpoint_id"] in visible_ids and item["provider_id"] != "builtin"
                         for item in lease_payloads[lease.id]["allocations"])
            ]
            resource_usage_revision = str(self._revision(session))
            active_host_capacity = [
                card for card in host_capacity_payloads if card["admission_state"] == "available"
            ]
            resource_projection = {
                "capacity": {
                    "gpu_count": len(all_gpu_payloads),
                    "cpu_cores": round(
                        sum(
                            card["capacity"]["total_cpu_cores"] or 0.0
                            for card in host_capacity_payloads
                        ),
                        1,
                    ),
                    "memory_mib": sum(
                        card["capacity"]["total_memory_mib"] or 0 for card in host_capacity_payloads
                    ),
                    "vram_mib": sum(gpu["total_vram_mib"] for gpu in all_gpu_payloads),
                },
                "used": {
                    "gpu_count": counts["BUSY_UNMANAGED"] + counts["RUNNING_MANAGED"],
                    # Used is total minus what the resolver says is still free,
                    # so it stays on the same scope as the capacity above; the
                    # machine-wide load average would not.  An endpoint whose
                    # free share is not observable counts as fully used.
                    "cpu_cores": round(
                        sum(
                            max(
                                0.0,
                                (card["capacity"]["total_cpu_cores"] or 0.0)
                                - (card["capacity"]["observed_available_cpu_cores"] or 0.0),
                            )
                            for card in host_capacity_payloads
                        ),
                        1,
                    ),
                    "memory_mib": sum(
                        max(
                            0,
                            (card["capacity"]["total_memory_mib"] or 0)
                            - (card["capacity"]["observed_available_memory_mib"] or 0),
                        )
                        for card in host_capacity_payloads
                    ),
                    "vram_mib": sum(
                        (gpu["telemetry"] or {}).get("memory_used_mib") or 0
                        for gpu in all_gpu_payloads
                    ),
                },
                "claimed": {
                    "gpu_count": summary["claimed_gpus"],
                    "cpu_cores": round(
                        sum(
                            card["capacity"]["committed_cpu_cores"] or 0.0
                            for card in host_capacity_payloads
                        ),
                        1,
                    ),
                    "memory_mib": sum(
                        card["capacity"]["committed_memory_mib"] or 0
                        for card in host_capacity_payloads
                    ),
                    "lease_count": len(visible_lease_payloads),
                    "claim_count": 0,
                },
                "available": {
                    "gpu_count": summary["available_gpus"],
                    "cpu_cores": round(
                        sum(
                            card["capacity"]["available_cpu_cores"] or 0.0
                            for card in active_host_capacity
                        ),
                        1,
                    ),
                    "memory_mib": sum(
                        card["capacity"]["available_memory_mib"] or 0
                        for card in active_host_capacity
                    ),
                    "host_capacity_units": len(active_host_capacity),
                },
                "attention": summary["attention"],
                "semantics": {
                    "available_is_authoritative": True,
                    "used_and_claimed_may_overlap": True,
                    "fail_closed_states": [
                        "BUSY_UNMANAGED",
                        "CONFLICT",
                        "MAINTENANCE",
                        "ORPHANED_BUSY",
                        "UNKNOWN_RECOVERING",
                        "UNKNOWN_STALE",
                        "UNHEALTHY",
                    ],
                },
            }

            data = {
                "summary": summary,
                "resource_projection": resource_projection,
                "data_age_seconds": round(max(ages), 1) if ages else None,
                "endpoints": endpoint_payloads,
                "server_groups": [
                    self._project_server_group(
                        group,
                        endpoints=visible_endpoints,
                        gpu_payloads=all_gpu_payloads,
                        endpoint_payloads=endpoint_payloads,
                    )
                    for group in groups.values()
                    if endpoint_id is None
                    or any(endpoint.server_group_id == group.id for endpoint in visible_endpoints)
                ],
                "gpus": gpu_payloads,
                "absent_gpu_ids": absent_gpu_ids,
                "leases": visible_lease_payloads,
                "pending_allocations": pending_allocations,
                "jobs": [
                    view for view in self._listed_jobs(
                        session, actor, now, active_only=job_scope == "active", order=queue_order
                    )
                    if endpoint_id is None or view["server_id"] in visible_ids
                ] if job_scope != "none" else [],
                "host_capacity": host_capacity_payloads,
                "resource_usage_revision": resource_usage_revision,
                "freshness_seconds": self.collector.stale_after_seconds,
                "admission_boundary": (
                    "ServerPilot records allocations and starts or stops only queued jobs; "
                    "users start and stop everything else."
                ),
            }
            return self.envelope(session, data)

        return self._read(operation)

    def control_plane_state(
        self,
        actor: ActorContext,
        *,
        include_history: bool = True,
    ) -> dict[str, Any]:
        snapshot = self.snapshot(actor, job_scope="recent" if include_history else "active")
        data = snapshot["data"]
        current_keys = (
            "summary",
            "resource_projection",
            "data_age_seconds",
            "freshness_seconds",
            "endpoints",
            "server_groups",
            "gpus",
            "absent_gpu_ids",
            "leases",
            "pending_allocations",
            "jobs",
            "host_capacity",
            "admission_boundary",
        )
        current = {key: data[key] for key in current_keys}
        if not actor.is_admin:

            def visible_project_item(item: dict[str, Any]) -> bool:
                return (
                    item.get("actor_id") == actor.id or item.get("project_id") in actor.project_ids
                )

            current["leases"] = [
                lease for lease in current["leases"] if visible_project_item(lease)
            ]
            visible_lease_ids = {lease["id"] for lease in current["leases"]}
            current["gpus"] = [
                {
                    **gpu,
                    "lease": (
                        gpu["lease"]
                        if gpu.get("lease") is None or gpu["lease"]["id"] in visible_lease_ids
                        else None
                    ),
                }
                for gpu in current["gpus"]
            ]
        return {
            "schema_version": snapshot["schema_version"],
            "snapshot_revision": snapshot["snapshot_revision"],
            "server_time": snapshot["server_time"],
            "data": {
                "current": current,
                "history": {},
            },
        }

    # Public resource contracts are thin projections over the one domain-owned
    # monitor.  Keeping them here avoids a second scheduler state path in the
    # REST/MCP adapters while retaining the compatibility GPU endpoints.
    def list_endpoints(self, actor: ActorContext) -> dict[str, Any]:
        snapshot = self.snapshot(actor, job_scope="none")
        return {**snapshot, "data": snapshot["data"]["endpoints"]}

    def list_gpus(
        self,
        actor: ActorContext,
        *,
        state: str | None = None,
        endpoint_id: str | None = None,
        only_available: bool = False,
        compact: bool = False,
    ) -> dict[str, Any]:
        snapshot = self.snapshot(
            actor,
            job_scope="none",
            state=state,
            endpoint_id=endpoint_id,
            only_available=only_available,
            compact=compact,
        )
        values = snapshot["data"]["gpus"]
        return {**snapshot, "data": values}

    def utilization_trends(self, actor: ActorContext) -> dict[str, Any]:
        """Recent GPU utilization for the whole fleet and per server, in one read.

        The overview and the server table draw a line per server; asking the
        endpoint history route for each would multiply requests by the fleet on
        every refresh. A bucket with no sample stays null so a chart can break
        the line rather than draw an outage as zero.
        """

        def samples(
            session: Session, now: datetime, window_seconds: int, bucket_seconds: int
        ) -> list[tuple[str, int, float, int]]:
            # Group by integer buckets in SQL so different sample times are averaged together.
            bucket = cast(func.strftime("%s", TelemetrySnapshot.observed_at), Integer) // bucket_seconds
            rows = session.execute(
                select(
                    GPUDevice.endpoint_id,
                    bucket,
                    func.sum(TelemetrySnapshot.gpu_utilization_pct),
                    func.count(TelemetrySnapshot.gpu_utilization_pct),
                )
                .join(GPUDevice, GPUDevice.id == TelemetrySnapshot.gpu_id)
                .where(
                    TelemetrySnapshot.observed_at >= now - timedelta(seconds=window_seconds),
                    TelemetrySnapshot.gpu_utilization_pct.is_not(None),
                )
                .group_by(GPUDevice.endpoint_id, bucket)
            ).all()
            return [(row[0], int(row[1]), float(row[2]), int(row[3])) for row in rows]

        def series(
            totals: dict[int, list[float]], now: datetime, window_seconds: int, bucket_seconds: int
        ) -> dict[str, Any]:
            last = int(now.timestamp()) // bucket_seconds
            return {
                "window_seconds": window_seconds,
                "points": [
                    {
                        "at": _iso(datetime.fromtimestamp(index * bucket_seconds, UTC)),
                        "gpu_utilization_pct": (
                            round(totals[index][0] / totals[index][1], 1) if index in totals else None
                        ),
                    }
                    for index in range(last - window_seconds // bucket_seconds + 1, last + 1)
                ],
            }

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            fleet: dict[int, list[float]] = {}
            for _, index, total, count in samples(
                session, now, FLEET_TREND_WINDOW_SECONDS, FLEET_TREND_BUCKET_SECONDS
            ):
                entry = fleet.setdefault(index, [0.0, 0])
                entry[0] += total
                entry[1] += count
            servers: dict[str, dict[int, list[float]]] = {}
            for endpoint_id, index, total, count in samples(
                session, now, SERVER_TREND_WINDOW_SECONDS, SERVER_TREND_BUCKET_SECONDS
            ):
                servers.setdefault(endpoint_id, {})[index] = [total, count]
            return self.envelope(
                session,
                {
                    "fleet": series(fleet, now, FLEET_TREND_WINDOW_SECONDS, FLEET_TREND_BUCKET_SECONDS),
                    "servers": {
                        endpoint_id: series(
                            totals, now, SERVER_TREND_WINDOW_SECONDS, SERVER_TREND_BUCKET_SECONDS
                        )
                        for endpoint_id, totals in servers.items()
                    },
                },
            )

        return self._read(operation)

    def endpoint_history(
        self,
        actor: ActorContext,
        endpoint_id: str,
        *,
        window_seconds: int = 3600,
        max_points: int = 120,
    ) -> dict[str, Any]:
        """Return bounded host CPU/load/memory history for one endpoint detail view."""

        if window_seconds not in {3600, 21_600, retention.TELEMETRY_SECONDS}:
            raise BrokerError(
                "invalid_history_window",
                "endpoint history window must be one of 1h, 6h or 24h",
                status_code=422,
            )
        if not 10 <= max_points <= 120:
            raise BrokerError(
                "invalid_history_points",
                "history points must be between 10 and 120",
                status_code=422,
            )

        def operation(session: Session) -> dict[str, Any]:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError(
                    "endpoint_not_found",
                    "endpoint is not visible or does not exist",
                    status_code=404,
                )
            now = utcnow()
            cutoff = now - timedelta(seconds=window_seconds)
            samples: list[EndpointTelemetryCurrent | EndpointTelemetrySnapshot] = list(
                session.scalars(
                    select(EndpointTelemetrySnapshot)
                    .where(
                        EndpointTelemetrySnapshot.endpoint_id == endpoint_id,
                        EndpointTelemetrySnapshot.node_id == "self",
                        EndpointTelemetrySnapshot.observed_at >= cutoff,
                    )
                    .order_by(
                        EndpointTelemetrySnapshot.observed_at,
                        EndpointTelemetrySnapshot.id,
                    )
                ).all()
            )
            current = session.get(EndpointTelemetryCurrent, (endpoint_id, "self"))
            current_observed_at = _as_utc(current.observed_at) if current is not None else None
            if (
                current is not None
                and current_observed_at is not None
                and current_observed_at >= cutoff
                and (not samples or current_observed_at > (_as_utc(samples[-1].observed_at) or now))
            ):
                samples.append(current)

            def buckets_for(values: list[Any]) -> list[list[Any]]:
                if len(values) <= max_points:
                    return [[value] for value in values]
                return [
                    values[
                        index * len(values) // max_points : (index + 1) * len(values) // max_points
                    ]
                    for index in range(max_points)
                ]

            buckets = buckets_for(samples)

            def average(bucket: list[Any], name: str) -> float | None:
                values = [getattr(sample, name) for sample in bucket]
                present = [float(value) for value in values if value is not None]
                return round(sum(present) / len(present), 2) if present else None

            points = []
            for bucket in buckets:
                memory_total = average(bucket, "memory_total_mib")
                memory_available = average(bucket, "memory_available_mib")
                memory_used_values = [
                    BrokerService._host_memory_used_pct(sample) for sample in bucket
                ]
                present_used = [value for value in memory_used_values if value is not None]
                points.append(
                    {
                        "observed_at": _iso(bucket[-1].observed_at),
                        "cpu_count": average(bucket, "cpu_count"),
                        "load_1m": average(bucket, "load_1m"),
                        "cpu_utilization_pct": average(bucket, "cpu_utilization_pct"),
                        "memory_total_mib": memory_total,
                        "memory_available_mib": memory_available,
                        "memory_limit_mib": average(bucket, "memory_limit_mib"),
                        "memory_current_mib": average(bucket, "memory_current_mib"),
                        "memory_used_pct": (
                            round(sum(present_used) / len(present_used), 2)
                            if present_used
                            else None
                        ),
                    }
                )

            # GPU history is deliberately returned as endpoint-scoped series rather
            # than asking the desktop to fan out into one request per GPU.  The
            # identity and historical source remain the canonical GPU device and
            # telemetry snapshot tables; this is only a bounded read projection.
            devices = list(
                session.scalars(
                    select(GPUDevice)
                    .where(
                        GPUDevice.endpoint_id == endpoint.id,
                        GPUDevice.present.is_(True),
                    )
                    .order_by(GPUDevice.gpu_index, GPUDevice.id)
                ).all()
            )
            device_ids = [device.id for device in devices]
            readings_by_gpu: dict[str, list[TelemetryCurrent | TelemetrySnapshot]] = {
                device.id: [] for device in devices
            }
            if device_ids:
                historical_readings = session.scalars(
                    select(TelemetrySnapshot)
                    .where(
                        TelemetrySnapshot.gpu_id.in_(device_ids),
                        TelemetrySnapshot.observed_at >= cutoff,
                    )
                    .order_by(
                        TelemetrySnapshot.gpu_id,
                        TelemetrySnapshot.observed_at,
                        TelemetrySnapshot.id,
                    )
                ).all()
                for reading in historical_readings:
                    readings_by_gpu[reading.gpu_id].append(reading)

                current_readings = session.scalars(
                    select(TelemetryCurrent).where(TelemetryCurrent.gpu_id.in_(device_ids))
                ).all()
                for reading in current_readings:
                    observed_at = _as_utc(reading.observed_at)
                    history = readings_by_gpu[reading.gpu_id]
                    if (
                        observed_at is not None
                        and observed_at >= cutoff
                        and (not history or observed_at > (_as_utc(history[-1].observed_at) or now))
                    ):
                        history.append(reading)

            sampled = [
                (device, readings_by_gpu[device.id])
                for device in devices
                if readings_by_gpu[device.id]
            ]
            index_counts = Counter(device.gpu_index for device, _readings in sampled)
            gpu_series = []
            for device, readings in sampled:
                series_points = []
                for bucket in buckets_for(readings):
                    memory_used = average(bucket, "memory_used_mib")
                    series_points.append(
                        {
                            "observed_at": _iso(bucket[-1].observed_at),
                            "gpu_utilization_pct": average(bucket, "gpu_utilization_pct"),
                            "memory_used_pct": (
                                round((memory_used or 0) * 100 / device.total_vram_mib, 2)
                                if device.total_vram_mib
                                else None
                            ),
                            "memory_used_mib": memory_used,
                            "memory_total_mib": device.total_vram_mib,
                        }
                    )
                gpu_series.append(
                    {
                        "gpu_id": device.id,
                        "gpu_uuid": device.gpu_uuid,
                        "gpu_index": device.gpu_index,
                        "label": _gpu_history_series_label(
                            gpu_index=device.gpu_index,
                            gpu_uuid=device.gpu_uuid,
                            index_count=index_counts[device.gpu_index],
                        ),
                        "points": series_points,
                    }
                )

            return self.envelope(
                session,
                {
                    "endpoint_id": endpoint.id,
                    "window_seconds": window_seconds,
                    "point_count": len(points),
                    "points": points,
                    "gpu_series": gpu_series,
                },
            )

        return self._read(operation)

    def prune_expired(self) -> dict[str, int]:
        """The hourly retention pass, over every table that accumulates.

        It used to cover the two telemetry histories and nothing else, so audit
        events, replay keys and process sightings grew for the
        life of the installation. Current telemetry, live leases and anything a
        live lease points at are never touched here.
        """

        now = utcnow()

        def cutoff(seconds: int) -> datetime:
            return now - timedelta(seconds=seconds)

        def operation(session: Session) -> dict[str, int]:
            deleted: dict[str, int] = {}

            def run(name: str, statement: Any) -> None:
                deleted[name] = max(0, session.execute(statement).rowcount or 0)

            telemetry_cutoff = cutoff(retention.TELEMETRY_SECONDS)
            run(
                "telemetry_snapshots",
                delete(TelemetrySnapshot).where(TelemetrySnapshot.observed_at < telemetry_cutoff),
            )
            run(
                "endpoint_telemetry_snapshots",
                delete(EndpointTelemetrySnapshot).where(
                    EndpointTelemetrySnapshot.observed_at < telemetry_cutoff
                ),
            )
            run(
                "idempotency_records",
                delete(IdempotencyRecord).where(
                    IdempotencyRecord.created_at < cutoff(retention.IDEMPOTENCY_SECONDS)
                ),
            )
            run(
                "audit_events",
                delete(AuditEvent).where(AuditEvent.created_at < cutoff(retention.AUDIT_SECONDS)),
            )
            run(
                "process_observations",
                delete(ProcessObservation).where(
                    ProcessObservation.last_seen_at
                    < cutoff(retention.PROCESS_OBSERVATION_SECONDS)
                ),
            )
            run(
                "jobs",
                delete(Job).where(Job.ended_at < cutoff(retention.JOB_SECONDS)),
            )
            run(
                "endpoint_observation_facts",
                delete(EndpointObservationFact).where(
                    EndpointObservationFact.updated_at
                    < cutoff(retention.ENDPOINT_OBSERVATION_FACT_SECONDS)
                ),
            )
            return deleted

        deleted = self._write(operation)
        self.database.reclaim_space()
        return deleted

    # ---- collector input and telemetry / process reconciliation ----------------

    def _converge_gpu_uuid_ownership(
        self,
        session: Session,
        *,
        endpoint_id: str,
        observed_uuids: dict[str, GPUDevice],
        observed_at: datetime,
        now: datetime,
    ) -> set[str]:
        """Make one physical GPU belong to exactly one endpoint.

        A GPU UUID is an identity boundary, but a GPU row is keyed by endpoint,
        so re-registering the same machine on a new forwarded port leaves the
        same card present under two endpoints, each free to lease it.

        The rule is a sticky incumbent with handover on staleness: an endpoint
        that still sees the card keeps it and a later registration stands down,
        and once the incumbent goes stale the newcomer takes over, which is
        what a restarted container needs. The winner is decided by the
        persisted ``present`` flag rather than by comparing two timestamps, so
        two live endpoints settle instead of trading the card every cycle.

        Endpoints are never merged; only the card's owner is decided. Returns
        the endpoints that lost a card, so their leases are reconciled too.
        """

        if not observed_uuids:
            return set()
        stale_before = observed_at - timedelta(seconds=self.collector.stale_after_seconds)
        affected: set[str] = set()
        for sibling in session.scalars(
            select(GPUDevice).where(
                GPUDevice.gpu_uuid.in_(list(observed_uuids)),
                GPUDevice.endpoint_id != endpoint_id,
                GPUDevice.present.is_(True),
            )
        ).all():
            mine = observed_uuids.get(sibling.gpu_uuid)
            if mine is None:
                continue
            last_seen = _as_utc(sibling.last_seen_at)
            if last_seen is not None and last_seen >= stale_before:
                loser = mine
            else:
                loser = sibling
                affected.add(sibling.endpoint_id)
            loser.present = False
            loser.absent_at = observed_at
        if affected:
            session.flush()
        return affected

    def _release_absent_keepalive_leases(
        self,
        session: Session,
        *,
        endpoint_ids: set[str],
        now: datetime,
        revision: int,
    ) -> int:
        """Release keepalive leases whose every active GPU is absent from inventory.

        Workload leases are left in place; a complete observation can prove a
        vanished GPU is gone, but it cannot prove a user job was empty.

        More than one endpoint can be reconciled at once: when a card is
        observed on a new registration the old one loses it in the same pass,
        and its keeper must not go on claiming a card it no longer holds.
        """

        gpus = {
            gpu.id: gpu
            for gpu in session.scalars(
                select(GPUDevice).where(GPUDevice.endpoint_id.in_(sorted(endpoint_ids)))
            ).all()
        }
        absent_gpu_ids = {gpu_id for gpu_id, gpu in gpus.items() if not gpu.present}
        if not absent_gpu_ids:
            return revision

        for current in session.scalars(
            select(KeepaliveCurrent).where(KeepaliveCurrent.gpu_id.in_(absent_gpu_ids))
        ).all():
            session.delete(current)

        resources = session.scalars(
            select(LeaseResource).where(
                LeaseResource.gpu_id.in_(list(gpus)),
                LeaseResource.active.is_(True),
            )
        ).all()
        resources_by_lease: dict[str, list[LeaseResource]] = defaultdict(list)
        for resource in resources:
            resources_by_lease[resource.lease_id].append(resource)

        released_any = False
        for lease_id in resources_by_lease:
            lease = session.get(Lease, lease_id)
            if lease is None or lease.state in TERMINAL_LEASE_STATES:
                continue
            is_queue_lease = self._is_queue_lease(lease)
            if lease.kind != "keepalive" and not is_queue_lease:
                continue
            all_active = session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease.id,
                    LeaseResource.active.is_(True),
                )
            ).all()
            if not all_active:
                continue
            if is_queue_lease:
                absent_cards = [
                    resource
                    for resource in all_active
                    if (gpu := session.get(GPUDevice, resource.gpu_id)) is not None and not gpu.present
                ]
                if not absent_cards:
                    continue
                before = self._lease_dict(session, lease)
                actor_id = f"collector:{sorted(endpoint_ids)[0]}"
                reason = "gpu absent from endpoint inventory"
                self._settle_cards(lease, absent_cards, reason=reason, released_by=actor_id, now=now)
                session.flush()
                self._settle_lease_cards(session, lease, now, ended_reason=reason)
                self._audit(
                    session,
                    actor_id=actor_id,
                    action="lease.released" if lease.state == "RELEASED" else "lease.resized",
                    resource_type="lease",
                    resource_id=lease.id,
                    result="success",
                    before=before,
                    after=self._lease_dict(session, lease),
                    summary={"reason": reason},
                    now=now,
                )
                released_any = True
                continue
            if any(
                (gpu := session.get(GPUDevice, resource.gpu_id)) is None or gpu.present
                for resource in all_active
            ):
                continue
            before = self._lease_dict(session, lease)
            lease.state = "RELEASED"
            lease.released_at = now
            lease.release_reason = "gpu absent from endpoint inventory"
            for resource in all_active:
                resource.active = False
                resource.released_at = now
            self._audit(
                session,
                actor_id=f"collector:{sorted(endpoint_ids)[0]}",
                action="lease.released",
                resource_type="lease",
                resource_id=lease.id,
                result="success",
                before=before,
                after=self._lease_dict(session, lease),
                summary={"reason": lease.release_reason},
                now=now,
            )
            released_any = True
        if released_any:
            revision = self._bump_revision(session, now)
        return revision

    def _ingest_node_observation(
        self, session: Session, endpoint: Endpoint, observation: NodeObservation,
        *, now: datetime, provider: str, revision: int,
    ) -> dict[str, Any]:
        observed_gpu_ids = {f"{endpoint.id}:{sample.gpu_uuid}" if observation.node_id == "self" else f"{endpoint.id}:{observation.node_id}:{sample.gpu_uuid}" for sample in observation.gpus}
        observed_at = ensure_utc(observation.observed_at)
        host_telemetry = session.get(EndpointTelemetryCurrent, (endpoint.id, observation.node_id))
        current_observed_at = _as_utc(host_telemetry.observed_at) if host_telemetry else None
        if current_observed_at is not None and observed_at < current_observed_at:
            return {
                "event_id": None,
                "snapshot_revision": self._revision(session),
                "endpoint_id": endpoint.id,
                "gpu_count": len(observation.gpus),
                "absent_gpu_count": 0,
                "observation_complete": observation.observation_complete,
                "process_count": len(observation.processes),
                "history_points_written": 0,
                "endpoint_history_points_written": 0,
                "ignored": True,
                "ignore_reason": "stale_observation",
                "current_observed_at": _iso(current_observed_at),
            }
        # Hardware observations must never invalidate a pending edit to a
        # server's configuration, even on its first successful collection.
        if observation.gpu_probe_status == "cpu_only":
            endpoint.resource_kind = "cpu_only"
        elif observation.gpus:
            endpoint.resource_kind = "gpu"
        host_cpu_total_ticks = observation.host.cpu_total_ticks
        host_cpu_idle_ticks = observation.host.cpu_idle_ticks
        host_cpu_usage_usec = observation.host.cpu_usage_usec
        host_cpu_quota_usec = observation.host.cpu_quota_usec
        host_cpu_period_usec = observation.host.cpu_period_usec
        host_cpu_utilization_pct = self._host_cpu_utilization_pct(
            host_telemetry if host_telemetry and host_telemetry.boot_id == observation.boot_id else None,
            cpu_total_ticks=host_cpu_total_ticks, cpu_idle_ticks=host_cpu_idle_ticks,
            observed_at=observed_at,
            cpu_count=observation.host.cpu_count,
            cpu_usage_usec=host_cpu_usage_usec,
            cpu_quota_usec=host_cpu_quota_usec,
            cpu_period_usec=host_cpu_period_usec,
        )
        latest_endpoint_history_at = _as_utc(
            session.scalar(
                select(func.max(EndpointTelemetrySnapshot.observed_at)).where(
                    EndpointTelemetrySnapshot.endpoint_id == endpoint.id,
                    EndpointTelemetrySnapshot.node_id == observation.node_id,
                )
            )
        )
        endpoint_history_points_written = 0
        if (
            latest_endpoint_history_at is None
            or (observed_at - latest_endpoint_history_at).total_seconds()
            >= TELEMETRY_HISTORY_INTERVAL_SECONDS
        ):
            session.add(
                EndpointTelemetrySnapshot(
                    endpoint_id=endpoint.id, node_id=observation.node_id, boot_id=observation.boot_id,
                    observed_at=observed_at,
                    collected_at=now,
                    cpu_count=observation.host.cpu_count,
                    load_1m=observation.host.load_1m,
                    cpu_total_ticks=host_cpu_total_ticks,
                    cpu_idle_ticks=host_cpu_idle_ticks,
                    cpu_usage_usec=host_cpu_usage_usec,
                    cpu_quota_usec=host_cpu_quota_usec,
                    cpu_period_usec=host_cpu_period_usec,
                    cpu_utilization_pct=host_cpu_utilization_pct,
                    memory_total_mib=observation.host.memory_total_mib,
                    memory_available_mib=observation.host.memory_available_mib,
                    memory_limit_mib=observation.host.memory_limit_mib,
                    memory_current_mib=observation.host.memory_current_mib,
                    provider=provider,
                )
            )
            endpoint_history_points_written = 1
        disks_json = (
            json_dump([disk.model_dump() for disk in observation.host.disks])
            if observation.host.disks
            else None
        )
        if host_telemetry is None:
            host_telemetry = EndpointTelemetryCurrent(
                endpoint_id=endpoint.id, node_id=observation.node_id, boot_id=observation.boot_id,
                observed_at=observed_at,
                collected_at=now,
                cpu_count=observation.host.cpu_count,
                load_1m=observation.host.load_1m,
                cpu_total_ticks=host_cpu_total_ticks,
                cpu_idle_ticks=host_cpu_idle_ticks,
                cpu_usage_usec=host_cpu_usage_usec,
                cpu_quota_usec=host_cpu_quota_usec,
                cpu_period_usec=host_cpu_period_usec,
                cpu_utilization_pct=host_cpu_utilization_pct,
                memory_total_mib=observation.host.memory_total_mib,
                memory_available_mib=observation.host.memory_available_mib,
                memory_limit_mib=observation.host.memory_limit_mib,
                memory_current_mib=observation.host.memory_current_mib,
                cpu_arch=observation.host.cpu_arch,
                shm_total_mib=observation.host.shm_total_mib,
                shm_available_mib=observation.host.shm_available_mib,
                disks_json=disks_json,
                gpu_driver_version=observation.host.gpu_driver_version,
                gpu_interconnect=observation.host.gpu_interconnect,
                provider=provider,
            )
            session.add(host_telemetry)
        else:
            host_telemetry.boot_id = observation.boot_id
            host_telemetry.observed_at = observed_at
            host_telemetry.collected_at = now
            host_telemetry.cpu_count = observation.host.cpu_count
            host_telemetry.load_1m = observation.host.load_1m
            host_telemetry.cpu_total_ticks = host_cpu_total_ticks
            host_telemetry.cpu_idle_ticks = host_cpu_idle_ticks
            host_telemetry.cpu_usage_usec = host_cpu_usage_usec
            host_telemetry.cpu_quota_usec = host_cpu_quota_usec
            host_telemetry.cpu_period_usec = host_cpu_period_usec
            host_telemetry.cpu_utilization_pct = host_cpu_utilization_pct
            host_telemetry.memory_total_mib = observation.host.memory_total_mib
            host_telemetry.memory_available_mib = observation.host.memory_available_mib
            host_telemetry.memory_limit_mib = observation.host.memory_limit_mib
            host_telemetry.memory_current_mib = observation.host.memory_current_mib
            host_telemetry.cpu_arch = observation.host.cpu_arch
            host_telemetry.shm_total_mib = observation.host.shm_total_mib
            host_telemetry.shm_available_mib = observation.host.shm_available_mib
            host_telemetry.disks_json = disks_json
            host_telemetry.gpu_driver_version = observation.host.gpu_driver_version
            host_telemetry.gpu_interconnect = observation.host.gpu_interconnect
            host_telemetry.provider = provider
        self._short_window.add(
            ("host", endpoint.id, observation.node_id),
            observed_at,
            {
                "cpu_utilization_pct": host_telemetry.cpu_utilization_pct,
                "memory_used_pct": self._host_memory_used_pct(host_telemetry),
            },
        )
        gpu_ids = list(observed_gpu_ids)
        existing_gpus = {
            gpu.id: gpu
            for gpu in session.scalars(select(GPUDevice).where(GPUDevice.id.in_(gpu_ids))).all()
        }
        current_telemetry = {
            item.gpu_id: item
            for item in session.scalars(
                select(TelemetryCurrent).where(TelemetryCurrent.gpu_id.in_(gpu_ids))
            ).all()
        }
        latest_history = {
            gpu_id: _as_utc(latest_observed_at)
            for gpu_id, latest_observed_at in session.execute(
                select(TelemetrySnapshot.gpu_id, func.max(TelemetrySnapshot.observed_at))
                .where(TelemetrySnapshot.gpu_id.in_(gpu_ids))
                .group_by(TelemetrySnapshot.gpu_id)
            ).all()
        }
        by_uuid: dict[str, GPUDevice] = {}
        history_points_written = 0
        for sample in observation.gpus:
            gpu_id = f"{endpoint.id}:{sample.gpu_uuid}" if observation.node_id == "self" else f"{endpoint.id}:{observation.node_id}:{sample.gpu_uuid}"
            gpu = existing_gpus.get(gpu_id)
            if gpu is None:
                gpu = GPUDevice(
                    id=gpu_id,
                    endpoint_id=endpoint.id,
                    node_id=observation.node_id,
                    gpu_uuid=sample.gpu_uuid,
                    gpu_index=sample.gpu_index,
                    cuda_ordinal=sample.cuda_ordinal,
                    name=sample.name,
                    total_vram_mib=sample.total_vram_mib,
                    compute_capability=sample.compute_capability,
                    labels_json="[]",
                    health=sample.health,
                    present=True,
                    first_seen_at=observed_at,
                    last_seen_at=observed_at,
                    absent_at=None,
                )
                session.add(gpu)
            else:
                gpu.gpu_index = sample.gpu_index
                gpu.cuda_ordinal = sample.cuda_ordinal
                gpu.name = sample.name
                gpu.total_vram_mib = sample.total_vram_mib
                if sample.compute_capability is not None:
                    gpu.compute_capability = sample.compute_capability
                gpu.health = sample.health
                gpu.present = True
                gpu.last_seen_at = observed_at
                gpu.absent_at = None
            by_uuid[sample.gpu_uuid] = gpu
            current = current_telemetry.get(gpu_id)
            if current is None:
                current = TelemetryCurrent(
                    gpu_id=gpu_id,
                    observed_at=observed_at,
                    collected_at=now,
                    memory_used_mib=sample.memory_used_mib,
                    memory_free_mib=sample.memory_free_mib,
                    gpu_utilization_pct=sample.gpu_utilization_pct,
                    memory_utilization_pct=sample.memory_utilization_pct,
                    temperature_c=sample.temperature_c,
                    power_watts=sample.power_watts,
                    pstate=sample.pstate,
                    health=sample.health,
                    provider=provider,
                )
                session.add(current)
            else:
                current.observed_at = observed_at
                current.collected_at = now
                current.memory_used_mib = sample.memory_used_mib
                current.memory_free_mib = sample.memory_free_mib
                current.gpu_utilization_pct = sample.gpu_utilization_pct
                current.memory_utilization_pct = sample.memory_utilization_pct
                current.temperature_c = sample.temperature_c
                current.power_watts = sample.power_watts
                current.pstate = sample.pstate
                current.health = sample.health
                current.provider = provider
            self._short_window.add(
                ("gpu", gpu_id),
                observed_at,
                {"gpu_utilization_pct": sample.gpu_utilization_pct, "memory_used_mib": sample.memory_used_mib},
            )
            last_history_at = latest_history.get(gpu_id)
            if (
                last_history_at is None
                or (observed_at - last_history_at).total_seconds()
                >= TELEMETRY_HISTORY_INTERVAL_SECONDS
            ):
                session.add(
                    TelemetrySnapshot(
                        gpu_id=gpu_id,
                        observed_at=observed_at,
                        collected_at=now,
                        memory_used_mib=sample.memory_used_mib,
                        memory_free_mib=sample.memory_free_mib,
                        gpu_utilization_pct=sample.gpu_utilization_pct,
                        memory_utilization_pct=sample.memory_utilization_pct,
                        temperature_c=sample.temperature_c,
                        power_watts=sample.power_watts,
                        pstate=sample.pstate,
                        health=sample.health,
                        provider=provider,
                    )
                )
                history_points_written += 1
        absent_gpu_count = 0
        if observation.observation_complete:
            handed_over = self._converge_gpu_uuid_ownership(
                session,
                endpoint_id=endpoint.id,
                observed_uuids=by_uuid,
                observed_at=observed_at,
                now=now,
            )
            prior_gpus = session.scalars(
                select(GPUDevice).where(GPUDevice.endpoint_id == endpoint.id, GPUDevice.node_id == observation.node_id)
            ).all()
            for gpu in prior_gpus:
                if gpu.id not in observed_gpu_ids and gpu.present:
                    gpu.present = False
                    gpu.absent_at = observed_at
                    absent_gpu_count += 1
            session.flush()
            revision = self._release_absent_keepalive_leases(
                session,
                endpoint_ids={endpoint.id, *handed_over},
                now=now,
                revision=revision,
            )
        session.flush()
        for process in observation.processes:
            gpu = by_uuid.get(process.gpu_uuid)
            if gpu is None:
                continue
            started_at = ensure_utc(process.process_started_at)
            current = session.scalar(
                select(ProcessObservation).where(
                    ProcessObservation.gpu_id == gpu.id,
                    ProcessObservation.pid == process.pid,
                    ProcessObservation.boot_id == observation.boot_id,
                    ProcessObservation.process_started_at == started_at,
                )
            )
            if current is None:
                # Reuse only the immediately-active identity for the same
                # GPU/PID/boot when the reported times are very close; a
                # materially different start time remains a new, fail-closed
                # process identity.
                candidate = session.scalar(
                    select(ProcessObservation)
                    .where(
                        ProcessObservation.gpu_id == gpu.id,
                        ProcessObservation.pid == process.pid,
                        ProcessObservation.boot_id == observation.boot_id,
                        ProcessObservation.active.is_(True),
                    )
                    .order_by(ProcessObservation.last_seen_at.desc())
                )
                candidate_started_at = (
                    _as_utc(candidate.process_started_at) if candidate else None
                )
                # `nvidia-smi` can report a host PID that is not visible to
                # the endpoint's `ps` namespace.  The sealed collector
                # marks that case with a missing username and has no real
                # start time, so its conservative fallback is the current
                # observation time.  Reuse only the *currently active*
                # GPU/PID/boot identity in that case.  If the process
                # disappears for one complete observation the candidate is
                # inactive and a reused PID becomes a new, fail-closed
                # identity as intended.
                process_identity_metadata_missing = process.username is None
                if (
                    candidate is not None
                    and candidate_started_at is not None
                    and (
                        process_identity_metadata_missing
                        or abs((candidate_started_at - started_at).total_seconds())
                        <= PROCESS_START_TIME_JITTER_SECONDS
                    )
                ):
                    current = candidate
                    started_at = candidate_started_at
            if current is None:
                session.add(
                    ProcessObservation(
                        endpoint_id=endpoint.id,
                        gpu_id=gpu.id,
                        pid=process.pid,
                        boot_id=observation.boot_id,
                        process_started_at=started_at,
                        username=process.username,
                        executable=self._sanitize_executable(process.executable),
                        used_memory_mib=process.used_memory_mib,
                        first_seen_at=now,
                        last_seen_at=now,
                        observations=1,
                        absent_since=None,
                        active=True,
                    )
                )
            else:
                current.username = process.username
                current.executable = self._sanitize_executable(process.executable)
                current.used_memory_mib = process.used_memory_mib
                current.last_seen_at = now
                current.observations += 1
                current.absent_since = None
                current.active = True
        session.flush()
        self._advance_process_absence(
            session,
            endpoint_id=endpoint.id, node_id=observation.node_id,
            complete=observation.observation_complete,
            now=now,
        )
        state = session.get(NodeObservationState, (endpoint.id, observation.node_id))
        if state is None:
            state = NodeObservationState(endpoint_id=endpoint.id, node_id=observation.node_id)
            session.add(state)
        state.last_attempt_at = now
        state.last_success_at = observed_at if observation.observation_complete else state.last_success_at
        state.error_code = None if observation.observation_complete else "incomplete_observation"
        state.message = None if observation.observation_complete else "GPU or process observation incomplete"
        return {"absent_gpu_count": absent_gpu_count, "history_points_written": history_points_written,
                "endpoint_history_points_written": endpoint_history_points_written}

    def ingest_observation(
        self,
        observation: EndpointObservation,
        *,
        provider: str = "raw-ssh",
        implementation_version: str | None = None,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        """Persist one all-or-nothing read-only endpoint observation.

        Collector data is accepted only from an internal collector call in the
        pilot. The HTTP layer never exposes arbitrary remote command execution.
        """

        from serverpilot.collector_protocol import take_collector_implementation_version

        resolved_version = implementation_version
        if resolved_version is None:
            resolved_version = take_collector_implementation_version(observation)

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            endpoint = session.get(Endpoint, observation.endpoint_id)
            if expected_version is not None and (endpoint is None or directory.version(endpoint) != expected_version):
                return {"error": "state_changed", "ignored": True, "ignore_reason": "endpoint_changed"}
            if endpoint is None:
                raise BrokerError(
                    "endpoint_not_found", "collector reported an unknown endpoint", status_code=404
                )
            currents = [session.get(EndpointTelemetryCurrent, (endpoint.id, node.node_id)) for node in observation.nodes]
            if observation.nodes and not observation.failures and all(
                current is not None and node.observed_at < (_as_utc(current.observed_at) or node.observed_at)
                for node, current in zip(observation.nodes, currents, strict=True)
            ):
                return {"ignored": True, "ignore_reason": "stale_observation", "snapshot_revision": self._revision(session),
                        "current_observed_at": _iso(max(_as_utc(current.observed_at) for current in currents))}
            revision = self._bump_revision(session, now)
            self._persist_plugin_capacity(session, endpoint, observation.scheduler, now=now)
            self._persist_collector_implementation_version(session, endpoint.id, resolved_version, now=now)
            node_results = [self._ingest_node_observation(session, endpoint, node, now=now,
                            provider=provider, revision=revision) for node in observation.nodes]
            for failure in observation.failures:
                state = session.get(NodeObservationState, (endpoint.id, failure.node_id))
                if state is None:
                    state = NodeObservationState(endpoint_id=endpoint.id, node_id=failure.node_id)
                    session.add(state)
                state.last_attempt_at = now
                state.error_code = failure.error_code
                state.message = failure.message
                self._advance_process_absence(session, endpoint_id=endpoint.id,
                    node_id=failure.node_id, complete=False, now=now)
            self._ingest_allocations(session, endpoint, observation, now)
            absent_gpu_count = sum(item.get("absent_gpu_count", 0) for item in node_results)
            history_points_written = sum(item.get("history_points_written", 0) for item in node_results)
            endpoint_history_points_written = sum(item.get("endpoint_history_points_written", 0) for item in node_results)
            provider_state = session.scalar(
                select(ProviderState).where(
                    ProviderState.provider == provider, ProviderState.endpoint_id == endpoint.id
                )
            )
            transport_complete = observation.scheduler is not None or observation.observation_complete
            recovered = (
                transport_complete
                and provider_state is not None
                and provider_state.last_error is not None
            )
            incomplete_error = (
                None if transport_complete else "incomplete endpoint observation"
            )
            # The code travels with the text it describes. Clearing one and not
            # the other would leave a recovered host carrying the name of a
            # failure it no longer has, and every consumer reads the code.
            incomplete_error_code = None if transport_complete else "parse_error"
            if provider_state is None:
                session.add(
                    ProviderState(
                        provider=provider,
                        endpoint_id=endpoint.id,
                        last_success_at=now if transport_complete else None,
                        last_attempt_at=now,
                        last_error=incomplete_error,
                        last_error_code=incomplete_error_code,
                        revision=revision,
                    )
                )
            else:
                if transport_complete:
                    provider_state.last_success_at = now
                provider_state.last_attempt_at = now
                provider_state.last_error = incomplete_error
                provider_state.last_error_code = incomplete_error_code
                provider_state.revision = revision
            self._record_observed_keepalive(
                session,
                endpoint_id=endpoint.id,
                observation_complete=observation.observation_complete,
                now=now,
            )
            self._bind_new_workload_processes(
                session,
                endpoint_id=endpoint.id,
                observation_complete=observation.observation_complete,
                now=now,
            )
            self._clear_keepalive_errors_for_assigned_workloads(
                session,
                endpoint_id=endpoint.id,
                observation_complete=observation.observation_complete,
                now=now,
            )
            plugin_releases = self._reconcile_leases(
                session, now, actor_id=f"collector:{endpoint.id}"
            )
            event = None
            if recovered:
                event = self._audit(
                    session,
                    actor_id=f"collector:{endpoint.id}",
                    action="telemetry.recovered",
                    resource_type="endpoint",
                    resource_id=endpoint.id,
                    result="success",
                    after={
                        "gpu_count": len(observation.gpus),
                        "process_count": len(observation.processes),
                    },
                    summary={"provider": provider, "revision": revision},
                    now=now,
                )
            return {
                "event_id": event.id if event else None,
                "snapshot_revision": revision,
                "endpoint_id": endpoint.id,
                "gpu_count": len(observation.gpus),
                "absent_gpu_count": absent_gpu_count,
                "observation_complete": observation.observation_complete,
                "process_count": len(observation.processes),
                "history_points_written": history_points_written,
                "endpoint_history_points_written": endpoint_history_points_written,
                "ignored": False,
                "_plugin_releases": plugin_releases,
            }

        result = self._write(operation)
        self._release_plugin_allocations(result.pop("_plugin_releases", []))
        return result

    def _bind_new_workload_processes(
        self,
        session: Session,
        *,
        endpoint_id: str,
        observation_complete: bool,
        now: datetime,
    ) -> None:
        """Record initial observed workload activity for a routine lease.

        The lease's durable task-to-GPU assignment is independent of the
        collected PID cohort.  Observed process identities are retained for
        display and auditing, but later worker turnover (including a mixed
        bridge-to-replacement transition) must not reassign or conflict the
        existing task lease.
        """

        lease_ids = session.scalars(
            select(LeaseResource.lease_id)
            .join(GPUDevice, GPUDevice.id == LeaseResource.gpu_id)
            .where(
                LeaseResource.active.is_(True),
                GPUDevice.endpoint_id == endpoint_id,
            )
        ).all()
        if not lease_ids:
            return
        leases = session.scalars(
            select(Lease).where(
                Lease.id.in_(lease_ids),
                Lease.kind == "workload",
                Lease.state.in_({"HELD", "ACTIVE", "CONFLICT"}),
            )
        ).all()
        for lease in leases:
            if lease.pending_return:
                continue
            bindings = session.scalars(
                select(WorkloadBinding).where(WorkloadBinding.lease_id == lease.id)
            ).all()
            resources = session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease.id,
                    LeaseResource.active.is_(True),
                )
            ).all()
            processes_by_gpu = {
                resource.gpu_id: self._current_processes(session, resource.gpu_id, now)
                for resource in resources
            }
            if not resources or any(
                not processes_by_gpu[resource.gpu_id] for resource in resources
            ):
                continue
            # A binding records the original observed start only. It never
            # claims ownership of a later PID cohort; the GPU assignment is
            # the durable ownership record.
            if bindings:
                continue
            process_keys = sorted(
                {
                    self._process_key(process)
                    for processes in processes_by_gpu.values()
                    for process in processes
                }
            )
            run_id = f"collector:lease:{lease.id}"
            before = self._lease_dict(session, lease)
            session.add(
                WorkloadBinding(
                    lease_id=lease.id,
                    run_id=run_id,
                    process_keys_json=json_dump(process_keys),
                    created_at=now,
                )
            )
            lease.state = "ACTIVE"
            lease.activated_at = now
            lease.last_heartbeat_at = now
            actor_id = f"collector:{endpoint_id}"
            self._audit(
                session,
                actor_id=actor_id,
                action="lease.activated",
                resource_type="lease",
                resource_id=lease.id,
                result="success",
                before=before,
                after=self._lease_dict(session, lease),
                summary={"activation": "observed_workload_bind", "run_id": run_id},
                now=now,
            )
            self._audit(
                session,
                actor_id=actor_id,
                action="lease.workload_bound",
                resource_type="lease",
                resource_id=lease.id,
                result="success",
                after={"run_id": run_id, "process_key_count": len(process_keys)},
                summary={
                    "source": "collector_observed",
                    "gpu_count": len(resources),
                },
                now=now,
            )

    @staticmethod
    def _sanitize_executable(value: str) -> str:
        # Collector never stores cmdline/cwd/environment. Keep a bounded basename-like label only.
        stripped = value.replace("\\x00", " ").replace("\n", " ").strip()
        return stripped.rsplit("/", maxsplit=1)[-1][:255] or "unknown"

    def record_provider_failure(
        self,
        endpoint_id: str,
        message: str,
        error_code: str = "local_error",
        *,
        provider: str = "raw-ssh",
        expected_version: str | None = None,
    ) -> None:
        """Record one failed attempt, with a code from the closed vocabulary.

        The code is what every consumer reads. ``message`` stays as bounded
        detail for a log line or a tooltip, and nothing branches on it.
        """

        def operation(session: Session) -> None:
            now = utcnow()
            endpoint = session.get(Endpoint, endpoint_id)
            if expected_version is not None and (endpoint is None or directory.version(endpoint) != expected_version):
                return
            if endpoint is None:
                raise BrokerError(
                    "endpoint_not_found", "collector reported an unknown endpoint", status_code=404
                )
            for allocation in session.scalars(select(ResourceAllocation).where(
                ResourceAllocation.endpoint_id == endpoint_id
            )).all():
                allocation.idle_since = None
            revision = self._bump_revision(session, now)
            state = session.scalar(
                select(ProviderState).where(
                    ProviderState.provider == provider, ProviderState.endpoint_id == endpoint_id
                )
            )
            first_failure = state is None or state.last_error is None
            # A failed attempt breaks the evidence chain the absence clock is
            # made of, so every process this endpoint still owns starts its
            # absence over rather than aging through the outage.
            for node_id in session.scalars(select(GPUDevice.node_id).where(
                GPUDevice.endpoint_id == endpoint_id).distinct()).all():
                self._advance_process_absence(
                    session, endpoint_id=endpoint_id, node_id=node_id, complete=False, now=now
                )
            if state is None:
                session.add(
                    ProviderState(
                        provider=provider,
                        endpoint_id=endpoint_id,
                        last_success_at=None,
                        last_attempt_at=now,
                        last_error=message[:1000],
                        last_error_code=error_code,
                        revision=revision,
                    )
                )
            else:
                state.last_attempt_at = now
                state.last_error = message[:1000]
                state.last_error_code = error_code
                state.revision = revision
            if first_failure:
                self._audit(
                    session,
                    actor_id=f"collector:{endpoint_id}",
                    action="telemetry.failed",
                    resource_type="endpoint",
                    resource_id=endpoint_id,
                    result="failure",
                    summary={"provider": provider, "message": message[:300]},
                    now=now,
                )

        self._write(operation)


    # ---- task sessions -----------------------------------------------------------

    def session_project(self, session_id: str) -> str | None:
        return self._read(
            lambda session: session.scalar(
                select(AgentSession.project_id).where(AgentSession.id == session_id)
            )
        )

    def register_agent_session(
        self,
        actor: ActorContext,
        *,
        session_id: str,
        client: str,
        client_version: str | None,
        project_id: str,
    ) -> dict[str, Any]:
        """Record an MCP process. Its first tool call lands here, once."""

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            self._ensure_claim_project(session, project_id, now)
            row = session.get(AgentSession, session_id)
            if row is None:
                row = AgentSession(
                    id=session_id, client=client[:120], client_version=client_version,
                    actor_id=actor.id, project_id=project_id, first_seen_at=now, last_seen_at=now,
                )
                session.add(row)
            row.project_id = project_id
            row.last_seen_at = now
            return {"session_id": session_id, "client": row.client, "project": project_id}

        return self._write(operation)

    @staticmethod
    def _lease_card_count(session: Session, lease: Lease) -> int:
        count = session.scalar(
            select(func.count()).select_from(LeaseResource).where(
                LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
            )
        )
        return count or int(json_load(lease.constraints_json).get("gpu_count", 0))

    def _held_task(
        self, session: Session, actor: ActorContext, request_data: RequestCreate
    ) -> dict[str, Any] | None:
        """Answer a repeated apply with its lease; refuse one that disagrees."""

        if self._active_job(session, request_data.project_id, request_data.task_ref):
            raise BrokerError("task_is_job", "this task is queued; inspect its run with status", status_code=409)
        lease = self._find_task_lease(session, request_data.project_id, request_data.task_ref)
        if lease is None:
            return None
        self._refuse_queue_held(actor, lease)
        self._require_available_lease(lease)
        count = self._lease_card_count(session, lease)
        mine = self._can_manage_lease(actor, lease)
        if mine and count == request_data.constraints.gpu_count:
            previous = self._lease_constraints(lease)
            for field in ("server_group_ids", "endpoint_ids", "min_available_cpu_cores", "min_available_memory_mib"):
                requested = getattr(request_data.constraints, field)
                if requested and requested != getattr(previous, field):
                    raise BrokerError(
                        "task_already_held", "this task has a different original target; inspect its run",
                        status_code=409, details={"lease_id": lease.id, "gpu_count": count, "held_by_you": True},
                    )
            now = utcnow()
            lease.last_heartbeat_at = now
            self._keep_idle_cards(session, lease, actor, now)
            return {"lease": self._lease_dict(session, lease), "existing": True,
                    "snapshot_revision": self._revision(session)}
        raise BrokerError(
            "task_already_held",
            "this task already holds cards",
            status_code=409,
            details={"lease_id": lease.id, "gpu_count": count, "held_by_you": mine},
        )

    def _find_task_lease(self, session: Session, project_id: str, task: str) -> Lease | None:
        """The live lease for this task, including one from before sessions existed."""

        return session.scalar(select(Lease).where(
            Lease.kind == "workload",
            Lease.task_ref == task,
            Lease.released_at.is_(None),
            Lease.project_id == project_id,
        ).order_by(Lease.issued_at.desc()))

    def task_holding(
        self, actor: ActorContext, project_id: str, task: str
    ) -> dict[str, Any] | None:
        """Who holds this task now, which is what decides what an apply means."""

        def operation(session: Session) -> dict[str, Any] | None:
            lease = self._find_task_lease(session, project_id, task)
            if self._active_job(session, project_id, task) is not None or (
                lease is not None and self._is_job_lease(lease)
            ):
                raise BrokerError(
                    "task_is_job",
                    "this task is queued; inspect its run with status",
                    status_code=409,
                )
            if lease is None:
                return None
            self._require_available_lease(lease)
            return {
                "lease_id": lease.id,
                "mine": self._can_manage_lease(actor, lease),
                "gpu_count": self._lease_card_count(session, lease),
            }

        return self._read(operation)

    def idle_card_ids(self, lease_id: str) -> list[str]:
        """Cards of a lease that are running nothing, the ones a smaller count gives up."""

        def operation(session: Session) -> list[str]:
            now = utcnow()
            cards = session.scalars(select(LeaseResource).where(
                LeaseResource.lease_id == lease_id, LeaseResource.active.is_(True)
            )).all()
            return [
                card.gpu_id for card in cards
                if self._card_idleness(session, card, now) is True
            ]

        return self._read(operation)

    def _agent_lease(self, session: Session, actor: ActorContext, lease_id: str) -> Lease:
        """The lease this caller may act on, or a refusal naming why not."""

        lease = session.get(Lease, lease_id)
        if lease is None or lease.kind != "workload":
            raise BrokerError("lease_not_found", "no such lease", status_code=404)
        if self._can_manage_lease(actor, lease):
            self._require_available_lease(lease)
            return lease
        takeovers = session.scalars(select(AuditEvent).where(
            AuditEvent.resource_type == "lease",
            AuditEvent.resource_id == lease.id,
            AuditEvent.action == "lease.taken_over",
        )).all()
        if any(json_load(item.summary_json).get("from_session") == actor.session_id for item in takeovers):
            raise BrokerError("lease_taken_over", "a newer session took over this lease", status_code=409)
        raise BrokerError("lease_forbidden", "this lease belongs to another agent", status_code=403)

    def take_over_lease(
        self,
        actor: ActorContext,
        *,
        lease_id: str | None,
        task: str | None,
        project_id: str,
        reason: str,
        force: bool = False,
    ) -> dict[str, Any]:
        """Move a lease to this session, leaving a record of who took it from whom."""

        self._require_role(actor, MUTATING_ROLES)
        if actor.session_id is None:
            raise BrokerError("session_required", "take_over needs an agent session", status_code=400)

        def operation(session: Session) -> dict[str, Any]:
            lease = (
                session.get(Lease, lease_id)
                if lease_id is not None
                else self._find_task_lease(session, project_id, task or "")
            )
            if lease is None or lease.kind != "workload" or lease.state in TERMINAL_LEASE_STATES:
                raise BrokerError("lease_not_found", "no lease to take over", status_code=404)
            self._require_available_lease(lease)
            unclaimed = lease.owner_session_id is None
            if not unclaimed and lease.project_id != project_id and not force:
                raise BrokerError(
                    "takeover_project_mismatch", "this lease belongs to another project",
                    status_code=409, details={"project": lease.project_id},
                )
            now = utcnow()
            before = {"session": lease.owner_session_id, "actor": lease.actor_id,
                      "project": lease.project_id}
            if lease.project_id != project_id:
                # Rows from before sessions all say project "agent", and a lease
                # taken across projects has to leave the one it came from, or
                # that project's sessions would still hold it.
                self._ensure_claim_project(session, project_id, now)
                clash = session.scalar(select(Lease).where(
                    Lease.project_id == project_id, Lease.task_ref == lease.task_ref,
                    Lease.released_at.is_(None), Lease.owner_session_id.is_not(None),
                    Lease.id != lease.id,
                ))
                if clash is not None:
                    raise BrokerError(
                        "task_already_held", "this task already holds cards",
                        status_code=409, details={"lease_id": clash.id},
                    )
                lease.project_id = project_id
            lease.owner_session_id = actor.session_id
            lease.actor_id = actor.id
            lease.last_heartbeat_at = now
            for allocation in self._allocations(session, lease.id):
                allocation.actor_id = actor.id
            revision = self._bump_revision(session, now)
            self._audit(
                session, actor_id=actor.id, action="lease.taken_over", resource_type="lease",
                resource_id=lease.id, result="success", before=before,
                summary={"from_session": before["session"], "reason": reason[:300]}, now=now,
            )
            return {"lease": self._lease_dict(session, lease), "snapshot_revision": revision}

        return self._write(operation)

    def resize_request_data(self, actor: ActorContext, lease_id: str, *, add_count: int,
                            server_id: str | None, server_group_id: str | None,
                            server_version: str | None = None, group_version: str | None = None) -> RequestCreate:
        """What adding cards amounts to, as a claim the keepalive handoff can read."""

        def operation(session: Session) -> RequestCreate:
            lease = self._agent_lease(session, actor, lease_id)
            constraints: dict[str, Any] = {"gpu_count": add_count, "same_host": True}
            if server_group_id is not None:
                constraints["server_group_ids"] = [server_group_id]
            if server_id is not None:
                constraints["endpoint_ids"] = [server_id]
            elif server_group_id is None:
                constraints["endpoint_ids"] = sorted({
                    session.get(GPUDevice, card.gpu_id).endpoint_id
                    for card in session.scalars(select(LeaseResource).where(
                        LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
                    )).all()
                })
            request = RequestCreate(
                project_id=lease.project_id, task_ref=lease.task_ref, purpose=lease.purpose,
                duration_seconds=lease.duration_seconds, constraints=constraints,
                server_version=server_version, group_version=group_version,
            )
            self._require_known_scope(session, request.constraints)
            self._enforce_direct_group_selection(session, request.constraints, now=utcnow())
            self._check_target_versions(session, request)
            return request

        return self._read(operation)

    @staticmethod
    def _check_lease_version(lease: Lease, project_id: str | None, expected_epoch: int | None) -> None:
        if project_id is not None and project_id != lease.project_id:
            raise BrokerError("lease_forbidden", "this run belongs to another project", status_code=403)
        if expected_epoch is not None and expected_epoch != lease.resource_epoch:
            raise BrokerError(
                "epoch_conflict", "this run's cards changed; inspect it again", status_code=409,
                details={"resource_epoch": lease.resource_epoch},
            )

    def _require_observed_cards(
        self, session: Session, cards: list[LeaseResource], now: datetime, *, idle: bool,
    ) -> None:
        """Neither old measurements nor silence can prove a safe return."""

        for card in cards:
            gpu = session.get(GPUDevice, card.gpu_id)
            freshness = self._endpoint_freshness(session, gpu.endpoint_id, now) if gpu else None
            if (not gpu or not self._resources_have_fresh_telemetry(session, [card], now)
                    or self._node_observation_error(session, gpu)
                    or not freshness or not freshness.fresh or freshness.error_code):
                raise BrokerError(
                    "observation_required", "wait for a complete, fresh observation before returning cards",
                    status_code=409, details={"gpu_id": card.gpu_id},
                )
        if idle:
            busy = [self._gpu_uuid(session, card.gpu_id) for card in cards
                    if self._current_processes(session, card.gpu_id, now)]
            if busy:
                raise BrokerError(
                    "card_in_use", "a process still runs on these GPUs", status_code=409, details={"gpu_ids": busy},
                )

    def resize_lease(
        self,
        actor: ActorContext,
        lease_id: str,
        *,
        add_request: RequestCreate | None,
        remove_gpu_ids: list[str],
        expected_epoch: int | None,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Change a lease's cards in one transaction: all of it, or none of it."""

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            lease = self._agent_lease(session, actor, lease_id)
            self._refuse_queue_held(actor, lease)
            if lease.state not in ACTIVE_LEASE_STATES:
                raise BrokerError("lease_ended", "this lease has ended", status_code=409)
            if any(item.provider_id != "builtin" for item in self._allocations(session, lease.id)):
                raise BrokerError(
                    "resize_unsupported", "a scheduler allocation cannot change cards; apply for a new task", status_code=409,
                )
            self._check_lease_version(lease, project_id, expected_epoch)
            now = utcnow()
            active = session.scalars(select(LeaseResource).where(
                LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
            )).all()
            by_gpu = {card.gpu_id: card for card in active}
            by_gpu.update({self._gpu_uuid(session, card.gpu_id): card for card in active})
            unknown = [gpu_id for gpu_id in remove_gpu_ids if gpu_id not in by_gpu]
            if unknown:
                # Naming the cards it does hold is what lets a caller that sent
                # an index, not a gpu_id, correct itself.
                raise BrokerError(
                    "card_not_held", "this lease does not hold that GPU", status_code=409,
                    details={"gpu_ids": unknown,
                             "held": sorted(self._gpu_uuid(session, card.gpu_id) for card in active)},
                )
            removed = [by_gpu[gpu_id] for gpu_id in remove_gpu_ids]
            if len({card.gpu_id for card in removed}) != len(removed):
                raise BrokerError("duplicate_gpu", "name each card only once", status_code=422)
            self._require_observed_cards(session, removed, now, idle=True)
            if len(remove_gpu_ids) >= len(active) and add_request is None:
                raise BrokerError("use_release", "to return every card, end the task", status_code=409)
            added: list[GPUDevice] = []
            revision = self._bump_revision(session, now)
            before = self._lease_dict(session, lease)
            if removed:
                self._settle_cards(
                    lease, removed, reason="returned by holder", released_by=actor.id, now=now,
                )
                session.flush()
            if add_request is not None:
                added = self._add_cards(session, lease, add_request, now)
            if not removed and not added:
                raise BrokerError("nothing_to_change", "no cards to change", status_code=400)
            if added and not removed:
                lease.resource_epoch += 1
            remaining = session.scalars(select(GPUDevice).join(
                LeaseResource, LeaseResource.gpu_id == GPUDevice.id
            ).where(LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True))).all()
            self._sync_direct_allocations(session, lease, list(remaining), now)
            self._sync_commitments(session, lease, remaining, now)
            session.flush()
            self._audit(
                session, actor_id=actor.id, action="lease.resized", resource_type="lease",
                resource_id=lease.id, result="success", before=before,
                after=self._lease_dict(session, lease),
                summary={"added": [gpu.gpu_uuid for gpu in added], "removed": remove_gpu_ids,
                         "resource_epoch": lease.resource_epoch}, now=now,
            )
            return {
                "lease": self._lease_dict(session, lease),
                "added_gpu_ids": [gpu.gpu_uuid for gpu in added],
                "removed_gpu_ids": list(remove_gpu_ids),
                "resource_epoch": lease.resource_epoch,
                "snapshot_revision": revision,
            }

        return self._write(operation)

    def _add_cards(
        self, session: Session, lease: Lease, request_data: RequestCreate, now: datetime
    ) -> list[GPUDevice]:
        self._check_target_versions(session, request_data)
        self._enforce_direct_group_selection(session, request_data.constraints, now=now)
        constraints = request_data.constraints
        self._check_project_request(session, request_data, now)
        project = session.get(Project, lease.project_id)
        gpu_usage, _lease_usage = self._project_usage(session)
        # The concurrency limit counts leases, and this adds none.
        if project.quota_gpus is not None and (
            gpu_usage[project.id] + constraints.gpu_count > project.quota_gpus
        ):
            raise BrokerError(
                "no_capacity", f"the project's GPU quota of {project.quota_gpus} is used up", status_code=409,
                details={"gpu_count": constraints.gpu_count,
                         "project_policy": f"quota {project.quota_gpus}"},
            )
        candidates, excluded = self._eligible_gpus(session, constraints=constraints, now=now)
        candidates, held_back = self._leave_queue_its_cards(session, request_data, candidates)
        if held_back:
            excluded["reserved_for_queue"] = held_back
        chosen = self._select_resources_in_group_partitions(session, candidates, constraints)
        if chosen is None:
            self._refuse_beyond_any_server(session, constraints, lease=lease)
            raise BrokerError(
                "no_capacity",
                f"not enough free GPUs (need {constraints.gpu_count})",
                status_code=409,
                details={"gpu_count": constraints.gpu_count, "candidate_count": len(candidates),
                         "excluded": excluded},
            )
        for gpu in chosen:
            card = session.scalar(select(LeaseResource).where(
                LeaseResource.lease_id == lease.id, LeaseResource.gpu_id == gpu.id
            ))
            if card is None:
                card = LeaseResource(lease_id=lease.id, gpu_id=gpu.id)
                session.add(card)
            card.active = True
            card.added_at = now
            card.released_at = None
            card.release_reason = None
            card.released_by = None
            card.idle_since = None
            card.keep_idle_windows = 0
        return list(chosen)

    @staticmethod
    def _sync_commitments(
        session: Session, lease: Lease, gpus: Iterable[GPUDevice], now: datetime
    ) -> None:
        wanted = {gpu.endpoint_id for gpu in gpus}
        constraints = json_load(lease.constraints_json)
        rows = {
            row.endpoint_id: row
            for row in session.scalars(select(LeaseEndpointCommitment).where(
                LeaseEndpointCommitment.lease_id == lease.id
            )).all()
        }
        for endpoint_id, row in rows.items():
            if endpoint_id not in wanted:
                session.delete(row)
        for endpoint_id in wanted - set(rows):
            session.add(LeaseEndpointCommitment(
                lease_id=lease.id, endpoint_id=endpoint_id,
                cpu_cores=constraints.get("cpu_cores") or 0.0,
                memory_mib=constraints.get("memory_mib") or 0, created_at=now,
            ))

    # ---- what an agent reads -------------------------------------------------------

    def lease_view(
        self,
        actor: ActorContext,
        *,
        lease_id: str | None,
        task: str | None,
        project_id: str | None,
        keep_idle: bool = False,
        include_entry: bool = False,
        heartbeat: bool = True,
        resume: bool = False,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Read without advancing liveness or the audit cursor unless the holder checks in."""

        if heartbeat:
            self._require_role(actor, MUTATING_ROLES)
        if (task is None) == (lease_id is None):
            raise BrokerError("run_required", "choose exactly one task or run", status_code=422)

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            if not heartbeat:
                job = (session.get(Job, lease_id) if lease_id is not None
                       else self._task_job(session, project_id or "", task or ""))
                if job is not None and job.project_id == project_id:
                    return {"task": job.task_ref, "job": self._job_views(session, now, jobs=[job])[job.id]}
            lease = (
                session.get(Lease, lease_id)
                if lease_id is not None
                else session.scalar(select(Lease).where(
                    Lease.project_id == project_id, Lease.task_ref == task, Lease.kind == "workload",
                ).order_by(Lease.released_at.is_(None).desc(), Lease.issued_at.desc()))
            )
            if lease is None or lease.kind != "workload":
                raise BrokerError("lease_not_found", "no such run", status_code=404)
            self._refuse_queue_held(actor, lease)
            if heartbeat and resume and lease.owner_session_id is None and lease.state in ACTIVE_LEASE_STATES:
                self._check_lease_version(lease, project_id, expected_epoch)
                if not actor.session_id or actor.session_project != lease.project_id:
                    raise BrokerError("lease_forbidden", "resume in this run's project", status_code=403)
                lease.owner_session_id = actor.session_id
                lease.actor_id = actor.id
                for allocation in self._allocations(session, lease.id):
                    allocation.actor_id = actor.id
                self._bump_revision(session, now)
                self._audit(
                    session, actor_id=actor.id, action="lease.taken_over", resource_type="lease",
                    resource_id=lease.id, result="success", summary={"from_session": None, "reason": "resume"}, now=now,
                )
            if heartbeat:
                lease = self._agent_lease(session, actor, lease.id)
            self._check_lease_version(lease, project_id, expected_epoch)
            changes = self._unseen_changes(session, lease, consume=heartbeat)
            scope = self._lease_constraints(lease)
            group = session.get(ServerGroup, scope.server_group_ids[0]) if scope.server_group_ids else None
            base = {
                "lease_id": lease.id, "state": lease.state, "task": lease.task_ref,
                "resource_epoch": lease.resource_epoch, "changes": changes,
                "return_pending": lease.pending_return is not None,
                "group": group.display_name if group else None,
                "server_id": scope.endpoint_ids[0] if scope.endpoint_ids else None,
                "servers": sorted({item.endpoint_id for item in self._allocations(session, lease.id)}),
            }
            if lease.state in TERMINAL_LEASE_STATES:
                return {**base, "ended": {"reason": lease.release_reason, "at": _iso(lease.released_at)}}
            if heartbeat:
                lease.last_heartbeat_at = now
            kept = self._keep_idle_cards(session, lease, actor, now) if heartbeat and keep_idle else None
            cards = self._active_cards(session, lease)
            at_risk = []
            working_endpoints = self._working_endpoints(session, cards, now)
            keepalive_endpoints = self._keepalive_enforced_endpoints(session, cards)
            for card in cards:
                idle_since = self._idle_anchor(card, now)
                if idle_since is None:
                    continue
                endpoint_id = session.get(GPUDevice, card.gpu_id).endpoint_id
                keepalive_enabled = endpoint_id in keepalive_endpoints
                reclaim_at = idle_since + timedelta(seconds=self._card_reclaim_after_seconds(
                    card,
                    working=endpoint_id in working_endpoints,
                    keepalive_enabled=keepalive_enabled,
                ))
                at_risk.append({
                    "gpu_id": self._gpu_uuid(session, card.gpu_id),
                    "reclaim_at": _iso(reclaim_at),
                    "windows_left": (
                        0 if keepalive_enabled else max(0, MAX_KEEP_IDLE_WINDOWS - card.keep_idle_windows)
                    ),
                })
            result: dict[str, Any] = {
                **base, "gpu_count": self._lease_card_count(session, lease),
                "gpus": self._held_models(session, lease, cards), "at_risk": at_risk,
            }
            if kept is not None:
                result["kept_idle"] = kept
            if include_entry:
                result["lease"] = self._lease_dict(session, lease)
                result["lease"]["process_keys"] = sorted(
                    self._process_key(process)
                    for card in cards for process in self._current_processes(session, card.gpu_id, now)
                )
            return result

        return self._write(operation) if heartbeat else self._read(operation)

    def _held_models(
        self, session: Session, lease: Lease, cards: Iterable[LeaseResource]
    ) -> list[dict[str, Any]]:
        """What a task's cards are, one line per model, so eight A800s read as one.

        A cluster's cards are the devices its allocation reports; until the
        node is observed their model is not known and reads as null.
        """

        held = [(gpu.name, gpu.total_vram_mib) for gpu in (session.get(GPUDevice, card.gpu_id) for card in cards)]
        held += [
            (device.get("name"), device.get("total_vram_mib"))
            for allocation in self._allocations(session, lease.id)
            if allocation.provider_id != "builtin"
            for location in json_load(allocation.locations_json)
            for device in location["devices"]
        ]
        return [
            {"name": name, "vram_mib": vram_mib, "count": count}
            for (name, vram_mib), count in Counter(held).items()
        ]

    @staticmethod
    def _unseen_changes(session: Session, lease: Lease, *, consume: bool) -> list[dict[str, Any]]:
        """What happened to this lease since its holder last asked."""

        events = session.scalars(select(AuditEvent).where(
            AuditEvent.resource_type == "lease",
            AuditEvent.resource_id == lease.id,
            AuditEvent.action.in_(LEASE_CHANGE_ACTIONS),
            AuditEvent.id > (lease.agent_seen_audit_id or 0),
        ).order_by(AuditEvent.id)).all()
        if consume and events:
            lease.agent_seen_audit_id = events[-1].id
        return [
            {"action": event.action.removeprefix("lease."), "at": _iso(event.created_at),
             **{key: value for key, value in json_load(event.summary_json).items()
                if key in {"reason", "reclaimed_gpu_count", "remaining_gpu_count", "added", "removed"}}}
            for event in events
        ]

    def agent_leases(self, actor: ActorContext, project_id: str | None) -> dict[str, Any]:
        """A session's own leases, what it could recover, and a count of the rest.

        ``abandoned`` names the other projects' tasks any agent may clear: the
        ones a person could clear in the App, minus any on a server that does
        not answer, where only a person may settle the ledger.
        """

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            leases = session.scalars(select(Lease).where(
                Lease.state.in_(ACTIVE_LEASE_STATES), Lease.kind == "workload"
            ).order_by(Lease.issued_at)).all()
            mine: list[dict[str, Any]] = []
            recoverable: list[dict[str, Any]] = []
            abandoned: list[dict[str, Any]] = []
            other_cards = 0
            for lease in leases:
                if self._held_for_queue(lease):
                    # A queued job's cards are listed with its job, below; a
                    # queue's idle ones belong to no task.
                    if lease.project_id != project_id:
                        other_cards += self._lease_card_count(session, lease)
                    continue
                row = {
                    "lease_id": lease.id,
                    "resource_epoch": lease.resource_epoch,
                    "task": lease.task_ref,
                    "project": lease.project_id,
                    "gpu_count": self._lease_card_count(session, lease),
                }
                if lease.owner_session_id is not None and lease.project_id == project_id:
                    # The project's other sessions can act on these directly.
                    mine.append(row)
                elif lease.owner_session_id is None and lease.project_id == project_id:
                    recoverable.append(row)
                else:
                    other_cards += row["gpu_count"]
                    if (left := self._left_by_holder(session, lease, now)) is not None:
                        abandoned.append({**row, **left})
            answer: dict[str, Any] = {
                "mine": mine, "recoverable": recoverable, "other_cards": other_cards, "abandoned": abandoned,
            }
            jobs = self._project_queue(session, project_id, now)
            if jobs:
                answer["jobs"] = jobs
            return answer

        return self._read(operation)

    def _left_by_holder(self, session: Session, lease: Lease, now: datetime) -> dict[str, Any] | None:
        """Where a task's holder has gone and left its cards empty, as last observed.

        The same verdict the App's release button reads. Clearing re-collects
        each server before it believes the cards are empty, so this listing is
        a pointer, not the proof.
        """

        resources = session.scalars(select(LeaseResource).where(
            LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
        )).all()
        servers = sorted({session.get(GPUDevice, resource.gpu_id).endpoint_id for resource in resources})
        if not servers or any(self._endpoint_is_unreachable(session, server, now) for server in servers):
            return None
        verdict = self._manual_release_verdict(
            session,
            lease,
            resources,
            {resource.gpu_id: self._current_processes(session, resource.gpu_id, now) for resource in resources},
            now,
            endpoint_unreachable=False,
        )
        if not verdict["allowed"]:
            return None
        quiet = self._lease_liveness_age_seconds(session, lease, resources, now)
        return {"servers": servers, "quiet_minutes": int(quiet // 60)}

    # ---- queued jobs -------------------------------------------------------------
    #
    # Each job goes to one server's queue, and that queue starts its jobs by
    # itself, in order, on the server (queue_runner.py), so it goes on while
    # this Mac sleeps or is away. The Mac decides what the server cannot know:
    # which server a job goes to, which cards its queue may use (a lease held
    # by ``queue:<server>``), and what to stop. When it can reach the server it
    # hands those over and replays what happened there since, moving cards from
    # the queue's lease into a running job's own lease (``job:<id>``) and back.

    @staticmethod
    def _is_job_lease(lease: Lease) -> bool:
        return (lease.owner_session_id or "").startswith(JOB_LEASE_OWNER_PREFIX)

    @staticmethod
    def _is_queue_lease(lease: Lease) -> bool:
        return (lease.owner_session_id or "").startswith(QUEUE_LEASE_OWNER_PREFIX)

    @classmethod
    def _held_for_queue(cls, lease: Lease) -> bool:
        """Cards a server's queue holds: idle ones it waits to use, or a running job's."""

        return cls._is_job_lease(lease) or cls._is_queue_lease(lease)

    @classmethod
    def _refuse_queue_held(cls, actor: ActorContext, lease: Lease) -> None:
        """Only the queue moves its own cards; anyone else would pull them from under a server."""

        if cls._held_for_queue(lease) and not cls._is_queue_actor(actor):
            raise BrokerError(
                "held_by_queue",
                "these cards belong to a queued job; inspect the job and use task_control",
                status_code=409,
            )

    @staticmethod
    def _is_queue_actor(actor: ActorContext) -> bool:
        return actor.id == SYSTEM_ACTOR_ID and (actor.session_id or "").startswith(QUEUE_LEASE_OWNER_PREFIX)

    @staticmethod
    def queue_actor(server_id: str) -> ActorContext:
        """A server's queue as a lease holder: ServerPilot itself, in that queue's own session."""

        return ActorContext(
            id=SYSTEM_ACTOR_ID,
            role="allocator",
            project_ids=frozenset({QUEUE_PROJECT_ID}),
            session_id=f"{QUEUE_LEASE_OWNER_PREFIX}{server_id}",
            session_project=QUEUE_PROJECT_ID,
        )

    @staticmethod
    def _queue_lease(session: Session, server_id: str) -> Lease | None:
        return session.scalar(select(Lease).where(
            Lease.owner_session_id == f"{QUEUE_LEASE_OWNER_PREFIX}{server_id}",
            Lease.released_at.is_(None),
        ))

    @staticmethod
    def _active_cards(session: Session, lease: Lease) -> list[LeaseResource]:
        return list(session.scalars(select(LeaseResource).where(
            LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True),
        )).all())

    @staticmethod
    def _run_id(job: Job) -> str:
        """This attempt's directory on the server, so a retry never reads the last one's exit."""

        return f"{job.id}-{job.attempts + 1}"

    @staticmethod
    def _active_job(session: Session, project_id: str, task: str) -> Job | None:
        return session.scalar(select(Job).where(
            Job.project_id == project_id, Job.task_ref == task, Job.ended_at.is_(None),
        ))

    def _task_job(self, session: Session, project_id: str, task: str) -> Job | None:
        """The job a task name means: one in play, or the last one, if no lease took the name since."""

        active = self._active_job(session, project_id, task)
        if active is not None:
            return active
        if self._find_task_lease(session, project_id, task) is not None:
            return None
        last = session.scalar(select(Job).where(
            Job.project_id == project_id, Job.task_ref == task,
            Job.ended_at >= utcnow() - timedelta(seconds=JOB_RECENT_SECONDS),
        ).order_by(Job.ended_at.desc(), Job.sequence.desc()))
        if last is not None and session.scalar(select(Lease.id).where(
            Lease.kind == "workload", Lease.project_id == project_id, Lease.task_ref == task,
            Lease.issued_at >= last.ended_at,
            or_(Lease.owner_session_id.is_(None), ~Lease.owner_session_id.like(f"{JOB_LEASE_OWNER_PREFIX}%")),
        ).limit(1)) is not None:
            return None
        return last

    @staticmethod
    def _job_server_ids(session: Session, group_id: str | None, pinned: str | None) -> tuple[str, ...]:
        """The direct servers a job may run on; a cluster brings its own scheduler."""

        from serverpilot.plugins import is_plugin_profile

        endpoints = session.scalars(select(Endpoint)).all()
        if pinned is not None:
            chosen = [
                item for item in endpoints
                if item.id == pinned and (group_id is None or item.server_group_id == group_id)
            ]
        elif group_id is not None:
            chosen = [item for item in endpoints if item.server_group_id == group_id]
        else:
            chosen = [item for item in endpoints if item.server_group_id is None]
        return tuple(sorted(item.id for item in chosen if not is_plugin_profile(item.observation_profile)))

    @staticmethod
    def _server_card_totals(session: Session) -> Counter[str]:
        return Counter(session.scalars(select(GPUDevice.endpoint_id).where(
            GPUDevice.present.is_(True), GPUDevice.cuda_ordinal.is_not(None),
        )).all())

    def _check_job_scope(self, session: Session, spec: JobSpec, now: datetime) -> None:
        if spec.max_gpus is not None and spec.max_gpus < spec.gpu_count:
            raise BrokerError(
                "invalid_gpu_range", "max_gpus must be at least gpu_count", status_code=422,
                details={"task": spec.task},
            )
        constraints = ResourceConstraints(
            gpu_count=spec.gpu_count,
            same_host=True,
            server_group_ids=[spec.server_group_id] if spec.server_group_id else [],
            endpoint_ids=[spec.server_id] if spec.server_id else [],
        )
        self._require_known_scope(session, constraints)
        self._enforce_direct_group_selection(session, constraints, now=now)
        servers = self._job_server_ids(session, spec.server_group_id, spec.server_id)
        if not servers:
            raise BrokerError(
                "no_direct_server",
                "the queue runs jobs on directly connected servers, and none is in reach",
                status_code=409, details={"task": spec.task},
            )
        totals = self._server_card_totals(session)
        largest = max((totals[server] for server in servers), default=0)
        if spec.gpu_count > largest:
            unknown = session.scalar(select(func.count()).select_from(Endpoint).where(
                Endpoint.id.in_(servers), Endpoint.resource_kind == "unknown",
            ))
            if unknown:
                raise BrokerError(
                    "no_capacity", "capacity is unknown until collection succeeds", status_code=409,
                    details={"task": spec.task, "gpu_count": spec.gpu_count, "retry_after_seconds": 30,
                             "reason": "unknown_capacity", "excluded": {"unknown_capacity": unknown}},
                )
            raise BrokerError(
                "gpu_count_too_large",
                f"no server in reach has {spec.gpu_count} GPUs; the most is {largest}",
                status_code=409, details={"task": spec.task, "largest_server": largest},
            )

    _JOB_COMMAND_SUMMARY_CHARS = 240

    @classmethod
    def _command_summary(cls, command: str) -> str:
        """One-line command preview so agents can spot stale checkouts or scripts."""

        compact = " ".join(command.split())
        if len(compact) <= cls._JOB_COMMAND_SUMMARY_CHARS:
            return compact
        return compact[: cls._JOB_COMMAND_SUMMARY_CHARS - 1].rstrip() + "…"

    @staticmethod
    def _job_command_signature(
        command: str,
        cwd: str | None,
        server_group_id: str | None,
        pinned_endpoint_id: str | None,
    ) -> tuple[str, str, str | None, str | None]:
        return (
            command.strip(),
            (cwd or "").strip().rstrip("/"),
            server_group_id,
            pinned_endpoint_id,
        )

    def submit_jobs(
        self,
        actor: ActorContext,
        *,
        project_id: str,
        jobs: list[JobSpec],
        replace: bool = False,
        authorized_once: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Put commands in the queue, in the order given, or update queued ones in place."""

        self._require_role(actor, MUTATING_ROLES)
        names = [spec.task for spec in jobs]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise BrokerError(
                "duplicate_task", "each job in one call needs its own task name", status_code=422,
                details={"tasks": repeated},
            )

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            fingerprint = hashlib.sha256(json_dump({
                "project": project_id, "replace": replace, "authorized_once": authorized_once,
                "jobs": [spec.model_dump() for spec in jobs],
            }).encode()).hexdigest()
            if idempotency_key is not None:
                prior = self._idempotent(session, actor=actor, action="jobs.submit", key=idempotency_key)
                if prior is not None:
                    if prior["fingerprint"] != fingerprint:
                        raise BrokerError("idempotency_conflict", "the batch request changed", status_code=409)
                    return prior["result"]
            self._ensure_claim_project(session, project_id, now)
            preexisting = session.scalars(select(Job).where(
                Job.project_id == project_id, Job.ended_at.is_(None),
            ).order_by(Job.sequence)).all()
            preexisting_by_task = {job.task_ref: job for job in preexisting}

            replacing: dict[str, Job] = {}
            taken: list[str] = []
            existing_details: list[dict[str, Any]] = []
            for spec in jobs:
                name = spec.task
                active_job = preexisting_by_task.get(name)
                if replace:
                    self._guard_job(active_job, job_id=spec.job_id, attempt=spec.attempt, version=spec.version)
                elif any(value is not None for value in (spec.job_id, spec.attempt, spec.version)):
                    raise BrokerError("job_changed", "submit cannot replace a job", status_code=409)
                if active_job is not None:
                    if replace and active_job.state == "queued":
                        replacing[name] = active_job
                        continue
                    taken.append(name)
                    existing_details.append({"task": name, "kind": "job", "state": active_job.state})
                    continue
                active_lease = self._find_task_lease(session, project_id, name)
                if active_lease is not None:
                    taken.append(name)
                    existing_details.append({"task": name, "kind": "lease", "state": active_lease.state})
            if taken:
                message = (
                    "these tasks are already running, stopping, or held as active leases "
                    "and cannot be replaced in place"
                    if replace
                    else "these task names are already in use in this project"
                )
                raise BrokerError(
                    "task_already_held", message, status_code=409,
                    details={"tasks": taken, "existing": existing_details, "replace": replace},
                )

            for spec in jobs:
                self._check_target_versions(session, spec)
                self._check_project_queue(session, project_id, spec, now, authorized_once)
                self._check_job_scope(session, spec, now)

            # Until remote confirmation, either side of a pending edit may run.
            # A pending stop may likewise fail when the observed state changes.
            replacing_ids = {job.id for job in replacing.values()}
            existing_by_sig: dict[tuple[str, str, str | None, str | None], Job] = {}
            for existing_job in preexisting:
                if existing_job.id in replacing_ids:
                    continue
                sig = self._job_command_signature(
                    existing_job.command,
                    existing_job.cwd,
                    existing_job.server_group_id,
                    existing_job.pinned_endpoint_id,
                )
                existing_by_sig.setdefault(sig, existing_job)
                if existing_job.pending_edit_json:
                    fields = json_load(existing_job.pending_edit_json)["fields"]
                    if "command" in fields:
                        pending_sig = self._job_command_signature(
                            fields["command"], fields["cwd"], fields["server_group_id"], fields["pinned_endpoint_id"],
                        )
                        existing_by_sig.setdefault(pending_sig, existing_job)
            duplicate_commands: list[dict[str, Any]] = []
            for spec in jobs:
                sig = self._job_command_signature(
                    spec.command, spec.cwd, spec.server_group_id, spec.server_id
                )
                match = existing_by_sig.get(sig)
                if match is not None:
                    duplicate_commands.append({
                        "task": spec.task,
                        "existing_task": match.task_ref,
                        "existing_state": match.state,
                    })
            if duplicate_commands:
                raise BrokerError(
                    "duplicate_command",
                    "an active job in this project already runs the same command",
                    status_code=409,
                    details={"duplicates": duplicate_commands},
                )

            sequence = session.scalar(select(func.max(Job.sequence))) or 0
            batch_id = secrets.token_hex(16)
            touched: list[Job] = []
            replaced_names: list[str] = []
            created_count = 0
            by_name: dict[str, Job] = {}
            edits: dict[str, dict[str, Any]] = {}
            for spec in jobs:
                target = replacing.get(spec.task)
                # A job waits only for jobs handed over before it, here or in
                # an earlier call, so no chain can wait on itself and queue
                # sequence stays topological for the planner.
                after_ids: list[str] = []
                for name in spec.after:
                    other = by_name.get(name) or self._task_job(session, project_id, name)
                    if other is None:
                        raise BrokerError(
                            "unknown_dependency",
                            f"{spec.task} waits for {name}, which is not a job of this project handed over before it",
                            status_code=422, details={"task": spec.task, "after": name},
                        )
                    if target is not None:
                        if other.id == target.id:
                            raise BrokerError(
                                "unknown_dependency",
                                f"{spec.task} cannot wait for itself",
                                status_code=422, details={"task": spec.task, "after": name},
                            )
                        if other.state == "queued" and other.sequence >= target.sequence:
                            raise BrokerError(
                                "unknown_dependency",
                                f"{spec.task} cannot wait for {name}, which is queued after it; "
                                "cancel and re-queue to change order",
                                status_code=422, details={"task": spec.task, "after": name},
                            )
                    after_ids.append(other.id)
                if target is not None:
                    edits[target.id] = {
                        "actor_id": actor.id, "command": spec.command, "cwd": spec.cwd,
                        "gpu_min": spec.gpu_count, "gpu_max": spec.max_gpus or spec.gpu_count,
                        "server_group_id": spec.server_group_id, "pinned_endpoint_id": spec.server_id,
                        "duration_seconds": spec.duration_seconds, "after_json": json_dump(after_ids),
                        "retries": target.attempts + spec.retries, "authorized_once": authorized_once,
                        "exit_code": None, "end_reason": None, "reported_progress": None,
                        "reported_progress_text": None, "log_path": None,
                    }
                    job = target
                    replaced_names.append(spec.task)
                else:
                    sequence += 1
                    job = Job(
                        id=secrets.token_hex(16), sequence=sequence, batch_id=batch_id,
                        actor_id=actor.id, project_id=project_id, task_ref=spec.task,
                        command=spec.command, cwd=spec.cwd, gpu_min=spec.gpu_count,
                        gpu_max=spec.max_gpus or spec.gpu_count, server_group_id=spec.server_group_id,
                        pinned_endpoint_id=spec.server_id, duration_seconds=spec.duration_seconds,
                        after_json=json_dump(after_ids), retries=spec.retries, attempts=0,
                        state="queued", submitted_at=now, authorized_once=authorized_once,
                    )
                    session.add(job)
                    created_count += 1
                touched.append(job)
                by_name[spec.task] = job
            if edits:
                self._stage_edits(session, touched, "replace", edits)
            session.flush()
            # Placed at once, so their cards are kept for them from now on.
            self._assign_jobs(session, now, rebalance=False)
            summary: dict[str, Any] = {"project": project_id, "tasks": names}
            if replaced_names:
                summary["replaced"] = replaced_names
            self._audit(
                session, actor_id=actor.id,
                action="jobs.replaced" if replaced_names and created_count == 0 else "jobs.submitted",
                resource_type="job_batch", resource_id=batch_id, result="success",
                summary=summary, now=now,
            )
            self._bump_revision(session, now)
            touched_ids = {job.id for job in touched}
            waiting = [job for job in preexisting if job.id not in touched_ids and job.state == "queued"]
            views = self._job_views(session, now, jobs=touched + waiting)
            other_queued = [self._compact_queue_entry(views[job.id]) for job in waiting]
            result: dict[str, Any] = {
                "batch_id": batch_id,
                "jobs": [views[job.id] for job in touched],
            }
            if replaced_names:
                result["pending_replacements" if touched[0].pending_edit_json else "replaced"] = replaced_names
            if other_queued:
                result["existing_queued"] = other_queued[:20]
            if idempotency_key is not None:
                self._remember_idempotency(
                    session, actor=actor, action="jobs.submit", key=idempotency_key,
                    response={"result": result, "fingerprint": fingerprint}, now=now,
                )
            return result

        return self._write(operation)

    def _queue_order(self, session: Session) -> list[Job]:
        """Queued jobs in the order they get cards.

        Projects take turns by their weight, so one agent queueing a hundred
        runs does not make every other project wait for all of them; inside a
        project, jobs keep the order they were handed over in.
        """

        queued = session.scalars(select(Job).where(Job.state == "queued").order_by(Job.sequence)).all()
        weights = {project.id: max(project.weight, 1) for project in session.scalars(select(Project)).all()}
        turns: Counter[str] = Counter()
        keyed: list[tuple[float, int, Job]] = []
        for job in queued:
            turns[job.project_id] += 1
            keyed.append((turns[job.project_id] / weights.get(job.project_id, 1), job.sequence, job))
        return [job for _turn, _sequence, job in sorted(keyed, key=lambda item: (item[0], item[1]))]

    @staticmethod
    def _job_predecessors(session: Session, job: Job) -> list[Job]:
        return [other for other_id in json_load(job.after_json) if (other := session.get(Job, other_id)) is not None]

    @staticmethod
    def _job_server(job: Job) -> str | None:
        """The server whose queue has, or is about to have, this job.

        ``moving_to`` names the server a job goes to once its present one gives
        it back; empty, it is to be given back and placed again.
        """

        return job.moving_to or job.endpoint_id

    def _fits_server(self, session: Session, job: Job, server: str, totals: Counter[str]) -> bool:
        """Whether this server's queue may hold the job: in its reach, big enough, beside what it waits for."""

        return (
            server in self._job_server_ids(session, job.server_group_id, job.pinned_endpoint_id)
            and totals[server] >= job.gpu_min
            and all(
                self._job_server(other) == server
                for other in self._job_predecessors(session, job) if other.state != "succeeded"
            )
        )

    def _queue_cards(self, session: Session) -> tuple[Counter[str], Counter[str]]:
        """Per server, the queue's idle cards and the cards its running jobs hold."""

        idle: Counter[str] = Counter()
        busy: Counter[str] = Counter()
        for lease in session.scalars(select(Lease).where(
            Lease.state.in_(ACTIVE_LEASE_STATES), Lease.kind == "workload",
            or_(
                Lease.owner_session_id.like(f"{QUEUE_LEASE_OWNER_PREFIX}%"),
                Lease.owner_session_id.like(f"{JOB_LEASE_OWNER_PREFIX}%"),
            ),
        )).all():
            counter = idle if self._is_queue_lease(lease) else busy
            for card in self._active_cards(session, lease):
                gpu = session.get(GPUDevice, card.gpu_id)
                if gpu is not None and gpu.present:
                    counter[gpu.endpoint_id] += 1
        return idle, busy

    def _queue_needs(
        self, session: Session, *, order: list[Job] | None = None, ledger: Ledger | None = None,
        peaks: Counter[tuple[str, str]] | None = None,
    ) -> dict[str, dict[str, int]]:
        """Per server with queued work: the cards its queue wants, holds idle, and has running.

        A queue starts its jobs strictly in order, so it wants cards for the
        jobs up to the first that waits for another to end; for that one, only
        what it needs beyond the cards those it waits for give back. That much
        lets the server carry on by itself while this Mac is away. As far as the
        server has them; with nothing waiting, only what its running jobs hold.
        """

        totals = self._server_card_totals(session)
        idle, busy = self._queue_cards(session)
        if ledger is None and session.scalar(select(ProjectDelegation.project_id).limit(1)):
            ledger = self._project_ledger(session, utcnow())
        if peaks is None:
            peaks = Counter()
        waiting: Counter[str] = Counter()
        blocked: set[str] = set()
        if order is None:
            order = self._queue_order(session)
        # Do not reserve the same remaining budget on every candidate host
        # before the first sync. A host unable to start even the minimum
        # leaves the decision open to the next one in line.
        planned: Counter[str] = Counter()
        local: Counter[tuple[str, str]] = Counter()
        ready = self._queue_free(session, ledger.now) + busy if ledger and ledger.policies and order else Counter()
        for job in order:
            server = self._job_server(job)
            if server is None or server in blocked:
                continue
            key = job.project_id, server
            additional = job.gpu_max
            if ledger is not None and job.project_id in ledger.policies:
                budget = ledger.available(
                    job.project_id, server, totals[server], planned_elsewhere=planned[job.project_id] - local[key],
                )
                if ledger.blocked(job, server) or budget < job.gpu_min:
                    continue
                additional = min(additional, max(0, budget - ledger.running[key] - peaks[key]))
            unfinished = [other for other in self._job_predecessors(session, job) if other.state != "succeeded"]
            if unfinished:
                returned = sum(
                    other.gpu_count or other.gpu_min for other in unfinished if self._job_server(other) == server
                )
                additional = min(additional, max(job.gpu_max - returned, 0))
                blocked.add(server)
            peaks[key] += additional
            waiting[server] += additional
            if ledger and job.project_id in ledger.policies and ready[server] >= job.gpu_min:
                offer = min(ready[server], peaks[key] + ledger.running[key])
                extra = max(0, offer - ledger.charged[key])
                planned[job.project_id] += extra - local[key]
                local[key] = extra
        needs: dict[str, dict[str, int]] = {}
        for server in set(idle) | set(busy) | set(waiting):
            room = max(totals[server] - busy[server], 0)
            want = busy[server] + min(room, waiting[server])
            needs[server] = {
                "want": want,
                "short": max(want - idle[server] - busy[server], 0),
                "idle": idle[server],
                "busy": busy[server],
                "waiting": waiting[server],
            }
        return needs

    def _outside_queue_capacity(
        self, session: Session, free: Counter[str], order: list[Job],
    ) -> Counter[str]:
        """Per-host capacity left for ordinary claims after the queue takes its share."""

        if not order:
            return free
        needs = self._queue_needs(session, order=order)
        return free - Counter({server: need["short"] for server, need in needs.items()})

    def _leave_queue_its_cards(
        self, session: Session, request_data: RequestCreate, candidates: list[GPUDevice]
    ) -> tuple[list[GPUDevice], int]:
        """The cards a claim outside the queue may take: none a server's queue is waiting for.

        A queue with jobs waiting takes free cards on its server as they come;
        until it has, they are kept for it. The queue's own claims are not held back.
        """

        if request_data.project_id == QUEUE_PROJECT_ID:
            return candidates, 0
        free = Counter(gpu.endpoint_id for gpu in candidates)
        available = self._outside_queue_capacity(session, free, self._queue_order(session))
        if available == free:
            return candidates, 0
        kept: list[GPUDevice] = []
        taken: Counter[str] = Counter()
        held_back = 0
        for gpu in candidates:
            if taken[gpu.endpoint_id] < available[gpu.endpoint_id]:
                kept.append(gpu)
                taken[gpu.endpoint_id] += 1
            else:
                held_back += 1
        return kept, held_back

    def _queue_free(self, session: Session, now: datetime) -> Counter[str]:
        """Per server, cards a queue could start a job on now: its own idle ones, and free ones."""

        eligible, _excluded = self._eligible_gpus(
            session, constraints=ResourceConstraints(gpu_count=1), now=now,
            include_reclaimable_keepalive=True,
        )
        idle, _busy = self._queue_cards(session)
        return Counter(gpu.endpoint_id for gpu in eligible) + idle

    def _job_estimates(self, session: Session, order: list[Job], now: datetime) -> dict[str, Estimate]:
        """When each waiting job is expected to start, server by server, in its queue's order."""

        by_server: dict[str, list[Job]] = defaultdict(list)
        for job in order:
            server = self._job_server(job)
            if server is not None:
                by_server[server].append(job)
        if not by_server:
            return {}
        totals = self._server_card_totals(session)
        free = self._queue_free(session, now)
        releases: dict[str, Counter[datetime]] = defaultdict(Counter)
        for lease in session.scalars(select(Lease).where(
            Lease.state.in_(ACTIVE_LEASE_STATES), Lease.kind == "workload",
        )).all():
            if lease.duration_seconds >= UNDECLARED_DURATION_SECONDS or self._is_queue_lease(lease):
                continue
            ends = (_as_utc(lease.issued_at) or now) + timedelta(seconds=lease.duration_seconds)
            if ends <= now:
                # Past its own estimate: when it ends is no longer known.
                continue
            for card in self._active_cards(session, lease):
                gpu = session.get(GPUDevice, card.gpu_id)
                if gpu is not None:
                    releases[gpu.endpoint_id][ends] += 1
        known_ends: dict[str, datetime | None] = {}
        for job in session.scalars(select(Job).where(Job.state.in_(("starting", "running", "stopping")))).all():
            started = _as_utc(job.started_at)
            ends = started + timedelta(seconds=job.duration_seconds) if started and job.duration_seconds else None
            known_ends[job.id] = ends if ends is not None and ends > now else None
        estimates: dict[str, Estimate] = {}
        for server, jobs in by_server.items():
            planned = [
                QueuedJob(
                    job.id, job.gpu_min, job.gpu_max, job.duration_seconds,
                    tuple(other.id for other in self._job_predecessors(session, job) if other.state != "succeeded"),
                )
                for job in jobs
            ]
            lane = PlannedServer(server, totals[server], free[server], tuple(sorted(releases[server].items())))
            for item in estimate_jobs(lane, planned, now, known_ends=known_ends):
                estimates[item.job_id] = item
        return estimates

    @staticmethod
    def _visible_jobs(actor: ActorContext) -> Select[tuple[Job]]:
        query = select(Job)
        if not actor.is_admin:
            query = query.where(or_(Job.actor_id == actor.id, Job.project_id.in_(actor.project_ids)))
        return query

    def _listed_jobs(
        self, session: Session, actor: ActorContext, now: datetime, *,
        active_only: bool = False, project_id: str | None = None, order: list[Job] | None = None,
    ) -> list[dict[str, Any]]:
        query = self._visible_jobs(actor)
        if project_id is not None:
            query = query.where(Job.project_id == project_id)
        window = Job.ended_at.is_(None)
        if not active_only:
            window = or_(window, Job.ended_at >= now - timedelta(seconds=JOB_RECENT_SECONDS))
        jobs = session.scalars(query.where(window).order_by(Job.sequence)).all()
        return list(self._job_views(session, now, jobs=jobs, order=order).values()) if jobs else []

    def _job_record(self, job: Job, planned: Estimate | None = None) -> dict[str, Any]:
        """Fields shared by the queue and results, with no dependency or scheduling queries."""

        pending = self._job_action(job)
        delivery = (
            "ended" if job.ended_at is not None else "running" if job.started_at is not None else
            "local" if job.delivered_hash is None else "sending" if job.delivered_hash == "sending" else "received"
        )
        return {
            "job_id": job.id, "task": job.task_ref, "project_id": job.project_id,
            "version": str(job.queue_revision), "pending_action": pending, "control_result": job.control_result,
            "delivery": delivery,
            "offline_ready": bool(job.offline_ready and not pending and delivery in {"received", "running"}),
            "actor_id": job.actor_id, "batch_id": job.batch_id, "state": job.state,
            "command": job.command, "cwd": job.cwd,
            "gpu_min": job.gpu_min, "gpu_max": job.gpu_max,
            "gpu_count": job.gpu_count or (planned.gpu_count if planned else job.gpu_min),
            "duration_seconds": job.duration_seconds,
            "server_group_id": job.server_group_id,
            "server_id": job.endpoint_id,
            "pinned_server_id": job.pinned_endpoint_id,
            "moving_to": job.moving_to,
            "submitted_at": _iso(job.submitted_at), "started_at": _iso(job.started_at),
            "ended_at": _iso(job.ended_at),
            "exit_code": job.exit_code, "end_reason": job.end_reason,
            "log_path": job.log_path, "lease_id": job.lease_id,
            "attempt": max(1, job.attempts + int(job.ended_at is None or (
                job.started_at is None and job.state in {"cancelled", "skipped"}
            ))),
            "retries": job.retries,
        }

    def _job_views(
        self, session: Session, now: datetime, *, jobs: Iterable[Job], order: list[Job] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Project only the requested rows, keeping queue positions and estimates global."""

        if order is None:
            order = self._queue_order(session)
        estimates = self._job_estimates(session, order, now)
        ledger = self._project_ledger(session, now) if session.scalar(select(ProjectDelegation.project_id).limit(1)) else None
        positions = {job.id: index + 1 for index, job in enumerate(order)}
        synced = {row.endpoint_id: row for row in session.scalars(select(ServerQueue)).all()}
        names = dict(session.execute(select(ServerGroup.id, ServerGroup.display_name)).all())
        views: dict[str, dict[str, Any]] = {}
        for job in jobs:
            planned = estimates.get(job.id)
            started = _as_utc(job.started_at)
            expected_start = planned.start if planned is not None else started
            duration = job.duration_seconds
            progress: float | None = None
            if job.state == "succeeded":
                progress = 1.0
            elif job.reported_progress is not None and job.ended_at is None:
                progress = round(min(max(job.reported_progress, 0.0), 1.0), 4)
            elif started is not None and duration and job.ended_at is None:
                progress = round(min((now - started).total_seconds() / duration, 1.0), 4)
            predecessors = self._job_predecessors(session, job)
            view: dict[str, Any] = {
                **self._job_record(job, planned),
                "server_group_name": names.get(job.server_group_id),
                "expected_start": _iso(expected_start),
                "expected_end": _iso(expected_start + timedelta(seconds=duration))
                if expected_start is not None and duration else None,
                "progress": progress,
                "progress_source": (
                    None if progress is None else "exit" if job.ended_at is not None else
                    "reported" if job.reported_progress is not None else "estimated"
                ),
                "reported_progress": job.reported_progress,
                "progress_label": job.reported_progress_text,
                "after": [other.task_ref for other in predecessors],
                "waiting_for": [
                    other.task_ref for other in predecessors if other.state != "succeeded"
                ] if job.state == "queued" else [],
            }
            if job.ended_at is None and (server := view["server_id"]) is not None:
                # When this Mac last heard from that server's queue; the queue
                # runs on whether or not it has heard since.
                status = synced.get(server)
                view["synced_at"] = _iso(status.synced_at) if status else None
                view["sync_error"] = status.sync_error if status else None
            if job.state == "queued":
                view["wait_reason"] = (
                    "sync" if view.get("sync_error") or view["pending_action"] else
                    "dependency" if view["waiting_for"] else "placement" if not job.endpoint_id else
                    "sync" if view["delivery"] != "received" else "capacity"
                )
            if job.state == "queued" and job.gpu_max > job.gpu_min:
                view["max_gpus"] = job.gpu_max
            if job.id in positions:
                view["position"] = positions[job.id]
            if ledger and job.state == "queued" and job.project_id in ledger.policies:
                target = self._job_server(job) or job.pinned_endpoint_id
                reason = ledger.wait_reason(job, target)
                if reason:
                    view.update(
                        blocked_by=reason, wait_reason=reason, expected_start=None, expected_end=None,
                        offline_ready=False, gpu_count=job.gpu_min,
                    )
                elif target:
                    view["gpu_count"] = ledger.available(job.project_id, target, view["gpu_count"])
                if ledger.pending(job):
                    view["project_change_pending"] = True
                    view["offline_ready"] = False
            views[job.id] = view
        return views

    def _compact_queue_entry(self, view: dict[str, Any]) -> dict[str, Any]:
        keys = (
            "job_id", "attempt", "version", "pinned_server_id", "pending_action",
            "control_result", "delivery", "offline_ready", "wait_reason",
            "task", "state", "position", "server_id", "gpu_count", "max_gpus",
            "duration_seconds", "expected_start", "progress", "progress_label", "blocked_by", "project_change_pending",
        )
        row = {key: view[key] for key in keys if view.get(key) is not None}
        if view.get("server_group_name"):
            row["group"] = view["server_group_name"]
        if view.get("waiting_for"):
            row["waiting_for"] = view["waiting_for"]
        if view.get("command"):
            row["command"] = self._command_summary(view["command"])
        if view.get("cwd"):
            row["cwd"] = view["cwd"]
        return row

    def _project_queue(self, session: Session, project_id: str | None, now: datetime) -> dict[str, Any]:
        """A project's queue as an agent reads it: what is in play, and how the rest ended."""

        if project_id is None:
            return {}
        active = session.scalars(select(Job).where(
            Job.project_id == project_id, Job.ended_at.is_(None),
        ).order_by(Job.sequence)).all()
        ended = dict(session.execute(
            select(Job.state, func.count()).where(
                Job.project_id == project_id, Job.ended_at >= now - timedelta(seconds=JOB_RECENT_SECONDS),
            ).group_by(Job.state)
        ).all())
        if not active and not ended:
            return {}
        views = self._job_views(session, now, jobs=active) if active else {}
        queue: dict[str, Any] = {"active": [self._compact_queue_entry(view) for view in views.values()]}
        if ended:
            queue["ended_today"] = ended
        return queue

    def jobs(self, actor: ActorContext, project_id: str | None = None) -> list[dict[str, Any]]:
        return self._read(lambda session: self._listed_jobs(session, actor, utcnow(), project_id=project_id))

    def job_history(
        self, actor: ActorContext, *, page: int, page_size: int, outcome: JobHistoryFilter, search: str,
    ) -> dict[str, Any]:
        """Read counts and one page from the same 24-hour window, newest first."""

        def operation(session: Session) -> dict[str, Any]:
            # sqlite3 does not start a transaction for SELECTs. Keep counts and
            # rows consistent even when a server reports a finish mid-request.
            session.execute(text("BEGIN"))
            recent = self._visible_jobs(actor).where(
                Job.ended_at >= utcnow() - timedelta(seconds=JOB_RECENT_SECONDS)
            )
            category = case(
                (Job.state == "succeeded", "succeeded"),
                (Job.state.in_(("failed", "lost")), "failed"),
                else_="other",
            )
            counts = {"succeeded": 0, "failed": 0, "other": 0}
            counts.update(session.execute(recent.with_only_columns(category, func.count()).group_by(category)).all())
            counts["all"] = sum(counts.values())

            matches = recent if outcome == "all" else recent.where(category == outcome)
            needle = search_key(search.strip())
            total = counts[outcome]
            if needle:
                matches = matches.where(or_(
                    func.instr(func.search_key(Job.task_ref), needle) > 0,
                    func.instr(func.search_key(Job.project_id), needle) > 0,
                ))
                total = session.scalar(matches.with_only_columns(func.count())) or 0
            number = min(page, max(1, (total + page_size - 1) // page_size))
            rows = session.scalars(
                matches.order_by(Job.ended_at.desc(), Job.sequence.desc())
                .offset((number - 1) * page_size).limit(page_size)
            )
            names = dict(session.execute(select(ServerGroup.id, ServerGroup.display_name)).all())
            return {
                "jobs": [{**self._job_record(job), "server_group_name": names.get(job.server_group_id)} for job in rows],
                "counts": counts, "total": total, "page": number, "page_size": page_size,
            }

        return self._read(operation)

    @staticmethod
    def _job_action(job: Job) -> str | None:
        if job.state == "stopping":
            return "stop_running" if job.started_at else "cancel_waiting"
        return json_load(job.pending_edit_json)["action"] if job.pending_edit_json else None

    @staticmethod
    def _guard_job(
        job: Job | None, *, job_id: str | None, attempt: int | None, version: str | None,
        allow_moving: bool = False,
    ) -> Job:
        if (job is None or job.id != job_id or job.ended_at is not None
                or job.attempts + 1 != attempt or str(job.queue_revision) != version
                or job.pending_edit_json or (not allow_moving and job.moving_to is not None)):
            raise BrokerError(
                "job_changed", "read the current job and confirm the action again", status_code=409,
            )
        return job

    def _stage_edits(
        self, session: Session, jobs: list[Job], action: str, edits: dict[str, dict[str, Any]],
    ) -> None:
        """Keep the true command until every server has confirmed the edit is safe.

        A disconnected server can already be running a job still shown as
        queued. Freeze the selected pending records under each runner's lock,
        then commit the whole edit or discard it. Releasing a freeze uses the
        normal, retryable order update.
        """

        if session.scalar(select(Job.id).where(
            Job.project_id == jobs[0].project_id, Job.pending_edit_json.is_not(None),
        )) is not None:
            raise BrokerError("job_changed", "a prior edit is awaiting remote confirmation", status_code=409)
        for job in jobs:
            job.control_result = None
            job.offline_ready = False
            fields = edits[job.id]
            recipient = session.get(Endpoint, fields["pinned_endpoint_id"]) if fields.get("pinned_endpoint_id") else None
            job.pending_edit_json = json_dump({
                "action": action, "attempt": job.attempts + 1, "fields": fields,
                "recipient_version": directory.version(recipient) if recipient else None,
                "ack": job.delivered_hash is None,
            })
        self._finish_edits(session, jobs[0].project_id)

    @staticmethod
    def _finish_edits(session: Session, project_id: str, *, abort: bool = False) -> bool:
        pending = [(job, json_load(job.pending_edit_json)) for job in session.scalars(select(Job).where(
            Job.project_id == project_id, Job.pending_edit_json.is_not(None),
        ))]
        if not pending:
            return False
        abort = abort or any(
            job.state != "queued" or job.attempts + 1 != edit["attempt"] for job, edit in pending
        )
        if not abort and not all(edit["ack"] for _, edit in pending):
            return False
        for _, edit in pending:
            if edit.get("recipient_version"):
                recipient = session.get(Endpoint, edit["fields"]["pinned_endpoint_id"])
                if recipient is None or directory.version(recipient) != edit["recipient_version"]:
                    abort = True
                    break
        if not abort and pending[0][1]["action"] == "reorder":
            # Release unique positive positions before swapping them.
            for job, _ in pending:
                job.sequence = -job.sequence
            session.flush()
        for job, edit in pending:
            # Readers during a pending edit still saw the previous command.
            # Invalidate their observations only when the edit is resolved.
            job.queue_revision += 1
            job.pending_edit_json = None
            if abort:
                job.control_result = "job_changed"
            else:
                for field, value in edit["fields"].items():
                    setattr(job, field, value)
                if job.delivered_hash is not None:
                    job.delivered_hash = "sending"
        session.flush()
        return True

    def reorder_jobs(self, actor: ActorContext, *, project_id: str, jobs: list[JobRef]) -> dict[str, Any]:
        """Permute only the selected waiting slots. Never invert a dependency."""

        self._require_role(actor, MUTATING_ROLES)
        if not (actor.is_admin or project_id in actor.project_ids or project_id == actor.session_project):
            raise BrokerError("job_forbidden", "these jobs belong to another project", status_code=403)
        if len(jobs) < 2 or len({ref.job_id for ref in jobs}) != len(jobs):
            raise BrokerError("duplicate_task", "select at least two distinct queued jobs", status_code=422)

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            waiting = {job.id: job for job in session.scalars(select(Job).where(
                Job.project_id == project_id, Job.state == "queued",
            ))}
            selected = [self._guard_job(waiting.get(ref.job_id), **ref.model_dump()) for ref in jobs]
            slots = sorted(job.sequence for job in selected)
            positions = {job.id: pos for job, pos in zip(selected, slots, strict=True)}
            for job in waiting.values():
                for before in json_load(job.after_json):
                    if (before in waiting and positions.get(before, waiting[before].sequence)
                            >= positions.get(job.id, job.sequence)):
                        raise BrokerError("unknown_dependency", "a job cannot precede its dependency", status_code=422)
            self._stage_edits(session, selected, "reorder", {
                job_id: {"sequence": pos} for job_id, pos in positions.items()
            })
            self._audit(
                session, actor_id=actor.id, action="jobs.reordered", resource_type="project", resource_id=project_id,
                result="success", summary={"jobs": list(positions)}, now=now,
            )
            self._bump_revision(session, now)
            views = self._job_views(session, now, jobs=selected)
            return {"jobs": [views[job.id] for job in selected]}

        return self._write(operation)

    def cancel_job(
        self, actor: ActorContext, *, project_id: str, task: str, job_id: str,
        attempt: int, version: str, action: Literal["cancel_waiting", "stop_running"],
    ) -> dict[str, Any]:
        """Request exactly the observed operation on exactly one attempt."""

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            if not (actor.is_admin or project_id in actor.project_ids or project_id == actor.session_project):
                raise BrokerError("job_forbidden", "this job belongs to another project", status_code=403)
            job = self._guard_job(
                self._active_job(session, project_id, task), job_id=job_id, attempt=attempt, version=version,
                allow_moving=(action == "cancel_waiting"),
            )
            if job.state == "stopping" and self._job_action(job) == action:
                return self._job_views(session, now, jobs=[job])[job.id]
            if (job.state, action) not in {("queued", "cancel_waiting"), ("running", "stop_running")}:
                raise BrokerError(
                    "job_changed", "the job is no longer in the selected state", status_code=409,
                    details={"state": job.state, "action": action, "attempt": attempt},
                )
            job.control_result = None
            job.moving_to = None
            if job.state == "queued" and job.delivered_hash is None:
                job.state = "cancelled"
                job.ended_at = now
                job.end_reason = "cancelled before it started"
            else:
                job.state = "stopping"
            self._audit(
                session, actor_id=actor.id, action=f"job.{action}", resource_type="job",
                resource_id=job.id, result="success", summary={"state": job.state, "attempt": attempt}, now=now,
            )
            self._bump_revision(session, now)
            return self._job_views(session, now, jobs=[job])[job.id]

        return self._write(operation)

    # What the queue pass in the daemon asks and records.

    def settle_queue(self) -> int:
        """End the jobs nothing will ever start or report on, and say how many.

        A job no server has yet is skipped when a job it waits for did not
        succeed, and fails when its server or group is gone. A job on a server
        that no longer exists ends with it. Waiting would not change either.
        """

        def operation(session: Session) -> int:
            now = utcnow()
            settled = 0
            for job in session.scalars(select(Job).where(Job.ended_at.is_(None)).order_by(Job.sequence)).all():
                if job.state == "starting" and job.pid is None:
                    # The daemon before servers ran their own queues stopped
                    # between claiming its cards and starting it.
                    self._take_cards_back(session, job, "lost", now, now, to_queue=False)
                    self._end_attempt(
                        session, job, state="lost", code=None, at=now,
                        reason="ServerPilot stopped while starting it", retry=job.attempts + 1 <= job.retries,
                        now=now,
                    )
                    settled += 1
                    continue
                server = job.endpoint_id
                if server is not None and session.get(Endpoint, server) is None:
                    self._take_cards_back(session, job, "cancelled", now, now, to_queue=False)
                    # A missing endpoint cannot confirm a pending cancellation.
                    job.state = "lost" if job.started_at or job.delivered_hash is not None else "failed"
                    job.end_reason = "its server no longer exists"
                elif job.moving_to and session.get(Endpoint, job.moving_to) is None:
                    job.moving_to = ""
                    settled += 1
                    continue
                elif job.state == "queued" and job.delivered_hash is None and (broken := [
                    other for other in self._job_predecessors(session, job)
                    if other.state in {"failed", "cancelled", "lost", "skipped"}
                ]):
                    job.state, job.end_reason = "skipped", f"{broken[0].task_ref} did not succeed"
                elif job.state == "queued" and server is None and not self._job_server_ids(
                    session, job.server_group_id, job.pinned_endpoint_id,
                ):
                    job.state, job.end_reason = "failed", "its server or server group no longer exists"
                else:
                    continue
                job.ended_at = now
                job.moving_to = None
                if job.pending_edit_json:
                    self._finish_edits(session, job.project_id, abort=True)
                settled += 1
                self._audit(
                    session, actor_id=job.actor_id, action=f"job.{job.state}", resource_type="job",
                    resource_id=job.id, result="success", summary={"reason": job.end_reason}, now=now,
                )
            if settled:
                self._bump_revision(session, now)
            return settled

        return self._write(operation)

    def _place_job(
        self, session: Session, job: Job, totals: Counter[str], load: Counter[str], free: Counter[str]
    ) -> str | None:
        """The server a waiting job goes to, or None while it must wait to be placed.

        A job that waits for others goes where they are, so the server can
        start it when they succeed; while they are on different servers, it
        waits here until they end. Otherwise it goes where the fewest cards'
        worth of work waits per card, then where most cards are free now.
        """

        reach = [
            server for server in self._job_server_ids(session, job.server_group_id, job.pinned_endpoint_id)
            if totals[server] >= job.gpu_min
        ]
        if not reach:
            return None
        unfinished = [other for other in self._job_predecessors(session, job) if other.state != "succeeded"]
        if unfinished:
            places = {self._job_server(other) for other in unfinished}
            if len(places) != 1:
                return None
            (server,) = places
            return server if server in reach else None
        return min(reach, key=lambda server: (load[server] / totals[server], -free[server], server))

    def assign_queued_jobs(self) -> None:
        """Give each waiting job a server, and move work to a server that ran out of it."""

        def operation(session: Session) -> None:
            now = utcnow()
            if self._assign_jobs(session, now, rebalance=True):
                self._bump_revision(session, now)

        self._write(operation)

    def _assign_jobs(self, session: Session, now: datetime, *, rebalance: bool) -> bool:
        """Place waiting jobs on servers, and say whether anything moved.

        With ``rebalance``, a server with nothing waiting and free cards also
        takes the first job that cannot start now where it is, if that job may
        run there and no job waits on it or for it. A job its server already
        has is only marked to move; that server first confirms it never
        started it.
        """

        order = self._queue_order(session)
        totals = self._server_card_totals(session)
        free = self._queue_free(session, now)
        load: Counter[str] = Counter()
        for job in session.scalars(select(Job).where(Job.ended_at.is_(None))).all():
            server = self._job_server(job)
            if server is not None:
                load[server] += job.gpu_count or job.gpu_min
        changed = False
        for job in order:
            if job.pending_edit_json:
                continue
            if job.endpoint_id is not None and job.moving_to is None and not self._fits_server(
                session, job, job.endpoint_id, totals,
            ):
                # Changed in place, or what it waits for went elsewhere.
                if job.delivered_hash is None:
                    job.endpoint_id = None
                else:
                    job.moving_to = ""
                changed = True
            if job.endpoint_id is not None:
                continue
            server = self._place_job(session, job, totals, load, free)
            if server is not None:
                job.endpoint_id = server
                load[server] += job.gpu_min
                changed = True
        if rebalance:
            changed = self._rebalance_queues(session, order, totals, free) or changed
        return changed

    def _rebalance_queues(
        self, session: Session, order: list[Job], totals: Counter[str], free: Counter[str]
    ) -> bool:
        # Which waiting jobs cannot start now on their own server, going down
        # each line in order as that server's queue would.
        room = Counter(free)
        blocked: set[str] = set()
        stuck: list[Job] = []
        for job in order:
            server = self._job_server(job)
            if server is None:
                continue
            waits = any(other.state != "succeeded" for other in self._job_predecessors(session, job))
            if server in blocked or waits or min(job.gpu_max, room[server]) < job.gpu_min:
                blocked.add(server)
                stuck.append(job)
            else:
                room[server] -= min(job.gpu_max, room[server])
        waiting = Counter(server for job in order if (server := self._job_server(job)) is not None)
        depended_on = {
            other_id
            for job in session.scalars(select(Job).where(Job.ended_at.is_(None))).all()
            for other_id in json_load(job.after_json)
        }
        moved = False
        for server in sorted(totals):
            if waiting[server] or free[server] < 1:
                continue
            job = next((
                job for job in stuck
                if not job.pending_edit_json and job.moving_to is None and job.endpoint_id not in (None, server)
                and not json_load(job.after_json) and job.id not in depended_on
                and job.gpu_min <= free[server]
                and server in self._job_server_ids(session, job.server_group_id, job.pinned_endpoint_id)
            ), None)
            if job is None:
                continue
            if job.delivered_hash is None:
                job.endpoint_id = server
            else:
                job.moving_to = server
            stuck.remove(job)
            waiting[server] += 1
            moved = True
        return moved

    def queue_servers(self) -> list[str]:
        """Servers whose queue has anything to take, run, stop or give back."""

        def operation(session: Session) -> list[str]:
            servers = {
                server for job in session.scalars(select(Job).where(Job.ended_at.is_(None))).all()
                for server in (job.endpoint_id, job.moving_to) if server
            }
            servers.update(
                lease.owner_session_id.removeprefix(QUEUE_LEASE_OWNER_PREFIX)
                for lease in session.scalars(select(Lease).where(
                    Lease.released_at.is_(None),
                    Lease.owner_session_id.like(f"{QUEUE_LEASE_OWNER_PREFIX}%"),
                )).all()
            )
            return sorted(server for server in servers if session.get(Endpoint, server) is not None)

        return self._read(operation)

    def queue_growth(self, server_id: str) -> int:
        """How many more cards this server's queue can take now toward what it waits for."""

        def operation(session: Session) -> int:
            need = self._queue_needs(session).get(server_id)
            if need is None or not need["short"]:
                return 0
            eligible, _excluded = self._eligible_gpus(
                session, constraints=ResourceConstraints(gpu_count=1, endpoint_ids=[server_id]),
                now=utcnow(), include_reclaimable_keepalive=True,
            )
            return min(need["short"], sum(1 for gpu in eligible if gpu.endpoint_id == server_id))

        return self._read(operation)

    def queue_claim(self, server_id: str, count: int) -> tuple[str | None, RequestCreate, ActorContext]:
        """The queue lease to grow, if it has one, the claim that takes ``count`` more cards, and its holder."""

        def operation(session: Session) -> tuple[str | None, RequestCreate, ActorContext]:
            endpoint = session.get(Endpoint, server_id)
            constraints: dict[str, Any] = {"gpu_count": count, "same_host": True, "endpoint_ids": [server_id]}
            if endpoint is not None and endpoint.server_group_id is not None:
                constraints["server_group_ids"] = [endpoint.server_group_id]
            lease = self._queue_lease(session, server_id)
            request = RequestCreate(
                project_id=QUEUE_PROJECT_ID, task_ref=f"{QUEUE_LEASE_OWNER_PREFIX}{server_id}",
                purpose=f"job queue on {server_id}", duration_seconds=UNDECLARED_DURATION_SECONDS,
                constraints=constraints,
            )
            return (lease.id if lease is not None else None), request, self.queue_actor(server_id)

        return self._read(operation)

    def _queue_spec(self, session: Session, job: Job, endpoint: Endpoint, order: int) -> dict[str, Any]:
        after = [
            {"job": other.id, "task": other.task_ref}
            for other in self._job_predecessors(session, job)
            if other.state != "succeeded" and self._job_server(other) == endpoint.id
        ]
        return {
            "job": job.id, "task": job.task_ref, "command": job.command,
            "cwd": job.cwd or self._endpoint_effective_workspace(session, endpoint),
            "log": job_log_name(job.id, job.task_ref), "gpu_min": job.gpu_min, "gpu_max": job.gpu_max,
            "attempt": job.attempts + 1, "retries": job.retries, "after": after, "order": order,
        }

    @staticmethod
    def _spec_hash(spec: dict[str, Any]) -> str:
        # Its place in line and its attempt move on their own; neither is a new job.
        stable = {key: value for key, value in spec.items() if key not in {"order", "attempt"}}
        return hashlib.sha256(json_dump(stable).encode()).hexdigest()[:32]

    def queue_payload(self, server_id: str) -> dict[str, Any]:
        """What this server's queue is told on the next sync, and what to remember about it."""

        def operation(session: Session) -> dict[str, Any]:
            endpoint = session.get(Endpoint, server_id)
            state = session.get(ServerQueue, server_id)
            ledger = self._project_ledger(session, utcnow())
            totals = self._server_card_totals(session)
            queue_order = self._queue_order(session)
            positions = {job.id: index + 1 for index, job in enumerate(queue_order)}
            put: list[dict[str, Any]] = []
            hashes: dict[str, str] = {}
            order: dict[str, int] = {}
            remove: list[str] = []
            controls: list[dict[str, Any]] = []
            freeze: dict[str, int] = {}
            skip: dict[str, str] = {}
            adopt: list[dict[str, Any]] = []
            for job in session.scalars(select(Job).where(
                Job.ended_at.is_(None), Job.endpoint_id == server_id,
            ).order_by(Job.sequence)).all():
                if job.state == "stopping":
                    controls.append({"job": job.id, "action": self._job_action(job), "attempt": job.attempts + 1})
                elif job.pending_edit_json:
                    if job.delivered_hash is not None:
                        freeze[job.id] = job.attempts + 1
                elif job.state == "queued" and job.moving_to is not None:
                    remove.append(job.id)
                elif job.state == "queued":
                    broken = [
                        other for other in self._job_predecessors(session, job)
                        if other.state in {"failed", "cancelled", "lost", "skipped"}
                    ]
                    if broken and job.delivered_hash is not None:
                        skip[job.id] = f"{broken[0].task_ref} did not succeed"
                        continue
                    if broken or not self._fits_server(session, job, server_id, totals):
                        # Settled, or placed again, on the next pass.
                        continue
                    if ledger.blocked(job, server_id):
                        # Keep the local task. A previously delivered copy is
                        # paused by this server's limits until a new decision.
                        continue
                    spec = self._queue_spec(session, job, endpoint, positions.get(job.id, 0))
                    order[job.id] = spec["order"]
                    digest = self._spec_hash(spec)
                    if job.delivered_hash != digest:
                        put.append(spec)
                        hashes[job.id] = digest
                        if job.delivered_hash is None:
                            # From now on the server may have it, whatever the reply says.
                            job.delivered_hash = "sending"
                if job.state in {"starting", "running", "stopping"} and job.delivered_hash is None and job.pid:
                    # Started by the daemon before servers ran their own queues.
                    lease = session.get(Lease, job.lease_id) if job.lease_id else None
                    started = _as_utc(job.started_at)
                    adopt.append({
                        "job": job.id, "task": job.task_ref, "command": job.command, "cwd": job.cwd,
                        "log": job.log_path, "gpu_min": job.gpu_min, "gpu_max": job.gpu_max,
                        "attempt": job.attempts + 1, "retries": job.retries, "after": [],
                        "order": 0, "run": self._run_id(job), "pid": job.pid, "boot": job.boot_id,
                        "ticks": job.start_ticks,
                        "cards": [
                            self._gpu_uuid(session, card.gpu_id)
                            for card in (self._active_cards(session, lease) if lease is not None else [])
                        ],
                        "started": started.timestamp() if started else None,
                    })
            peaks: Counter[tuple[str, str]] = Counter()
            need = self._queue_needs(session, order=queue_order, ledger=ledger, peaks=peaks).get(
                server_id, {"want": 0, "idle": 0, "busy": 0},
            )
            cards: list[dict[str, Any]] = []
            for lease in session.scalars(select(Lease).where(
                Lease.state.in_(ACTIVE_LEASE_STATES), Lease.kind == "workload",
            )).all():
                if not self._held_for_queue(lease):
                    continue
                for card in self._active_cards(session, lease):
                    gpu = session.get(GPUDevice, card.gpu_id)
                    if gpu is None or not gpu.present or gpu.endpoint_id != server_id or gpu.cuda_ordinal is None:
                        continue
                    cards.append({
                        "uuid": gpu.gpu_uuid, "ordinal": gpu.cuda_ordinal,
                        "idle": self._is_queue_lease(lease),
                    })
            # Idle cards past what the queue wants go back, the highest first.
            surplus = max(need["idle"] + need["busy"] - need["want"], 0)
            idle_cards = sorted((card for card in cards if card["idle"]), key=lambda card: -card["ordinal"])
            dropped = {card["uuid"] for card in idle_cards[:surplus]}
            payload = {
                "ack": state.journal_seq if state is not None else 0,
                "put": put, "order": order, "remove": remove, "controls": controls, "freeze": freeze,
                "skip": skip, "adopt": adopt,
                "cards": [
                    {"uuid": card["uuid"], "ordinal": card["ordinal"]}
                    for card in sorted(cards, key=lambda card: card["ordinal"]) if card["uuid"] not in dropped
                ],
            }
            if state is None:
                state = ServerQueue(endpoint_id=server_id, journal_seq=0)
                session.add(state)
            ledger.reserve(state, payload, peaks)
            return {"payload": payload, "hashes": hashes}

        return self._write(operation)

    @staticmethod
    def _remote_time(value: Any, now: datetime) -> datetime:
        """A time the server reported, never later than now."""

        try:
            moment = datetime.fromtimestamp(float(value), tz=UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            return now
        return min(moment, now)

    def apply_queue_reply(self, server_id: str, sent: dict[str, Any], reply: dict[str, Any]) -> None:
        """Replay what a server's queue did since the last sync, and settle what it confirmed."""

        def operation(session: Session) -> None:
            now = utcnow()
            state = session.get(ServerQueue, server_id)
            if state is None:
                state = ServerQueue(endpoint_id=server_id, journal_seq=0)
                session.add(state)
            changed = False
            for event in sorted(reply.get("events") or [], key=lambda item: int(item.get("seq", 0))):
                seq = int(event.get("seq", 0))
                if seq <= state.journal_seq:
                    continue
                changed = self._replay_queue_event(session, server_id, event, now) or changed
                state.journal_seq = seq
            on_server = set(reply.get("pending") or []) | set(reply.get("running") or [])
            ready = set(reply.get("offline_ready") or [])
            for job in session.scalars(select(Job).where(Job.endpoint_id == server_id, Job.ended_at.is_(None))):
                if job.offline_ready != (job.id in ready):
                    job.offline_ready = job.id in ready
                    changed = True
            for job_id, digest in sent["hashes"].items():
                job = session.get(Job, job_id)
                if (job is not None and job.ended_at is None and job_id in on_server
                        and job.endpoint_id == server_id and job.delivered_hash != digest):
                    job.delivered_hash = digest
                    changed = True
            frozen = set(reply.get("frozen") or [])
            missing = set(reply.get("unknown") or [])
            refused = set(reply.get("changed") or [])
            edits: dict[str, bool] = {}
            for job_id, attempt in sent["payload"].get("freeze", {}).items():
                job = session.get(Job, job_id)
                if job is None or not job.pending_edit_json or job.endpoint_id != server_id:
                    continue
                if job_id in refused or job.attempts + 1 != attempt:
                    edits[job.project_id] = True
                elif job_id in frozen or job_id in missing:
                    edit = json_load(job.pending_edit_json)
                    edit["ack"] = True
                    job.pending_edit_json = json_dump(edit)
                    if job_id in missing:
                        job.delivered_hash = None
                    edits.setdefault(job.project_id, False)
            for project_id, abort in edits.items():
                changed = self._finish_edits(session, project_id, abort=abort) or changed
            for record in sent["payload"]["adopt"]:
                job = session.get(Job, record["job"])
                if job is not None and job.ended_at is None and record["job"] in on_server:
                    job.delivered_hash = "adopted"
            for job_id in reply.get("removed") or []:
                job = session.get(Job, job_id)
                if job is not None and job.ended_at is None and job.moving_to is not None:
                    job.endpoint_id, job.moving_to, job.delivered_hash = job.moving_to or None, None, None
                    changed = True
            for job_id in reply.get("kept") or []:
                job = session.get(Job, job_id)
                if job is not None and job.moving_to is not None:
                    job.moving_to = None
                    changed = True
            unverified = set(reply.get("unverified") or [])
            for control in sent["payload"].get("controls", []):
                job = session.get(Job, control["job"])
                if job is None or job.endpoint_id != server_id:
                    continue
                if job.id in refused:
                    job.control_result = "job_changed"
                    if job.state == "stopping" and job.attempts + 1 == control["attempt"]:
                        job.state = "running" if job.started_at is not None else "queued"
                    changed = True
                elif job.state == "stopping" and control["action"] == "stop_running":
                    result = "stop_unverified" if job.id in unverified or job.id in missing else None
                    if job.control_result != result:
                        job.control_result = result
                        changed = True
                elif (job.id in missing and control["action"] == "cancel_waiting"
                        and job.state == "stopping" and job.attempts + 1 == control["attempt"]
                        and job.lease_id is None and job.started_at is None):
                    self._end_attempt(session, job, state="cancelled", code=None, at=now,
                                      reason="cancelled before it started", retry=False, now=now)
                    changed = True
            for job_id, line in (reply.get("progress") or {}).items():
                job = session.get(Job, job_id)
                parsed = parse_job_progress(line) if isinstance(line, str) else None
                if job is None or job.ended_at is not None or parsed is None:
                    continue
                value, label = round(min(max(parsed[0], 0.0), 1.0), 4), parsed[1]
                if (job.reported_progress, job.reported_progress_text) != (value, label):
                    job.reported_progress, job.reported_progress_text = value, label
                    changed = True
            changed = acknowledge(state, sent["payload"], reply) or changed
            changed = self._keep_queue_cards(session, server_id, set(reply.get("cards") or []), now) or changed
            state.synced_at = now
            changed = changed or state.sync_error is not None
            state.sync_error = None
            if changed:
                self._bump_revision(session, now)

        self._write(operation)

    def queue_unreachable(self, server_id: str, error: str) -> None:
        """Remember why the last sync failed; the server's queue runs on regardless."""

        def operation(session: Session) -> None:
            state = session.get(ServerQueue, server_id)
            if state is None:
                state = ServerQueue(endpoint_id=server_id, journal_seq=0)
                session.add(state)
            if state.sync_error != error[:500]:
                state.sync_error = error[:500]
                self._bump_revision(session, utcnow())

        self._write(operation)

    def _replay_queue_event(self, session: Session, server_id: str, event: dict[str, Any], now: datetime) -> bool:
        job = session.get(Job, str(event.get("job")))
        if job is None or job.ended_at is not None or job.endpoint_id != server_id:
            return False
        if int(event.get("attempt") or 0) != job.attempts + 1:
            # An attempt already accounted for, said again.
            return False
        at = self._remote_time(event.get("at"), now)
        if job.pending_edit_json and event.get("kind") in {"started", "ended"}:
            self._finish_edits(session, job.project_id, abort=True)
        if event.get("kind") == "started":
            if job.state not in {"queued", "stopping"} or job.lease_id is not None:
                return False
            cards = [str(uuid) for uuid in event.get("cards") or []]
            self._hand_cards_to_job(session, job, server_id, cards, at, now)
            # The start crossed a cancellation, even if this update was sent
            # before the cancellation was requested. Never promote it to a stop.
            if job.state == "stopping":
                job.control_result = "job_changed"
            job.state = "running"
            job.pid = event.get("pid")
            job.boot_id = event.get("boot")
            job.start_ticks = event.get("ticks")
            job.log_path = event.get("log")
            job.started_at = at
            job.gpu_count = len(cards) or job.gpu_min
            job.moving_to = None
            job.reported_progress = job.reported_progress_text = None
            self._audit(
                session, actor_id=job.actor_id, action="job.started", resource_type="job",
                resource_id=job.id, result="success",
                summary={"server": server_id, "gpu_count": job.gpu_count, "attempt": job.attempts + 1}, now=now,
            )
            return True
        if event.get("kind") == "ended":
            outcome = str(event.get("state") or "lost")
            if job.state == "stopping":
                job.control_result = None if outcome == "cancelled" else "job_changed"
            self._take_cards_back(session, job, outcome, at, now)
            code = event.get("code")
            self._end_attempt(
                session, job, state=outcome, code=code if isinstance(code, int) else None, at=at,
                reason=str(event.get("reason") or outcome), retry=bool(event.get("retry")), now=now,
            )
            return True
        return False

    def _end_attempt(
        self, session: Session, job: Job, *, state: str, code: int | None, at: datetime,
        reason: str, retry: bool, now: datetime,
    ) -> None:
        """Record how an attempt ended: back in line for a retry, or for good."""

        if state in {"succeeded", "failed", "lost"} or job.started_at is not None:
            job.attempts += 1
        job.exit_code = code
        if retry and state in {"failed", "lost"}:
            # Back in line, in its old place on the same server, whose queue already put it there.
            job.state = "queued"
            job.end_reason = f"attempt {job.attempts}: {reason}; queued again"[:500]
            job.lease_id = job.gpu_count = None
            job.pid = job.boot_id = job.start_ticks = job.started_at = None
            job.reported_progress = job.reported_progress_text = None
            action = "job.retried"
        else:
            job.state = state if state in {"succeeded", "failed", "cancelled", "lost", "skipped"} else "lost"
            job.ended_at = max(at, _as_utc(job.started_at) or at)
            job.end_reason = reason[:500]
            job.moving_to = None
            action = f"job.{job.state}"
        self._audit(
            session, actor_id=job.actor_id, action=action, resource_type="job", resource_id=job.id,
            result="success", summary={"reason": reason[:500], "exit_code": code, "attempt": job.attempts},
            now=now,
        )

    def _issue_queue_held_lease(
        self, session: Session, *, actor_id: str, project_id: str, task_ref: str, purpose: str,
        owner: str, server_id: str, duration_seconds: int, issued_at: datetime, now: datetime,
    ) -> Lease:
        endpoint = session.get(Endpoint, server_id)
        constraints: dict[str, Any] = {"gpu_count": 1, "same_host": True, "endpoint_ids": [server_id]}
        if endpoint is not None and endpoint.server_group_id is not None:
            constraints["server_group_ids"] = [endpoint.server_group_id]
        self._ensure_claim_project(session, project_id, now, internal=True)
        lease = Lease(
            id=secrets.token_hex(16), actor_id=actor_id, project_id=project_id, kind="workload",
            task_ref=task_ref, purpose=purpose[:1000], constraints_json=json_dump(constraints),
            duration_seconds=duration_seconds, state="HELD", issued_at=issued_at, expires_at=None,
            last_heartbeat_at=now, activated_at=None, released_at=None, release_reason=None,
            issued_revision=self._revision(session), owner_session_id=owner,
        )
        session.add(lease)
        session.flush()
        return lease

    def _add_lease_cards(self, session: Session, lease: Lease, gpus: list[GPUDevice], now: datetime) -> None:
        for gpu in gpus:
            card = session.scalar(select(LeaseResource).where(
                LeaseResource.lease_id == lease.id, LeaseResource.gpu_id == gpu.id
            ))
            if card is None:
                card = LeaseResource(lease_id=lease.id, gpu_id=gpu.id)
                session.add(card)
            card.active = True
            card.added_at = now
            card.released_at = None
            card.release_reason = None
            card.released_by = None
            card.idle_since = None
            card.keep_idle_windows = 0
        lease.resource_epoch += 1
        session.flush()
        self._settle_lease_cards(session, lease, now, ended_reason=None)

    def _settle_lease_cards(self, session: Session, lease: Lease, now: datetime, *, ended_reason: str | None) -> None:
        """Bring a lease's allocation records in line with its cards; end it once it has none."""

        remaining = [
            gpu for card in self._active_cards(session, lease)
            if (gpu := session.get(GPUDevice, card.gpu_id)) is not None
        ]
        self._sync_direct_allocations(session, lease, remaining, now)
        self._sync_commitments(session, lease, remaining, now)
        if not remaining and lease.state in ACTIVE_LEASE_STATES:
            lease.state = "RELEASED"
            lease.released_at = max(now, _as_utc(lease.issued_at) or now)
            lease.release_reason = ended_reason or "its cards went back"
        session.flush()

    def _hand_cards_to_job(
        self, session: Session, job: Job, server_id: str, uuids: list[str], at: datetime, now: datetime
    ) -> None:
        """Move the cards a server started a job on from its queue's lease into the job's own."""

        gpus = [
            gpu for uuid in uuids
            if (gpu := session.scalar(select(GPUDevice).where(
                GPUDevice.endpoint_id == server_id, GPUDevice.gpu_uuid == uuid,
            ))) is not None
        ]
        queue_lease = self._queue_lease(session, server_id)
        held = {card.gpu_id: card for card in self._active_cards(session, queue_lease)} if queue_lease else {}
        moving = [held[gpu.id] for gpu in gpus if gpu.id in held]
        if moving:
            self._settle_cards(
                queue_lease, moving, reason=f"started queued job {job.task_ref}",
                released_by=SYSTEM_ACTOR_ID, now=now,
            )
            session.flush()
            self._settle_lease_cards(session, queue_lease, now, ended_reason="its cards went to queued jobs")
        # A card the queue had but this Mac lost track of is recorded only if
        # no one else holds it.
        cards = [gpu for gpu in gpus if gpu.id in held or self._active_lease_for_gpu(session, gpu.id) is None]
        if not cards:
            logger.warning("queued job %s started on %s with no card this Mac knows the queue had", job.id, server_id)
            return
        lease = self._issue_queue_held_lease(
            session, actor_id=job.actor_id, project_id=job.project_id, task_ref=job.task_ref,
            purpose=f"queued job {job.task_ref}", owner=f"{JOB_LEASE_OWNER_PREFIX}{job.id}",
            server_id=server_id, duration_seconds=job.duration_seconds or UNDECLARED_DURATION_SECONDS,
            issued_at=at, now=now,
        )
        self._add_lease_cards(session, lease, cards, now)
        job.lease_id = lease.id
        self._audit(
            session, actor_id=job.actor_id, action="lease.issued", resource_type="lease",
            resource_id=lease.id, result="success",
            after={"gpu_ids": [gpu.id for gpu in cards], "state": lease.state},
            summary={"project_id": job.project_id, "task_ref": job.task_ref, "queued_job": job.id,
                     "gang_size": len(cards)},
            now=now,
        )

    def _take_cards_back(
        self, session: Session, job: Job, outcome: str, at: datetime, now: datetime, *, to_queue: bool = True
    ) -> None:
        """End a job's lease and give its cards back to its server's queue, or to everyone."""

        lease = session.get(Lease, job.lease_id) if job.lease_id else None
        if lease is None or lease.state not in ACTIVE_LEASE_STATES:
            return
        cards = self._active_cards(session, lease)
        gpus = [gpu for card in cards if (gpu := session.get(GPUDevice, card.gpu_id)) is not None]
        before = self._lease_dict(session, lease)
        self._settle_cards(lease, cards, reason="the queued job ended", released_by=SYSTEM_ACTOR_ID, now=now)
        session.flush()
        reason = {"succeeded": "workload_completed", "cancelled": "workload_abandoned"}.get(outcome, "workload_failed")
        self._settle_lease_cards(session, lease, max(at, _as_utc(lease.issued_at) or at), ended_reason=reason)
        self._audit(
            session, actor_id=job.actor_id, action="lease.released", resource_type="lease",
            resource_id=lease.id, result="success", before=before, after=self._lease_dict(session, lease),
            summary={"reason": reason, "queued_job": job.id}, now=now,
        )
        server_id = job.endpoint_id
        if not to_queue or server_id is None or session.get(Endpoint, server_id) is None or not gpus:
            return
        # The server's queue may start its next job on them at once, so they
        # stay its own until it says it no longer counts them.
        queue_lease = self._queue_lease(session, server_id)
        if queue_lease is None:
            queue_lease = self._issue_queue_held_lease(
                session, actor_id=SYSTEM_ACTOR_ID, project_id=QUEUE_PROJECT_ID,
                task_ref=f"{QUEUE_LEASE_OWNER_PREFIX}{server_id}", purpose=f"job queue on {server_id}",
                owner=f"{QUEUE_LEASE_OWNER_PREFIX}{server_id}", server_id=server_id,
                duration_seconds=UNDECLARED_DURATION_SECONDS, issued_at=now, now=now,
            )
        self._add_lease_cards(session, queue_lease, gpus, now)

    def _keep_queue_cards(self, session: Session, server_id: str, kept: set[str], now: datetime) -> bool:
        """Give back the queue's idle cards its server no longer counts as the queue's."""

        lease = self._queue_lease(session, server_id)
        if lease is None:
            return False
        back = [card for card in self._active_cards(session, lease) if self._gpu_uuid(session, card.gpu_id) not in kept]
        if not back:
            return False
        before = self._lease_dict(session, lease)
        self._settle_cards(lease, back, reason="the queue no longer needs it", released_by=SYSTEM_ACTOR_ID, now=now)
        session.flush()
        self._settle_lease_cards(session, lease, now, ended_reason="the queue no longer needs its cards")
        self._audit(
            session, actor_id=SYSTEM_ACTOR_ID, action="lease.resized", resource_type="lease",
            resource_id=lease.id, result="success", before=before, after=self._lease_dict(session, lease),
            summary={"removed": [self._gpu_uuid(session, card.gpu_id) for card in back], "queue": server_id},
            now=now,
        )
        return True

    @staticmethod
    def _compact_cores(value: float | int) -> int | float:
        rounded = round(float(value), 2)
        return int(rounded) if rounded.is_integer() else rounded

    @classmethod
    def _host_capacity_view(
        cls,
        capacity: dict[str, Any] | None,
        *,
        fresh: bool,
        telemetry: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Project `_host_capacity` and host resources for agent scheduling, failing closed when stale."""

        if not isinstance(capacity, dict):
            return {}
        view: dict[str, Any] = {}
        if capacity.get("cpu_cores") is not None:
            view["cpu_cores"] = cls._compact_cores(capacity["cpu_cores"])
            available_cpu = capacity.get("cpu_available_cores") if fresh else None
            view["cpu_available_cores"] = (
                cls._compact_cores(available_cpu) if available_cpu is not None else None
            )
        if capacity.get("memory_total_mib") is not None:
            view["memory_total_mib"] = int(capacity["memory_total_mib"])
            available_mem = capacity.get("memory_available_mib") if fresh else None
            view["memory_available_mib"] = int(available_mem) if available_mem is not None else None
        if capacity.get("cpu_scope") == "container" or capacity.get("memory_scope") == "container":
            view["scope"] = "container"
        if isinstance(telemetry, dict):
            if telemetry.get("cpu_arch"):
                view["arch"] = telemetry["cpu_arch"]
            if telemetry.get("shm_total_mib") is not None:
                view["shm_total_mib"] = int(telemetry["shm_total_mib"])
                shm_avail = telemetry.get("shm_available_mib") if fresh else None
                view["shm_available_mib"] = int(shm_avail) if shm_avail is not None else None
            ws_disk = telemetry.get("workspace_disk")
            if isinstance(ws_disk, dict):
                view["disk_mount"] = ws_disk["mount"]
                view["disk_total_mib"] = int(ws_disk["total_mib"])
                view["disk_available_mib"] = int(ws_disk["available_mib"]) if fresh else None
            tmp_disk = telemetry.get("tmp_disk")
            if isinstance(tmp_disk, dict) and (
                not isinstance(ws_disk, dict) or tmp_disk.get("mount") != ws_disk.get("mount")
            ):
                view["tmp_available_mib"] = int(tmp_disk["available_mib"]) if fresh else None
            if telemetry.get("gpu_driver_version"):
                view["driver_version"] = telemetry["gpu_driver_version"]
            if telemetry.get("gpu_interconnect"):
                view["interconnect"] = telemetry["gpu_interconnect"]
        return view

    @staticmethod
    def _is_direct_cpu_node(endpoint: dict[str, Any], gpus: list[dict[str, Any]]) -> bool:
        """Whether an endpoint is a direct-connect CPU-only node (never a delegated cluster)."""

        from serverpilot.plugins import is_plugin_profile

        if is_plugin_profile(str(endpoint.get("observation_profile") or "")):
            return False
        if gpus:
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

    def capacity_overview(self, actor: ActorContext) -> dict[str, Any]:
        """Where GPU and direct CPU work can go, from the snapshot the App reads.

        Counting GPU rows alone would miss delegated clusters (which have none
        until allocated) and direct CPU-only nodes (which have no GPUs by design).
        """

        # The snapshot still reserves cards for queued jobs. Capacity needs
        # neither the commands and estimates nor the last day's history.
        snap = self.snapshot(actor, job_scope="none")
        data = snap["data"]
        now = _external_datetime(snap.get("server_time")) or utcnow()
        freshness_seconds = int(data.get("freshness_seconds") or self.collector.stale_after_seconds)
        endpoints = data.get("endpoints", [])
        groups_by_id = {group["id"]: group for group in data.get("server_groups", [])}
        gpus_by_endpoint: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for gpu in data.get("gpus", []):
            if gpu.get("present") is not False:
                gpus_by_endpoint[gpu["endpoint_id"]].append(gpu)

        def host_is_fresh(endpoint: dict[str, Any]) -> bool:
            if (endpoint.get("monitor") or {}).get("status") != "ONLINE":
                return False
            ht = endpoint.get("host_telemetry")
            if not isinstance(ht, dict):
                return False
            observed_at = _external_datetime(ht.get("observed_at"))
            return (
                observed_at is not None
                and (now - observed_at).total_seconds() <= freshness_seconds
            )

        def host_summary(members: list[dict[str, Any]], *, detail: bool = False) -> dict[str, Any]:
            # Direct leases run on one host, so multi-host groups report single-host
            # maximums (consistent with `largest_block`) rather than summing machines.
            totals_cpu: list[float] = []
            avail_cpu: list[float] = []
            totals_mem: list[int] = []
            avail_mem: list[int] = []
            avail_disk: list[int] = []
            avail_shm: list[int] = []
            total_disk: list[int] = []
            total_shm: list[int] = []
            arches: set[str] = set()
            interconnects: set[str] = set()
            container_scoped = False
            disk_mount: str | None = None
            tmp_avail: int | None = None
            for member in members:
                ht = member.get("host_telemetry")
                cap = ht.get("capacity") if isinstance(ht, dict) else None
                if not isinstance(cap, dict):
                    continue
                fresh = host_is_fresh(member)
                if cap.get("cpu_cores") is not None:
                    totals_cpu.append(float(cap["cpu_cores"]))
                if cap.get("memory_total_mib") is not None:
                    totals_mem.append(int(cap["memory_total_mib"]))
                if cap.get("cpu_scope") == "container" or cap.get("memory_scope") == "container":
                    container_scoped = True
                if ht.get("cpu_arch"):
                    arches.add(str(ht["cpu_arch"]))
                if ht.get("gpu_interconnect"):
                    interconnects.add(str(ht["gpu_interconnect"]))
                ws_disk = ht.get("workspace_disk") if isinstance(ht, dict) else None
                if isinstance(ws_disk, dict):
                    total_disk.append(int(ws_disk["total_mib"]))
                    if len(members) == 1:
                        disk_mount = ws_disk.get("mount")
                if ht.get("shm_total_mib") is not None:
                    total_shm.append(int(ht["shm_total_mib"]))
                if fresh:
                    if cap.get("cpu_available_cores") is not None:
                        avail_cpu.append(float(cap["cpu_available_cores"]))
                    if cap.get("memory_available_mib") is not None:
                        avail_mem.append(int(cap["memory_available_mib"]))
                    if isinstance(ws_disk, dict) and ws_disk.get("available_mib") is not None:
                        avail_disk.append(int(ws_disk["available_mib"]))
                    if ht.get("shm_available_mib") is not None:
                        avail_shm.append(int(ht["shm_available_mib"]))
                    tmp_disk = ht.get("tmp_disk") if isinstance(ht, dict) else None
                    if (
                        len(members) == 1
                        and isinstance(tmp_disk, dict)
                        and (not isinstance(ws_disk, dict) or tmp_disk.get("mount") != ws_disk.get("mount"))
                    ):
                        tmp_avail = int(tmp_disk["available_mib"])
            result: dict[str, Any] = {}
            if totals_cpu:
                result["cpu_cores"] = self._compact_cores(max(totals_cpu))
                result["cpu_available_cores"] = (
                    self._compact_cores(max(avail_cpu)) if avail_cpu else None
                )
            if totals_mem:
                result["memory_total_mib"] = max(totals_mem)
                result["memory_available_mib"] = max(avail_mem) if avail_mem else None
            if container_scoped and len(members) == 1:
                result["scope"] = "container"
            if len(arches) == 1:
                result["arch"] = next(iter(arches))
            if total_shm:
                if detail:
                    result["shm_total_mib"] = max(total_shm)
                result["shm_available_mib"] = max(avail_shm) if avail_shm else None
            if total_disk:
                if detail:
                    result["disk_total_mib"] = max(total_disk)
                    if disk_mount:
                        result["disk_mount"] = disk_mount
                result["disk_available_mib"] = max(avail_disk) if avail_disk else None
            if detail and tmp_avail is not None:
                result["tmp_available_mib"] = tmp_avail
            if len(interconnects) == 1:
                result["interconnect"] = next(iter(interconnects))
            return result

        def count(members: list[dict[str, Any]]) -> dict[str, Any]:
            cards = [gpu for member in members for gpu in gpus_by_endpoint[member["id"]]]
            vrams = {gpu["total_vram_mib"] for gpu in cards if isinstance(gpu.get("total_vram_mib"), int)}
            payload: dict[str, Any] = {
                "gpus": sorted({gpu["name"] for gpu in cards if gpu.get("name")}),
                "total": len(cards),
                "free": sum(gpu.get("publicly_available") is True for gpu in cards),
                "unknown": sum(str(gpu.get("state", "")).startswith("UNKNOWN") for gpu in cards),
            }
            if len(vrams) == 1:
                payload["vram_mib"] = next(iter(vrams))
            if any(member.get("keepalive_policy") == "idle_keepalive" for member in members):
                payload["keepalive"] = True
            return payload

        cpu_nodes: list[dict[str, Any]] = []
        cpu_node_ids: set[str] = set()
        for endpoint in endpoints:
            if not self._is_direct_cpu_node(endpoint, gpus_by_endpoint[endpoint["id"]]):
                continue
            cpu_node_ids.add(endpoint["id"])
            monitor_status = str((endpoint.get("monitor") or {}).get("status") or "PENDING")
            fresh = host_is_fresh(endpoint)
            effective_status = (
                "online"
                if fresh
                else "stale"
                if monitor_status == "ONLINE"
                else monitor_status.lower()
            )
            node_entry: dict[str, Any] = {
                "server_id": endpoint["id"],
                "version": endpoint.get("version"),
                "status": effective_status,
            }
            if endpoint.get("host") and endpoint.get("port") and endpoint.get("ssh_user"):
                node_entry["ssh"] = {
                    "host": endpoint["host"],
                    "port": endpoint["port"],
                    "user": endpoint["ssh_user"],
                }
            if endpoint.get("workspace_path"):
                node_entry["cwd"] = endpoint["workspace_path"]
            group_id = endpoint.get("server_group_id")
            if group_id:
                node_entry["server_group_id"] = group_id
                group = groups_by_id.get(group_id)
                if group:
                    node_entry["group"] = group["display_name"]
                    node_entry["group_version"] = group.get("version")
            node_entry.update(host_summary([endpoint], detail=True))
            cpu_nodes.append(node_entry)

        answer: list[dict[str, Any]] = []
        for group in data.get("server_groups", []):
            members = [item for item in endpoints if item.get("server_group_id") == group["id"]]
            gpu_members = [item for item in members if item["id"] not in cpu_node_ids]
            if group.get("allocation") != "delegated" and members and not gpu_members:
                continue
            entry: dict[str, Any] = {
                "server_group_id": group["id"],
                "name": group.get("display_name"),
                "cwd": group.get("workspace_path"),
                "version": group.get("version"),
                **count(gpu_members),
                "largest_block": group.get("largest_allocatable_block"),
            }
            if group.get("allocation") == "delegated":
                limits = group.get("limits") or {}
                capacity = next(
                    (item["scheduler_capacity"] for item in members if item.get("scheduler_capacity")),
                    {},
                )
                entry["free"] = capacity.get("free_gpu_count", 0)
                entry["gpus"] = entry["gpus"] or [name for name in [capacity.get("gpu_name")] if name]
                if "vram_mib" not in entry and capacity.get("vram_mib") is not None:
                    entry["vram_mib"] = capacity["vram_mib"]
                entry["provider"] = True
                entry["max_lease_seconds"] = limits.get("max_lease_seconds")
                if limits.get("cpu_cores_per_gpu") is not None:
                    entry["cpu_cores_per_gpu"] = limits["cpu_cores_per_gpu"]
                if limits.get("memory_mib_per_gpu") is not None:
                    entry["memory_mib_per_gpu"] = limits["memory_mib_per_gpu"]
            else:
                entry.update(host_summary(gpu_members))
            answer.append(entry)
        for endpoint in endpoints:
            if endpoint.get("server_group_id") or endpoint["id"] in cpu_node_ids:
                continue
            capacity = endpoint.get("scheduler_capacity")
            if capacity:
                delegated_entry: dict[str, Any] = {
                    "server_id": endpoint["id"],
                    "version": endpoint.get("version"),
                    "total": 0,
                    "free": capacity.get("free_gpu_count", 0),
                    "unknown": 0,
                    "largest_block": capacity.get("largest_free_block"),
                    "provider": True,
                }
                if capacity.get("vram_mib") is not None:
                    delegated_entry["vram_mib"] = capacity["vram_mib"]
                if capacity.get("cpu_cores_per_gpu") is not None:
                    delegated_entry["cpu_cores_per_gpu"] = capacity["cpu_cores_per_gpu"]
                if capacity.get("memory_mib_per_gpu") is not None:
                    delegated_entry["memory_mib_per_gpu"] = capacity["memory_mib_per_gpu"]
                answer.append(delegated_entry)
            elif gpus_by_endpoint[endpoint["id"]]:
                counts = count([endpoint])
                answer.append({
                    "server_id": endpoint["id"],
                    "version": endpoint.get("version"),
                    **counts,
                    "largest_block": endpoint.get("largest_allocatable_block"),
                    **host_summary([endpoint]),
                })
        return {"groups": answer, "cpu_nodes": cpu_nodes}

    def capacity_groups(self, actor: ActorContext) -> list[dict[str, Any]]:
        """Where GPU work can go, from the snapshot the App reads."""

        return self.capacity_overview(actor)["groups"]

    def explain_no_capacity(
        self, actor: ActorContext, needed: int, details: dict[str, Any]
    ) -> dict[str, Any]:
        """Turn a refusal into something an agent can decide from."""

        groups = self.capacity_groups(actor)
        alternatives = [
            {key: group[key] for key in ("name", "server_id", "free", "largest_block")
             if group.get(key) is not None}
            for group in groups
            if (group.get("largest_block") or 0) > 0
        ]
        free = max((group.get("largest_block") or 0 for group in groups), default=0)
        eta = self._estimate_capacity_at(needed - free)
        excluded = details.get("excluded") or {}
        relevant = set(excluded) - {"server_group", "endpoint_allowlist", "endpoint_denylist", "provider_managed"}
        reason = "project_policy" if details.get("project_policy") else (
            # Free cards a queued job will need: a claim that says how long it
            # runs may still use them until that job's turn.
            "reserved_for_queue" if excluded.get("reserved_for_queue")
            else "unknown_capacity" if excluded.get("unknown_capacity")
            else "insufficient_host_resources" if relevant and all(
                key in {"available_cpu", "available_memory", "committed_cpu", "committed_memory", "host_telemetry"}
                for key in relevant
            )
            else "stale_data" if relevant and all("stale" in key or "unknown" in key for key in relevant)
            else "cards_busy"
        )
        if reason in {"unknown_capacity", "stale_data", "insufficient_host_resources"}:
            eta.update(eta=None, eta_basis=None, retry_after_seconds=30)
        return {
            "reason": reason,
            "needed": needed,
            "largest_block": free,
            "excluded": excluded,
            "alternatives": alternatives,
            **eta,
        }

    def _estimate_capacity_at(self, shortfall: int) -> dict[str, Any]:
        """When enough cards should come free, or an honest null.

        Declared durations are expectations, so they are scaled by how long
        finished leases really ran. A holder already past its estimate could
        end any moment or never; depending on one yields no estimate.
        """

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            finished = session.execute(select(Lease.issued_at, Lease.released_at, Lease.duration_seconds).where(
                Lease.kind == "workload", Lease.release_reason == "workload_completed",
                Lease.released_at >= now - timedelta(days=ETA_SAMPLE_DAYS),
            )).all()
            ratios = sorted(
                ((_as_utc(end) - _as_utc(start)).total_seconds() / max(1, seconds))
                for start, end, seconds in finished
                if start is not None and end is not None and seconds != UNDECLARED_DURATION_SECONDS
            )
            sampled = len(ratios) >= ETA_MIN_SAMPLES
            scale = ratios[len(ratios) // 2] if sampled else 1.0
            releases: list[tuple[datetime, int]] = []
            unknown_holders = 0
            for lease in session.scalars(select(Lease).where(
                Lease.state.in_(ACTIVE_LEASE_STATES), Lease.kind == "workload"
            )).all():
                cards = self._lease_card_count(session, lease)
                ends = (_as_utc(lease.issued_at) or now) + timedelta(seconds=lease.duration_seconds * scale)
                if ends <= now or lease.duration_seconds == UNDECLARED_DURATION_SECONDS:
                    unknown_holders += cards
                else:
                    releases.append((ends, cards))
            coming = 0
            estimate = None
            for ends, cards in sorted(releases):
                coming += cards
                if coming >= shortfall:
                    estimate = ends
                    break
            retry = RETRY_MIN_SECONDS
            if estimate is not None:
                retry = (estimate - now).total_seconds() / 2
            retry = min(RETRY_MAX_SECONDS, max(RETRY_MIN_SECONDS, retry))
            return {
                "eta": _iso(estimate),
                "eta_basis": "observed_durations" if sampled else "declared_durations",
                "unknown_holders": unknown_holders,
                "retry_after_seconds": int(retry * random.uniform(0.9, 1.1)),
            }

        return self._read(operation)

    def pulse(self) -> dict[str, Any]:
        """What the App polls: did anything change."""

        def operation(session: Session) -> dict[str, Any]:
            return {
                "version": __version__,
                "revision": self._revision(session),
            }

        return self._read(operation)

    # ---- per-project delegation ----------------------------------------------

    def _project_ledger(self, session: Session, now: datetime) -> Ledger:
        idle, busy = self._queue_cards(session)
        return Ledger(session, now, self._project_usage(session)[0], idle + busy)

    @staticmethod
    def _delegation_project(name: str) -> str:
        project = project_slug(name)
        if not project or project in {SYSTEM_PROJECT_ID, QUEUE_PROJECT_ID}:
            raise BrokerError("invalid_project", "choose a valid project name", status_code=422)
        return project

    @staticmethod
    def _check_delegated_group(session: Session, group_id: str) -> None:
        projects = [
            row.project_id for row in session.scalars(select(ProjectDelegation))
            if group_id in json_load(row.group_ids_json)
        ]
        if projects:
            raise BrokerError(
                "project_scope", "remove this group from its project delegations first",
                status_code=409, details={"projects": projects},
            )

    @staticmethod
    def _delegation_view(project: str, ledger: Ledger, groups: dict[str, ServerGroup]) -> dict[str, Any]:
        row = ledger.policies.get(project)
        queued = [
            {
                "job_id": job.id, "task": job.task_ref, "state": job.state,
                "server_id": server, "pending": ledger.pending(job),
                "blocked_by": ledger.wait_reason(job, server or job.pinned_endpoint_id),
            }
            for (owner, server), jobs in ledger.jobs.items() if owner == project
            for job in jobs
        ]
        return {
            "project": project, "revision": row.revision if row else 0,
            "state": policy_state(row, ledger.now),
            "groups": [groups[key].display_name for key in json_load(row.group_ids_json) if key in groups] if row else [],
            "max_gpus": row.max_gpus if row else None,
            "allow_queue": row.allow_queue if row else False,
            "expires_at": _iso(row.expires_at) if row else None,
            "used_gpus": ledger.used[project], "queued": queued,
        }

    def project_status(self, project: str | None = None) -> dict[str, Any]:
        """A read never registers an unknown project or renews any leases."""
        def operation(session: Session) -> dict[str, Any]:
            ledger = self._project_ledger(session, utcnow())
            groups = self._server_groups_by_id(session)
            projects = [self._delegation_project(project)] if project is not None else session.scalars(
                select(Project.id).where(Project.id.not_in([SYSTEM_PROJECT_ID, QUEUE_PROJECT_ID])).order_by(Project.id)
            )
            return {"projects": [self._delegation_view(name, ledger, groups) for name in projects]}

        return self._read(operation)

    def update_project(self, actor: ActorContext, change: ProjectUpdate) -> dict[str, Any]:
        self._require_role(actor, MUTATING_ROLES)
        project = self._delegation_project(change.project)

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            groups = self._server_groups_by_id(session)
            before = self._delegation_view(project, self._project_ledger(session, now), groups)
            row = session.get(ProjectDelegation, project)
            ids = [
                self._resolve_group_name(session, name, change.group_versions.get(name)).id
                for name in change.groups
            ]
            if len(set(ids)) != len(ids):
                raise BrokerError("invalid_request", "select each group once", status_code=422)
            deadline = ensure_utc(change.expires_at) if change.expires_at else None
            if row and (
                json_load(row.group_ids_json) == ids and row.max_gpus == change.max_gpus
                and row.allow_queue == change.allow_queue and _as_utc(row.expires_at) == deadline
            ):
                return before
            if before["revision"] != change.expected_revision:
                raise BrokerError(
                    "project_changed", "the project delegation changed; review it before editing",
                    status_code=409, details={"current": before},
                )
            if deadline and deadline <= now:
                raise BrokerError("project_expired", "choose a future expiry", status_code=422)
            if row is None:
                if change.action == "clear":
                    return before
                self._ensure_claim_project(session, project, now)
                row = ProjectDelegation(project_id=project, revision=0)
                session.add(row)
            row.revision += 1
            row.group_ids_json = json_dump(ids)
            row.max_gpus = change.max_gpus
            row.allow_queue = change.allow_queue
            row.expires_at = deadline
            # A previous one-off decision cannot outlive a new delegation.
            for job in session.scalars(select(Job).where(
                Job.project_id == project, Job.ended_at.is_(None),
                or_(Job.authorized_once.is_(True), Job.pending_edit_json.is_not(None)),
            )):
                job.authorized_once = False
                if job.pending_edit_json:
                    pending = json_load(job.pending_edit_json)
                    if pending["fields"].get("authorized_once"):
                        pending["fields"]["authorized_once"] = False
                        job.pending_edit_json = json_dump(pending)
            session.flush()
            after = self._delegation_view(project, self._project_ledger(session, now), groups)
            self._audit(
                session, actor_id=actor.id, action=f"project.{change.action}", resource_type="project",
                resource_id=project, result="success", before=before, after=after, now=now,
            )
            self._bump_revision(session, now)
            return after

        return self._write(operation)

    def _check_project_scope(
        self, session: Session, project: str, now: datetime, *, queued: bool,
        authorized_once: bool, groups: list[str], endpoints: list[str], count: int,
    ) -> None:
        policy = session.get(ProjectDelegation, project)
        if policy is None:
            return
        selected = set(groups) | {
            item.server_group_id if (item := session.get(Endpoint, key)) else None
            for key in endpoints
        }
        code = denied(policy, now, groups=selected, queued=queued, authorized_once=authorized_once)
        if code:
            message = {
                "project_expired": "the delegation expired; ask for instructions for this task",
                "project_cleared": "the delegation was cleared; ask for instructions for this task",
                "project_scope": "the selected resources are outside this project's allowed groups",
                "project_queue_disabled": "the project does not allow unattended jobs",
            }
            raise BrokerError(code, message[code], status_code=409, details={"project": project})
        if policy_state(policy, now) != "active":
            return
        if queued and authorized_once:
            raise BrokerError("project_active", "omit authorized_once while delegated", status_code=409)
        # Waiting jobs consume no quota. Their minimum must fit under the
        # absolute ceiling; the server will cap any elastic maximum at launch.
        if queued and count <= policy.max_gpus:
            return
        used = self._project_ledger(session, now).used[project]
        if count + (0 if queued else used) > policy.max_gpus:
            raise BrokerError(
                "project_quota", "the requested GPUs exceed this project's shared limit", status_code=409,
                details={"project": project, "max_gpus": policy.max_gpus, "used_gpus": used,
                         "gpu_count": count, "available_gpus": max(0, policy.max_gpus - used)},
            )

    def _check_project_request(self, session: Session, request_data: RequestCreate, now: datetime) -> None:
        constraints = request_data.constraints
        self._check_project_scope(
            session, request_data.project_id, now, queued=False, authorized_once=request_data.authorized_once,
            groups=constraints.server_group_ids, endpoints=constraints.endpoint_ids, count=constraints.gpu_count,
        )

    def _check_project_queue(
        self, session: Session, project_id: str, spec: JobSpec, now: datetime, authorized_once: bool,
    ) -> None:
        self._check_project_scope(
            session, project_id, now, queued=True, authorized_once=authorized_once,
            groups=[spec.server_group_id] if spec.server_group_id else [],
            endpoints=[spec.server_id] if spec.server_id else [], count=spec.gpu_count,
        )

    # ---- atomic scheduling -----------------------------------------------------

    def _project_usage(self, session: Session) -> tuple[dict[str, int], dict[str, int]]:
        gpu_usage: dict[str, int] = defaultdict(int)
        lease_usage: dict[str, int] = defaultdict(int)
        active_leases = session.scalars(
            select(Lease).where(Lease.state.in_(ACTIVE_LEASE_STATES), Lease.kind == "workload")
        ).all()
        for lease in active_leases:
            lease_usage[lease.project_id] += 1
            gpu_usage[lease.project_id] += len(
                session.scalars(
                    select(LeaseResource.gpu_id).where(
                        LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
                    )
                ).all()
            )
            for allocation in self._allocations(session, lease.id):
                if allocation.provider_id != "builtin":
                    # Legacy resources were counted above; new delegated leases need no synthetic GPUs.
                    count = sum(item["gpu_count"] for item in json_load(allocation.locations_json))
                    old_count = len(session.scalars(select(LeaseResource).where(
                        LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
                    )).all())
                    gpu_usage[lease.project_id] += max(0, count - old_count)
        for pending in session.scalars(select(ResourceAllocation).where(
            ResourceAllocation.lease_id.is_(None),
            ResourceAllocation.state.in_(["applying", "unconfirmed", "active", "release_pending"]),
        )).all():
            requested = json_load(pending.request_json)
            project_id = requested["project_id"]
            gpu_usage[project_id] += requested["constraints"]["gpu_count"]
            lease_usage[project_id] += 1
        return gpu_usage, lease_usage

    def _project_can_allocate(
        self,
        session: Session,
        project: Project,
        constraints: ResourceConstraints,
        gpu_usage: dict[str, int],
        lease_usage: dict[str, int],
    ) -> str | None:
        if (
            project.quota_gpus is not None
            and gpu_usage[project.id] + constraints.gpu_count > project.quota_gpus
        ):
            return f"project GPU quota {project.quota_gpus} would be exceeded"
        if (
            project.concurrency_limit is not None
            and lease_usage[project.id] >= project.concurrency_limit
        ):
            return f"project concurrency limit {project.concurrency_limit} is reached"
        return None

    @staticmethod
    def _ensure_claim_project(
        session: Session, project_id: str, now: datetime, *, internal: bool = False
    ) -> Project:
        """Persist a neutral project tag only because request rows reference it.

        A project id is supplied by the claimant; it is not an enrollment or
        endpoint-access check.  Configured projects can still carry optional
        fairness or quota policy, while first use gets the neutral defaults.
        """

        if project_id == SYSTEM_PROJECT_ID or (project_id == QUEUE_PROJECT_ID and not internal):
            raise BrokerError(
                "reserved_project_id",
                "the ServerPilot internal project cannot be used by workload claims",
                status_code=422,
            )
        project = session.get(Project, project_id)
        if project is not None:
            return project
        project = Project(
            id=project_id,
            display_name=project_id,
            weight=1,
            quota_gpus=None,
            concurrency_limit=None,
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        session.add(project)
        session.flush()
        return project

    @staticmethod
    def _endpoint_commitment_usage(
        session: Session,
    ) -> dict[str, tuple[float, int]]:
        """Return active direct-lease commitments keyed by endpoint identity."""

        usage: dict[str, tuple[float, int]] = {}
        commitments = session.scalars(
            select(LeaseEndpointCommitment)
            .join(Lease, Lease.id == LeaseEndpointCommitment.lease_id)
            .where(Lease.state.in_(ACTIVE_LEASE_STATES))
        ).all()
        for commitment in commitments:
            cpu, memory = usage.get(commitment.endpoint_id, (0.0, 0))
            usage[commitment.endpoint_id] = (
                cpu + commitment.cpu_cores,
                memory + commitment.memory_mib,
            )
        return usage

    def _eligible_gpus(
        self,
        session: Session,
        *,
        constraints: ResourceConstraints,
        now: datetime,
        include_reclaimable_keepalive: bool = False,
    ) -> tuple[list[GPUDevice], dict[str, int]]:
        excluded: dict[str, int] = defaultdict(int)
        values: list[GPUDevice] = []
        direct_commitment_usage = self._endpoint_commitment_usage(session)
        generic_host_usage: dict[str, tuple[float, int]] = {}
        selected_group_ids = set(constraints.server_group_ids)
        all_gpus = session.scalars(
            select(GPUDevice).order_by(GPUDevice.endpoint_id, GPUDevice.gpu_index)
        ).all()
        # A GPU UUID is one physical card. Re-registering a machine on a new
        # forwarded port can leave a second row for that card, and leasing both
        # rows would hand the same card to two callers. Ownership convergence
        # prevents the duplicate; this keeps the allocator itself fail-closed.
        leased_gpu_ids_by_uuid: dict[str, set[str]] = defaultdict(set)
        for gpu_uuid, gpu_id in session.execute(
            select(GPUDevice.gpu_uuid, GPUDevice.id)
            .join(LeaseResource, LeaseResource.gpu_id == GPUDevice.id)
            .join(Lease, Lease.id == LeaseResource.lease_id)
            .where(LeaseResource.active.is_(True), Lease.state.in_(ACTIVE_LEASE_STATES))
        ).all():
            leased_gpu_ids_by_uuid[gpu_uuid].add(gpu_id)
        for gpu in all_gpus:
            if not gpu.present:
                excluded["absent"] += 1
                continue
            if leased_gpu_ids_by_uuid[gpu.gpu_uuid] - {gpu.id}:
                excluded["uuid_leased_elsewhere"] += 1
                continue
            if gpu.cuda_ordinal is None:
                excluded["cuda_selector"] += 1
                continue
            endpoint = session.get(Endpoint, gpu.endpoint_id)
            if endpoint is None:
                excluded["missing_endpoint"] += 1
                continue
            if endpoint.observation_profile != "linux":
                excluded["provider_managed"] += 1
                continue
            if selected_group_ids and endpoint.server_group_id not in selected_group_ids:
                excluded["server_group"] += 1
                continue
            # A named server narrows its group to that one machine: its data or
            # its container may live only there, so another member is no
            # substitute (2026-11-29: an agent spent 25 hours being handed a
            # sibling it could not use).
            if constraints.endpoint_ids and endpoint.id not in constraints.endpoint_ids:
                excluded["endpoint_allowlist"] += 1
                continue
            if endpoint.id in constraints.deny_endpoint_ids:
                excluded["endpoint_denylist"] += 1
                continue
            host_telemetry = session.get(EndpointTelemetryCurrent, (endpoint.id, "self"))
            # The allocator admits against the same figures the interface shows.
            # A container endpoint owns its cgroup budget, not the node's cores,
            # so `_host_capacity` is the authority on both sides.
            host_capacity = (
                self._host_capacity(host_telemetry) if host_telemetry is not None else None
            )
            if (
                constraints.cpu_cores is not None or constraints.memory_mib is not None
            ) and host_capacity is None:
                excluded["host_telemetry"] += 1
                continue
            if host_capacity is not None:
                direct_cpu, direct_memory = direct_commitment_usage.get(endpoint.id, (0.0, 0))
                generic_cpu, generic_memory = generic_host_usage.get(endpoint.id, (0.0, 0))
                committed_cpu = direct_cpu + generic_cpu
                committed_memory = direct_memory + generic_memory
                if (
                    constraints.cpu_cores is not None
                    and committed_cpu + constraints.cpu_cores > host_capacity["cpu_cores"]
                ):
                    excluded["committed_cpu"] += 1
                    continue
                if (
                    constraints.memory_mib is not None
                    and committed_memory + constraints.memory_mib
                    > host_capacity["memory_total_mib"]
                ):
                    excluded["committed_memory"] += 1
                    continue
            if constraints.min_available_cpu_cores is not None:
                if host_capacity is None:
                    excluded["host_telemetry"] += 1
                    continue
                available_cpu_cores = host_capacity["cpu_available_cores"]
                # A share we cannot compute is not a share we can promise.
                if available_cpu_cores is None:
                    excluded["host_telemetry"] += 1
                    continue
                if available_cpu_cores < constraints.min_available_cpu_cores:
                    excluded["available_cpu"] += 1
                    continue
            if constraints.min_available_memory_mib is not None:
                if host_capacity is None:
                    excluded["host_telemetry"] += 1
                    continue
                if host_capacity["memory_available_mib"] < constraints.min_available_memory_mib:
                    excluded["available_memory"] += 1
                    continue
            if constraints.gpu_ids and gpu.id not in constraints.gpu_ids:
                excluded["gpu_allowlist"] += 1
                continue
            if gpu.id in constraints.deny_gpu_ids:
                excluded["gpu_denylist"] += 1
                continue
            endpoint_labels = set(json_load(endpoint.labels_json))
            gpu_labels = set(json_load(gpu.labels_json))
            if not set(constraints.endpoint_labels).issubset(endpoint_labels):
                excluded["endpoint_labels"] += 1
                continue
            if not set(constraints.gpu_labels).issubset(gpu_labels):
                excluded["gpu_labels"] += 1
                continue
            if (
                constraints.min_total_vram_mib
                and gpu.total_vram_mib < constraints.min_total_vram_mib
            ):
                excluded["total_vram"] += 1
                continue
            state, _reason = self._gpu_state(session, gpu, now)
            reclaimable_keepalive = False
            occupying_lease = self._active_lease_for_gpu(session, gpu.id)
            if occupying_lease is not None and occupying_lease.kind == "keepalive":
                # This opt-in is used only by the pure reclaim planner. A
                # normal claim path never treats keepalive capacity as free:
                # an adapter stop plus fresh empty observation must occur
                # before the caller runs its ordinary claim.
                if not include_reclaimable_keepalive:
                    excluded["keepalive"] += 1
                    continue
                # A keeper we cannot currently observe is not reclaimable
                # capacity. Stopping it needs the host to answer, and a host
                # that stopped answering is exactly the one whose cards must
                # not be picked: the claim would spend its entire budget on an
                # SSH timeout instead of choosing a reachable host.
                if state not in {"KEEPALIVE", "AVAILABLE"}:
                    excluded[state.lower()] += 1
                    continue
                status, _keepalive_reason = self._keepalive_gpu_status(
                    session, gpu, occupying_lease, now
                )
                if occupying_lease.state != "ACTIVE" or status not in {"ON", "OFF"}:
                    excluded["keepalive_not_verified"] += 1
                    continue
                reclaimable_keepalive = True
            elif state != "AVAILABLE":
                excluded[state.lower()] += 1
                continue
            telemetry = self._latest_telemetry(session, gpu.id)
            assert telemetry is not None  # AVAILABLE implies fresh telemetry
            if (
                constraints.min_free_vram_mib is not None
                and telemetry.memory_free_mib < constraints.min_free_vram_mib
                and not reclaimable_keepalive
            ):
                excluded["free_vram"] += 1
                continue
            values.append(gpu)
        return values, dict(excluded)

    def preview_request(self, request_data: RequestCreate) -> dict[str, Any]:
        """Try the same host, queue and placement rules, without claiming or contacting a provider."""

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            constraints = request_data.constraints
            self._require_known_scope(session, constraints)
            self._check_target_versions(session, request_data)
            self._enforce_direct_group_selection(session, constraints, now=now)
            project = session.get(Project, request_data.project_id)
            if project is not None:
                if not project.enabled:
                    raise BrokerError("project_disabled", "project is disabled", status_code=409)
                self._check_project_request(session, request_data, now)
                blocked = self._project_can_allocate(session, project, constraints, *self._project_usage(session))
                if blocked:
                    raise BrokerError(
                        "no_capacity", blocked, status_code=409,
                        details={"gpu_count": constraints.gpu_count, "project_policy": blocked},
                    )
            for reclaim in (False, True):
                candidates, excluded = self._eligible_gpus(
                    session, constraints=constraints, now=now, include_reclaimable_keepalive=reclaim,
                )
                candidates, held_back = self._leave_queue_its_cards(session, request_data, candidates)
                if held_back:
                    excluded["reserved_for_queue"] = held_back
                chosen = self._select_resources_in_group_partitions(session, candidates, constraints)
                if chosen:
                    return {"available": True, "server_id": chosen[0].endpoint_id, "gpu_count": len(chosen),
                            "reclaims_keepalive": reclaim}
                if not excluded.get("keepalive"):
                    break
            self._refuse_beyond_any_server(session, constraints, lease=None)
            if constraints.endpoint_ids or constraints.server_group_ids:
                from serverpilot.plugins import get_plugin
                providers = []
                for endpoint in session.scalars(select(Endpoint).where(Endpoint.observation_profile != "linux")):
                    if constraints.endpoint_ids and endpoint.id not in constraints.endpoint_ids:
                        continue
                    if constraints.server_group_ids and endpoint.server_group_id not in constraints.server_group_ids:
                        continue
                    plugin = get_plugin(endpoint.observation_profile)
                    if plugin and "apply" in plugin.capabilities:
                        providers.append((endpoint, plugin))
                if len(providers) > 1:
                    raise BrokerError("provider_selection_ambiguous", "choose one provider server", status_code=409)
                if providers:
                    endpoint, plugin = providers[0]
                    maximum = plugin.limits["max_lease_seconds"]
                    if request_data.duration_seconds == UNDECLARED_DURATION_SECONDS:
                        raise BrokerError("duration_required", "cluster jobs need duration_seconds", status_code=422)
                    if maximum is not None and request_data.duration_seconds > maximum:
                        raise BrokerError("duration_exceeds_provider_limit", "duration exceeds the provider limit",
                                          status_code=422, details={"max_lease_seconds": maximum})
                    return {"available": None, "reason": "provider_decides", "server_id": endpoint.id,
                            "gpu_count": constraints.gpu_count, "max_lease_seconds": maximum}
            raise BrokerError(
                "no_capacity", "no free GPUs match this request", status_code=409,
                details={"gpu_count": constraints.gpu_count, "candidate_count": len(candidates), "excluded": excluded},
            )

        return self._read(operation)

    def plan_keepalive_reclaim(self, request_data: RequestCreate) -> dict[str, Any]:
        """Purely plan exact verified keepalive GPUs that could satisfy a claim.

        The planner deliberately does not alter a lease or adapter. It uses
        the allocator's own filter and topology selector with ``KEEPALIVE``
        admitted only as a temporary planning candidate. A caller may reclaim
        only the returned per-GPU set, obtain fresh empty telemetry, finalize
        those leases, and then run the ordinary claim through its normal
        admission path.
        """

        def operation(session: Session) -> dict[str, Any]:
            now = utcnow()
            self._check_project_request(session, request_data, now)
            self._check_target_versions(session, request_data)
            candidates, excluded = self._eligible_gpus(
                session,
                constraints=request_data.constraints,
                now=now,
                include_reclaimable_keepalive=True,
            )
            candidates, held_back = self._leave_queue_its_cards(session, request_data, candidates)
            if held_back:
                excluded["reserved_for_queue"] = held_back
            selected = self._select_resources_in_group_partitions(
                session, candidates, request_data.constraints
            )
            if selected is None:
                return {
                    "snapshot_revision": self._revision(session),
                    "complete": False,
                    "transitions": [],
                    "candidate_count": len(candidates),
                    "excluded": excluded,
                }
            transitions: list[dict[str, Any]] = []
            for gpu in selected:
                lease = self._active_lease_for_gpu(session, gpu.id)
                if lease is None or lease.kind != "keepalive":
                    continue
                status, _reason = self._keepalive_gpu_status(session, gpu, lease, now)
                if lease.state != "ACTIVE" or status not in {"ON", "OFF"}:
                    return {
                        "snapshot_revision": self._revision(session),
                        "complete": False,
                        "transitions": [],
                        "excluded": {**excluded, "keepalive_not_verified": 1},
                    }
                transitions.append(
                    {
                        "action": "reclaim",
                        "endpoint_id": gpu.endpoint_id,
                        "gpu_id": gpu.id,
                        "gpu_uuid": gpu.gpu_uuid,
                        "lease_id": lease.id,
                    }
                )
            return {
                "snapshot_revision": self._revision(session),
                "complete": True,
                "transitions": transitions,
                "excluded": excluded,
            }

        return self._read(operation)

    @staticmethod
    def _select_resources(
        candidates: list[GPUDevice], constraints: ResourceConstraints
    ) -> list[GPUDevice] | None:
        if len(candidates) < constraints.gpu_count:
            return None
        by_endpoint: dict[str, list[GPUDevice]] = defaultdict(list)
        for gpu in candidates:
            by_endpoint[gpu.endpoint_id].append(gpu)
        for values in by_endpoint.values():
            values.sort(key=lambda item: item.gpu_index)

        if constraints.placement == "exact":
            by_id = {gpu.id: gpu for gpu in candidates}
            try:
                return [by_id[gpu_id] for gpu_id in constraints.gpu_ids]
            except KeyError:
                return None

        # Best fit is the single host-ordering rule: prefer the host with the
        # fewest eligible GPUs that can still serve what is asked of it, so a
        # host holding a large free block stays intact for a request that needs
        # the whole block. A single card must not break the last eight-card
        # machine. Ties resolve on endpoint id, which is unique, so the order is
        # total. Placement does not participate: once the host count is fixed,
        # pack and spread would choose the same hosts.
        def best_fit(hosts: list[tuple[str, list[GPUDevice]]]) -> list[tuple[str, list[GPUDevice]]]:
            return sorted(hosts, key=lambda item: (len(item[1]), item[0]))

        per_node = constraints.gpus_per_node
        if per_node is not None:
            hosts = best_fit([item for item in by_endpoint.items() if len(item[1]) >= per_node])
            if len(hosts) < constraints.nodes:
                return None
            selected: list[GPUDevice] = []
            for _endpoint_id, values in hosts[: constraints.nodes]:
                selected.extend(values[:per_node])
            return selected if len(selected) == constraints.gpu_count else None

        fitting = best_fit(
            [item for item in by_endpoint.items() if len(item[1]) >= constraints.gpu_count]
        )

        if constraints.same_host:
            if not fitting:
                return None
            return fitting[0][1][: constraints.gpu_count]

        if constraints.placement == "pack":
            if fitting:
                return fitting[0][1][: constraints.gpu_count]
            # Nothing fits alone. Spanning stays possible, but consume the
            # largest blocks first so it costs the fewest hosts.
            ordered = [
                gpu
                for _endpoint_id, values in sorted(
                    by_endpoint.items(), key=lambda item: (-len(item[1]), item[0])
                )
                for gpu in values
            ]
            return ordered[: constraints.gpu_count]

        # spread: take one GPU per endpoint in rounds, then fill deterministically.
        selected = []
        queues = [values[:] for _endpoint, values in sorted(by_endpoint.items())]
        while queues and len(selected) < constraints.gpu_count:
            next_queues: list[list[GPUDevice]] = []
            for values in queues:
                if len(selected) >= constraints.gpu_count:
                    break
                if values:
                    selected.append(values.pop(0))
                if values:
                    next_queues.append(values)
            queues = next_queues
        return selected if len(selected) == constraints.gpu_count else None

    def _select_resources_in_group_partitions(
        self,
        session: Session,
        candidates: list[GPUDevice],
        constraints: ResourceConstraints,
    ) -> list[GPUDevice] | None:
        """Choose GPUs inside one server-group partition only.

        Ungrouped endpoints share one partition. Existing host topology and
        best-fit stay in ``_select_resources``; this only prevents a lease from
        mixing two groups, or a group with ungrouped hosts.
        """

        if not candidates:
            return None
        partitions: dict[str | None, list[GPUDevice]] = defaultdict(list)
        for gpu in candidates:
            endpoint = session.get(Endpoint, gpu.endpoint_id)
            partitions[None if endpoint is None else endpoint.server_group_id].append(gpu)
        chosen: list[GPUDevice] | None = None
        chosen_score: tuple[int, int, str, str] | None = None
        for group_id, gpus in partitions.items():
            selected = self._select_resources(gpus, constraints)
            if selected is None:
                continue
            used = {gpu.endpoint_id for gpu in selected}
            eligible_by_host: dict[str, int] = defaultdict(int)
            for gpu in gpus:
                eligible_by_host[gpu.endpoint_id] += 1
            host_score = min((eligible_by_host[host_id], host_id) for host_id in used)
            score = (len(used), host_score[0], host_score[1], group_id or "")
            if chosen_score is None or score < chosen_score:
                chosen = selected
                chosen_score = score
        return chosen

    def _refuse_beyond_any_server(
        self, session: Session, constraints: ResourceConstraints, *, lease: Lease | None
    ) -> None:
        """Refuse, for good, a count no server in reach could ever give.

        ``no_capacity`` tells the caller to wait, and a claim for more cards
        than its servers have would wait forever: an agent repeating it every
        minute is the observed result. Growing a task is measured against what
        its servers hold beyond the task's own cards. When the size is not
        knowable here (a scheduler-managed server, one never observed, a claim
        that may span servers or filters cards) the ordinary refusal stands.
        """

        if not constraints.same_host or constraints.nodes != 1 or any((
            constraints.gpu_ids, constraints.gpu_labels, constraints.endpoint_labels,
            constraints.min_total_vram_mib, constraints.min_free_vram_mib,
        )):
            return
        endpoints = session.scalars(select(Endpoint).order_by(Endpoint.id)).all()
        if constraints.endpoint_ids:
            reach = [item for item in endpoints if item.id in constraints.endpoint_ids]
        elif constraints.server_group_ids:
            reach = [item for item in endpoints if item.server_group_id in constraints.server_group_ids]
        else:
            reach = list(endpoints)
        reach = [item for item in reach if item.id not in constraints.deny_endpoint_ids]
        if any(item.observation_profile != "linux" for item in reach):
            return
        own = set() if lease is None else set(session.scalars(select(LeaseResource.gpu_id).where(
            LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
        )).all())
        largest = max((
            sum(1 for gpu_id in session.scalars(select(GPUDevice.id).where(
                GPUDevice.endpoint_id == item.id, GPUDevice.present.is_(True),
                GPUDevice.cuda_ordinal.is_not(None),
            )).all() if gpu_id not in own)
            for item in reach
        ), default=0)
        if constraints.gpu_count <= largest:
            return
        unknown = sum(item.resource_kind == "unknown" for item in reach)
        if unknown:
            raise BrokerError(
                "no_capacity", "waiting for the first complete GPU observation", status_code=409,
                details={"gpu_count": constraints.gpu_count, "excluded": {"unknown_capacity": unknown},
                         "reason": "unknown_capacity", "retry_after_seconds": 30},
            )
        details: dict[str, Any] = {"gpu_count": constraints.gpu_count, "largest_server": largest}
        if lease is None:
            message = f"no server can give {constraints.gpu_count} GPUs; the most is {largest}"
        else:
            # A task may still grow onto a server it names; only these are full.
            details["grows_on"] = [item.id for item in reach]
            message = (
                f"these servers can add at most {largest} GPUs to this task, not {constraints.gpu_count}; "
                "name another server with server_id to add cards there"
            )
        raise BrokerError("gpu_count_too_large", message, status_code=409, details=details)

    def _issue_lease(
        self,
        session: Session,
        actor_id: str,
        project: Project,
        request_data: RequestCreate,
        constraints_payload: dict[str, Any],
        *,
        now: datetime,
        revision: int,
    ) -> tuple[Lease, AuditEvent]:
        """Issue the one lease a claim asks for, or say why no GPUs fit.

        A claim either fits right now or it does not. Waiting belongs to the
        job queue, whose dispatcher makes this same claim when a job's turn
        comes; a claim itself is never held over.
        """

        constraints = request_data.constraints
        self._check_project_request(session, request_data, now)
        gpu_usage, lease_usage = self._project_usage(session)
        policy_block = self._project_can_allocate(
            session, project, constraints, gpu_usage, lease_usage
        )
        if policy_block:
            # A project limit and an occupied fleet are the same answer to the
            # caller: nothing was allocated and nothing is waiting.
            raise BrokerError(
                "no_capacity",
                f"no free GPUs match this request (need {constraints.gpu_count})",
                status_code=409,
                details={"gpu_count": constraints.gpu_count, "project_policy": policy_block},
            )
        candidates, excluded = self._eligible_gpus(session, constraints=constraints, now=now)
        candidates, held_back = self._leave_queue_its_cards(session, request_data, candidates)
        if held_back:
            excluded["reserved_for_queue"] = held_back
        resources = self._select_resources_in_group_partitions(session, candidates, constraints)
        if resources is None:
            self._refuse_beyond_any_server(session, constraints, lease=None)
            raise BrokerError(
                "no_capacity",
                f"no free GPUs match this request (need {constraints.gpu_count})",
                status_code=409,
                # Counts per exclusion reason, so the caller can see whether the
                # cards went to other claims, to keepalive, or to stale telemetry.
                details={
                    "gpu_count": constraints.gpu_count,
                    "candidate_count": len(candidates),
                    "excluded": excluded,
                },
            )
        lease = Lease(
            id=secrets.token_hex(16),
            actor_id=actor_id,
            project_id=project.id,
            kind="workload",
            task_ref=request_data.task_ref,
            purpose=request_data.purpose,
            constraints_json=json_dump(constraints_payload),
            duration_seconds=request_data.duration_seconds,
            state="HELD",
            issued_at=now,
            expires_at=now + timedelta(seconds=request_data.duration_seconds),
            last_heartbeat_at=now,
            activated_at=None,
            released_at=None,
            release_reason=None,
            issued_revision=revision,
        )
        session.add(lease)
        session.flush()
        for gpu in resources:
            session.add(
                LeaseResource(lease_id=lease.id, gpu_id=gpu.id, active=True, released_at=None)
            )
        endpoint_ids = sorted({gpu.endpoint_id for gpu in resources})
        for endpoint_id in endpoint_ids:
            session.add(
                LeaseEndpointCommitment(
                    lease_id=lease.id,
                    endpoint_id=endpoint_id,
                    cpu_cores=constraints.cpu_cores or 0.0,
                    memory_mib=constraints.memory_mib or 0,
                    created_at=now,
                )
            )
        self._sync_direct_allocations(session, lease, resources, now)
        session.flush()
        event = self._audit(
            session,
            actor_id=actor_id,
            action="lease.issued",
            resource_type="lease",
            resource_id=lease.id,
            result="success",
            after={
                "gpu_ids": [gpu.id for gpu in resources],
                "state": lease.state,
                "endpoint_commitments": {
                    endpoint_id: {
                        "cpu_cores": constraints.cpu_cores or 0.0,
                        "memory_mib": constraints.memory_mib or 0,
                    }
                    for endpoint_id in endpoint_ids
                },
            },
            summary={
                "project_id": project.id,
                "task_ref": lease.task_ref,
                "candidate_count": len(candidates),
                "excluded": excluded,
                "placement": constraints.placement,
                "gang_size": len(resources),
            },
            now=now,
        )
        return lease, event

    @staticmethod
    def _require_known_scope(session: Session, constraints: ResourceConstraints) -> None:
        """Refuse a claim naming a server or group that does not exist.

        An unknown server id used to fall through to the allocator, which
        excluded every card and answered ``no_capacity``: a retryable refusal
        for something no wait could ever change.
        """

        missing_servers = [
            endpoint_id for endpoint_id in constraints.endpoint_ids
            if session.get(Endpoint, endpoint_id) is None
        ]
        if missing_servers:
            raise BrokerError(
                "endpoint_not_found",
                f"unknown endpoint_ids: {missing_servers}",
                status_code=404,
                details={"server_ids": missing_servers},
            )
        missing_groups = [
            group_id for group_id in constraints.server_group_ids
            if session.get(ServerGroup, group_id) is None
        ]
        if missing_groups:
            raise BrokerError(
                "server_group_not_found",
                "this group no longer exists",
                status_code=404,
                details={"groups": list(session.scalars(select(ServerGroup.display_name).order_by(ServerGroup.display_name)))},
            )

    def _enforce_direct_group_selection(
        self,
        session: Session,
        constraints: ResourceConstraints,
        *,
        now: datetime,
    ) -> None:
        if constraints.gpu_count <= 0:
            return
        pinned = [session.get(Endpoint, endpoint_id) for endpoint_id in constraints.endpoint_ids]
        if constraints.server_group_ids:
            # A named server must belong to the group named with it; naming a
            # server in another group is a mistake, not a narrower choice.
            outside = [
                endpoint.id for endpoint in pinned
                if endpoint is not None and endpoint.server_group_id not in constraints.server_group_ids
            ]
            if outside:
                names = list(session.scalars(select(ServerGroup.display_name).where(
                    ServerGroup.id.in_(constraints.server_group_ids)
                )))
                raise BrokerError(
                    "server_not_in_group",
                    f"{', '.join(outside)} is not in {', '.join(names)}",
                    status_code=409,
                    details={"server_ids": outside, "groups": names},
                )
            return
        # A named server is a choice of machine, and of its group with it.
        if pinned:
            return
        groups = self._server_groups_by_id(session)
        if not groups:
            return
        raise BrokerError(
            "group_selection_required",
            "select a group by name before requesting GPUs",
            status_code=409,
            details=self._group_selection_details(session, groups, now),
        )

    def _group_selection_details(
        self,
        session: Session,
        groups: Mapping[str, ServerGroup],
        now: datetime,
    ) -> dict[str, Any]:
        endpoints = session.scalars(select(Endpoint).order_by(Endpoint.id)).all()
        gpus = session.scalars(
            select(GPUDevice)
            .where(GPUDevice.present.is_(True))
            .order_by(GPUDevice.endpoint_id, GPUDevice.gpu_index)
        ).all()
        gpus_by_endpoint: dict[str, list[GPUDevice]] = defaultdict(list)
        for gpu in gpus:
            gpus_by_endpoint[gpu.endpoint_id].append(gpu)

        def server_shape(endpoint: Endpoint) -> dict[str, Any]:
            skus: dict[tuple[str, int], dict[str, int]] = {}
            for gpu in gpus_by_endpoint.get(endpoint.id, []):
                key = (gpu.name, gpu.total_vram_mib)
                bucket = skus.setdefault(
                    key,
                    {
                        "name": gpu.name,
                        "vram_mib": gpu.total_vram_mib,
                        "total_count": 0,
                        "available_count": 0,
                    },
                )
                bucket["total_count"] += 1
                state, _reason = self._gpu_state(session, gpu, now)
                if state in {"AVAILABLE", "KEEPALIVE"}:
                    bucket["available_count"] += 1
            return {
                "server_id": endpoint.id,
                "gpus": [skus[key] for key in sorted(skus, key=lambda item: (item[0], item[1]))],
            }

        group_payloads = []
        for group_id in sorted(groups):
            group = groups[group_id]
            members = [endpoint for endpoint in endpoints if endpoint.server_group_id == group.id]
            group_payloads.append(
                {
                    "name": group.display_name,
                    "workspace_path": group.workspace_path,
                    "servers": [server_shape(endpoint) for endpoint in members],
                }
            )
        ungrouped = [
            server_shape(endpoint) for endpoint in endpoints if endpoint.server_group_id is None
        ]
        return {"server_groups": group_payloads, "ungrouped_servers": ungrouped}

    def _create_request_in_session(
        self,
        session: Session,
        actor: ActorContext,
        request_data: RequestCreate,
        *,
        idempotency_key: str | None,
        idempotency_action: str,
        persistent_lease: bool = False,
        idempotency_checked: bool = False,
    ) -> dict[str, Any]:
        if not idempotency_checked and idempotency_key is not None:
            existing = self._idempotent(
                session, actor=actor, action=idempotency_action, key=idempotency_key
            )
            if existing is not None:
                return existing
        now = utcnow()
        self._check_target_versions(session, request_data)
        held = self._held_task(session, actor, request_data) if actor.session_id or persistent_lease else None
        if held is not None:
            return held
        project = self._ensure_claim_project(
            session, request_data.project_id, now, internal=self._is_queue_actor(actor),
        )
        if not project.enabled:
            raise BrokerError("project_disabled", "project is disabled", status_code=409)
        self._require_known_scope(session, request_data.constraints)
        self._enforce_direct_group_selection(
            session,
            request_data.constraints,
            now=now,
        )
        revision = self._bump_revision(session, now)
        constraints_payload = request_data.constraints.model_dump(mode="json")
        lease, event = self._issue_lease(
            session,
            actor.id,
            project,
            request_data,
            constraints_payload,
            now=now,
            revision=revision,
        )
        if persistent_lease:
            lease.expires_at = None
        lease.owner_session_id = actor.session_id
        result = {
            "event_id": event.id,
            "snapshot_revision": revision,
            "lease": self._lease_dict(session, lease),
            "authority": "ServerPilot only allocates GPUs; starting work still needs the authorization of the project or resource owner.",
        }
        if idempotency_key is not None:
            self._remember_idempotency(
                session,
                actor=actor,
                action=idempotency_action,
                key=idempotency_key,
                response=result,
                now=now,
            )
        return result

    def _release_plugin_allocation_before_write(self, allocation: dict[str, str]) -> None:
        """Give an authorized plugin allocation back before taking the writer lock."""

        from serverpilot.plugins import PluginError, release_plugin

        def mark(session: Session, state: str, error: str | None) -> None:
            record = session.get(ResourceAllocation, allocation["id"])
            record.state = state
            record.last_error = error
            record.updated_at = utcnow()
            if state == "released":
                record.confirmed_at = record.updated_at
            self._bump_revision(session, record.updated_at)
        self._write(lambda session: mark(session, "release_pending", None))
        try:
            release_plugin(allocation["plugin_id"], allocation_ref=allocation["allocation_ref"])
        except PluginError as exc:
            error_text = str(exc)
            self._write(lambda session: mark(session, "release_pending", error_text))
            raise BrokerError("plugin_release_failed", "the return is unconfirmed, so the allocation stays", status_code=409,
                              details={"allocation_id": allocation["id"]}) from exc
        self._write(lambda session: mark(session, "released", None))

    def create_request(
        self,
        actor: ActorContext,
        request_data: RequestCreate,
        *,
        idempotency_key: str | None,
        persistent_lease: bool = False,
    ) -> dict[str, Any]:
        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            return self._create_request_in_session(
                session,
                actor,
                request_data,
                idempotency_key=idempotency_key,
                idempotency_action="request.create",
                persistent_lease=persistent_lease,
                )

        return self._write(operation)

    @staticmethod
    def _require_available_lease(lease: Lease) -> None:
        if lease.pending_return:
            raise BrokerError(
                "lease_return_pending", "the operator is returning this task; wait for confirmation", status_code=409,
            )

    def _release_target(
        self, session: Session, actor: ActorContext, lease_id: str, *,
        reason: str, idempotency_key: str | None, operator_override: bool,
    ) -> Lease | dict[str, Any]:
        """Authorize before any remote action and again at commit, or replay an existing release."""

        self._require_role(actor, MUTATING_ROLES)
        if operator_override and actor.role not in {"operator", "admin"}:
            raise BrokerError(
                "operator_role_required",
                "human lease correction requires an operator role",
                status_code=403,
            )
        if not reason.strip():
            raise BrokerError("release_reason_required", "releasing GPUs needs a reason", status_code=422)
        lease = session.get(Lease, lease_id)
        if lease is None:
            raise BrokerError("lease_not_found", "no such lease", status_code=404)
        self._reject_generic_keepalive_mutation(lease)
        if idempotency_key is not None:
            existing = self._idempotent(session, actor=actor, action="lease.release", key=idempotency_key)
            if existing is not None:
                if existing["lease"]["id"] != lease_id:
                    raise BrokerError(
                        "idempotency_conflict", "this key was already used to release another lease", status_code=409,
                    )
                return existing
        if not self._can_manage_lease(actor, lease) and not operator_override:
            raise BrokerError("lease_forbidden", "cannot release another agent's lease", status_code=403)
        self._refuse_queue_held(actor, lease)
        self._require_available_lease(lease)
        if idempotency_key is not None and session.scalar(select(OperatorReturn.lease_id).where(
            OperatorReturn.actor_id == actor.id, OperatorReturn.key == idempotency_key,
        )):
            raise BrokerError(
                "idempotency_conflict", "this key is already returning another lease", status_code=409,
            )
        if lease.state in TERMINAL_LEASE_STATES:
            raise BrokerError("lease_already_released", "this lease has already ended", status_code=409)
        return lease

    def prepare_operator_return(
        self, actor: ActorContext, lease_id: str, *, reason: str, idempotency_key: str,
        project_id: str | None = None, expected_epoch: int | None = None,
        expected_process_keys: list[str] | None = None,
    ) -> OperatorReturnPlan | dict[str, Any]:
        """An explicit stop from the App, or from an agent in the run's own project."""

        def operation(session: Session) -> OperatorReturnPlan | dict[str, Any]:
            lease = self._release_target(
                session, actor, lease_id, reason=reason, idempotency_key=idempotency_key,
                operator_override=project_id is None,
            )
            if isinstance(lease, dict):
                return lease
            self._check_lease_version(lease, project_id, expected_epoch)
            now = utcnow()
            age = (now - (_as_utc(lease.issued_at) or now)).total_seconds()
            provider = self._plugin_allocation_payload(session, lease)
            if not provider:
                self._require_observed_cards(session, self._active_cards(session, lease), now, idle=False)
            plan = OperatorReturnPlan({}, [])
            seen = set()
            observed_keys = set()
            for gpu in session.scalars(select(GPUDevice).join(LeaseResource).where(
                LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True),
            )):
                processes = self._current_processes(session, gpu.id, now)
                if not processes:
                    continue
                observed_keys.update(self._process_key(process) for process in processes)
                direct = not provider and gpu.node_id == "self"
                if direct:
                    target = plan.targets.setdefault(gpu.endpoint_id, StopPlan(task_age_seconds=age))
                    target.cards.append(Card(gpu.gpu_index, gpu.gpu_uuid))
                for process in processes:
                    identity = (gpu.endpoint_id, gpu.node_id, process.pid, process.boot_id)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    if not direct:
                        plan.skipped.append({
                            "server_id": gpu.endpoint_id, "pid": process.pid, "executable": process.executable,
                            "result": "skipped", "detail": "集群节点上的进程由调度器管理",
                        })
                    elif process.username is None:
                        # A driver PID outside the login namespace cannot be signalled by number.
                        target.unseen.append((process.pid, process.executable))
                    elif (_as_utc(process.process_started_at) or now) + timedelta(seconds=1) < _as_utc(lease.issued_at):
                        raise BrokerError(
                            "process_stop_unconfirmed", "a process predates this run; no signal sent", status_code=409,
                            details={"server_id": gpu.endpoint_id, "pid": process.pid},
                        )
                    else:
                        target.seen.append(StopTarget(
                            process.pid, process.boot_id, _as_utc(process.process_started_at), process.executable,
                        ))
            if expected_process_keys is not None and observed_keys != set(expected_process_keys):
                raise BrokerError(
                    "process_set_changed", "the processes changed; review this run again. No signal sent",
                    status_code=409,
                )
            if plan.targets:
                lease.pending_return = OperatorReturn(actor_id=actor.id, key=idempotency_key, reason=reason.strip()[:500])
                self._bump_revision(session, now)
            elif not provider:
                return self._commit_release(
                    session, actor, lease, reason=reason, idempotency_key=idempotency_key, stopped_processes=plan.skipped,
                )
            return plan

        prepared = self._write(operation)
        if isinstance(prepared, OperatorReturnPlan) and not prepared.targets:
            # A scheduler owns stopping and releasing the entire allocation, outside the write lock.
            return self.release_lease(
                actor, lease_id, reason=reason, idempotency_key=idempotency_key,
                operator_override=project_id is None, project_id=project_id, expected_epoch=expected_epoch,
                stopped_processes=prepared.skipped,
            )
        return prepared

    def interrupt_operator_returns(self, lease_id: str | None = None) -> None:
        """After a failed request or daemon restart, only new evidence can finish a return."""

        def operation(session: Session) -> None:
            stmt = select(OperatorReturn)
            if lease_id is not None:
                stmt = stmt.where(OperatorReturn.lease_id == lease_id, OperatorReturn.recover_after.is_(None))
            now = utcnow()
            for pending in session.scalars(stmt):
                pending.recover_after = now

        self._write(operation)

    def _finish_operator_return(
        self, session: Session, lease: Lease, pending: OperatorReturn, outcomes: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        actor = ActorContext(id=pending.actor_id, role="operator", project_ids=frozenset())
        return self._commit_release(
            session, actor, lease, reason=pending.reason, idempotency_key=pending.key,
            stopped_processes=outcomes, recovered=outcomes is None,
        )

    def finish_operator_return(self, lease_id: str, outcomes: list[dict[str, Any]]) -> dict[str, Any]:
        def operation(session: Session) -> dict[str, Any]:
            lease = session.get(Lease, lease_id)
            if lease is None or not lease.pending_return or lease.pending_return.recover_after is not None:
                raise BrokerError("lease_return_pending", "return must be confirmed by observation", status_code=409)
            return self._finish_operator_return(session, lease, lease.pending_return, outcomes)

        return self._write(operation)

    def release_lease(
        self,
        actor: ActorContext,
        lease_id: str,
        *,
        reason: str,
        idempotency_key: str | None,
        operator_override: bool = False,
        stopped_processes: list[dict[str, Any]] | None = None,
        project_id: str | None = None,
        expected_epoch: int | None = None,
        require_idle: bool = False,
    ) -> dict[str, Any]:
        def target(session: Session) -> Lease | dict[str, Any]:
            lease = self._release_target(
                session, actor, lease_id, reason=reason, idempotency_key=idempotency_key,
                operator_override=operator_override,
            )
            if isinstance(lease, dict):
                return lease
            self._check_lease_version(lease, project_id, expected_epoch)
            if require_idle:
                now = utcnow()
                self._require_observed_cards(session, self._active_cards(session, lease), now, idle=True)
                for allocation in self._allocations(session, lease.id):
                    if (allocation.provider_id != "builtin" and allocation.state != "released"
                            and not self._allocation_idle(allocation, now)):
                        raise BrokerError(
                            "allocation_not_confirmed_idle", "the provider has not confirmed this allocation idle",
                            status_code=409,
                        )
            return lease

        def plugin_allocation(session: Session) -> dict[str, str] | None:
            lease = target(session)
            return self._plugin_allocation_payload(session, lease) if isinstance(lease, Lease) else None

        # A plugin release runs a subprocess, which must not happen while the
        # single writer lock is held. Doing it first means a failed write leaves
        # a cluster allocation already given back, so the ledger is repaired by
        # the next reconcile rather than by holding the lock.
        allocation = self._read(plugin_allocation)
        if allocation is not None:
            self._release_plugin_allocation_before_write(allocation)

        def operation(session: Session) -> dict[str, Any]:
            lease = target(session)
            if isinstance(lease, dict):
                return lease
            return self._commit_release(
                session, actor, lease, reason=reason, idempotency_key=idempotency_key, stopped_processes=stopped_processes,
            )

        return self._write(operation)

    def _commit_release(
        self, session: Session, actor: ActorContext, lease: Lease, *, reason: str, idempotency_key: str | None,
        stopped_processes: list[dict[str, Any]] | None, recovered: bool = False,
    ) -> dict[str, Any]:
        """Commit the stop audit, lease, resources and replay response together."""

        now = utcnow()
        revision = self._revision(session) if recovered else self._bump_revision(session, now)
        before = self._lease_dict(session, lease)
        lease.pending_return = None
        if stopped_processes:
            self._audit(
                session, actor_id=actor.id, action="lease.processes_stopped", resource_type="lease",
                resource_id=lease.id, now=now, summary={"processes": stopped_processes},
                result="partial" if any(item["result"] == "failed" for item in stopped_processes) else "success",
            )
        lease.state = "RELEASED"
        lease.released_at = now
        lease.release_reason = reason.strip()[:500]
        returned = session.scalars(
            select(LeaseResource).where(
                LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
            )
        ).all()
        for resource in returned:
            resource.active = False
            resource.released_at = now
        if not self._plugin_allocation_payload(session, lease):
            self._sync_direct_allocations(session, lease, [], now)
        after = self._lease_dict(session, lease)
        event = self._audit(
            session,
            actor_id=actor.id,
            action="lease.released",
            resource_type="lease",
            resource_id=lease.id,
            result="success",
            before=before,
            after=after,
            summary={"reason": lease.release_reason, "recovered_after_interruption": recovered},
            now=now,
        )
        result = {
            "event_id": event.id,
            "snapshot_revision": revision,
            "lease": after,
        }
        if recovered:
            result["recovered_after_interruption"] = True
        if stopped_processes is not None:
            result["stopped_processes"] = stopped_processes
        if idempotency_key is not None:
            self._remember_idempotency(
                session,
                actor=actor,
                action="lease.release",
                key=idempotency_key,
                response=result,
                now=now,
            )
        return result

    def _manual_release_verdict(
        self,
        session: Session,
        lease: Lease,
        resources: Iterable[LeaseResource],
        processes_by_gpu: Mapping[str, list[ProcessObservation]],
        now: datetime,
        *,
        endpoint_unreachable: bool,
    ) -> dict[str, Any]:
        """Answer, in one place, whether a person may clear this lease by hand.

        Three paths return a card: the owner's own ``release_lease``, the
        two-phase idle reclaim, and this one -- and this one used to be the
        loosest of the three while being the only one a human could fire. It
        asked for a single fresh, complete, process-free observation, and a
        staged job between two batches of shards runs no CUDA process for
        minutes at a time. That is how an eight-card claim that was still
        working got cleared, and ServerPilot's own keepalive took the cards
        eight seconds later.

        So the criterion is now the one the idle reclaim already uses: the
        holder's liveness age -- how long since a process was last observed on
        this lease's own cards or its holder was last heard from -- must have
        reached ``idle_lease_alert_seconds``. "No process right now" stays a
        necessary condition, never a sufficient one.

        Two exemptions, both of them the same kind of statement rather than a
        second policy, and neither of them touches the "no process on this
        card" proof:

        * A keepalive lease is ServerPilot's own placeholder on an idle card.
          The person clicking is this instance's operator, which is to say the
          holder itself, so waiting for that holder to go quiet is waiting for
          nobody. It skips the liveness window and nothing else: a keepalive
          worker that is still observed running is still a running process,
          and clearing the lease that owns it would leave most of the card's
          VRAM held by a worker no lease points at any more.
        * An endpoint that has stopped answering carries the waiver this path
          already documents for the observation proof. A machine that is gone
          can neither show its cards empty nor let its holder say it is still
          there, and the row keeps nobody off a card ServerPilot cannot reach.

        Collection freshness is deliberately not part of this answer: the REST
        layer collects the endpoint at click time, so it is proved by the
        release itself and reported through that call's own errors. A
        projection cannot forecast a collection that has not happened yet.

        ``blocked_reason`` is the error code the release would raise, so a
        greyed out button and a 409 say the same word.
        """

        active = [resource for resource in resources if resource.active]
        if lease.kind not in {"workload", "keepalive"} or lease.state not in ACTIVE_LEASE_STATES:
            return {
                "allowed": False,
                "blocked_reason": "empty_workload_lease_required",
                "message": "only a workload or keepalive lease that still holds GPUs can be cleared here",
                "details": {"lease_kind": lease.kind, "lease_state": lease.state},
            }
        if lease.pending_return:
            return {"allowed": False, "blocked_reason": "lease_return_pending",
                    "message": "the operator is returning this task; wait for confirmation", "details": {}}
        if self._held_for_queue(lease):
            # A server's queue may start a job on these at any moment, even
            # while this Mac cannot see it; cancelling the job is the way.
            return {
                "allowed": False,
                "blocked_reason": "held_by_queue",
                "message": "these cards belong to a queued job; cancel the job to return them",
                "details": {},
            }
        allocated = [item for item in self._allocations(session, lease.id) if item.release_granularity == "allocation"]
        if allocated:
            for item in allocated:
                idle = self._allocation_idle(item, now)
                if not idle:
                    return {"allowed": False, "blocked_reason": "allocation_not_confirmed_idle",
                            "message": "the whole allocation is not yet confirmed idle", "details": {}}
            lost_for = (now - (_as_utc(lease.last_heartbeat_at) or now)).total_seconds()
            idle_for = min((now - (_as_utc(item.idle_since) or now)).total_seconds() for item in allocated)
            allowed = min(lost_for, idle_for) >= self.inventory.idle_lease_alert_seconds
            return {"allowed": allowed, "blocked_reason": None if allowed else "lease_recently_live",
                    "message": "the whole allocation can be returned" if allowed else "the task still has a heartbeat or has not been idle long enough", "details": {}}
        if not active:
            return {
                "allowed": False,
                "blocked_reason": "lease_has_no_resources",
                "message": "this lease no longer holds any GPU",
                "details": {},
            }
        for resource in [] if endpoint_unreachable else active:
            processes = processes_by_gpu.get(resource.gpu_id) or []
            if processes:
                return {
                    "allowed": False,
                    "blocked_reason": "conflict_process_present",
                    "message": "a process still runs on this GPU, so it cannot be released",
                    "details": {"gpu_id": resource.gpu_id, "process_count": len(processes)},
                }
        if lease.kind == "keepalive" or endpoint_unreachable:
            return {"allowed": True, "blocked_reason": None, "message": None, "details": {}}
        alert_after = self.inventory.idle_lease_alert_seconds
        age = self._lease_liveness_age_seconds(session, lease, active, now)
        if age < alert_after:
            return {
                "allowed": False,
                "blocked_reason": "lease_holder_recently_alive",
                "message": (
                    f"the holder was active {int(age // 60)} minutes ago (a process or heartbeat). "
                    "Staged tasks run no process between batches, so it takes "
                    f"{alert_after // 60} minutes with neither before this lease can be cleared. "
                    "Retry later, or ask the holder to release it."
                ),
                "details": {
                    "liveness_age_seconds": round(age, 1),
                    "required_seconds": alert_after,
                    "retry_after_seconds": max(1, int(alert_after - age)),
                },
            }
        return {"allowed": True, "blocked_reason": None, "message": None, "details": {}}

    def release_empty_conflicted_lease(
        self,
        actor: ActorContext,
        endpoint_id: str,
        lease_id: str,
        *,
        observation_not_before: datetime,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Let an operator clear a lease whose holder is provably finished.

        Two things have to hold, and this method owns only the first of them.

        It proves the *machine's* side: the REST layer has just collected the
        endpoint, and every GPU the lease still owns appears in that one
        complete, fresh observation. GPU utilization is never proof of
        emptiness, and a later probe that refreshed the host but not a card is
        not an observation of that card. This proof is waived when the endpoint
        has stopped answering altogether -- demanding evidence from a machine
        that is gone is what wedges the cards, and the release then records
        that the server was unreachable rather than claiming its GPUs were seen
        empty.

        The *holder's* side is not this method's to decide, and it never was
        the endpoint's observation to give: ``_manual_release_verdict`` answers
        it, the same answer the snapshot publishes as ``manual_release`` so the
        App offers this action exactly when it would be accepted. This method
        raises whatever that verdict refuses.

        What is left is genuinely a recovery path -- a lease whose holder has
        gone quiet for the alert window, ServerPilot's own keepalive hold, or a
        server that no longer answers -- which is what this docstring used to
        claim while the code would also clear a claim that was still working.
        """

        self._require_role(actor, MUTATING_ROLES)
        barrier = ensure_utc(observation_not_before)

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session,
                actor=actor,
                action="lease.empty.release",
                key=idempotency_key,
            )
            if existing is not None:
                return existing
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            lease = session.get(Lease, lease_id)
            if lease is None:
                raise BrokerError("lease_not_found", "no such lease", status_code=404)
            # Which leases may be cleared here is `_manual_release_verdict`'s
            # single answer, applied below once the machine's own proof is in.
            # Repeating the state and resource tests here is how this path came
            # to disagree with the one the App was reading.
            held = session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease.id,
                    LeaseResource.active.is_(True),
                )
            ).all()
            # A lease may span servers. Clearing one settles that server's
            # cards and leaves the rest of the lease working.
            resources = [
                resource
                for resource in held
                if session.get(GPUDevice, resource.gpu_id).endpoint_id == endpoint_id
            ]
            if held and not resources:
                raise BrokerError(
                    "lease_endpoint_mismatch",
                    "the lease holds nothing on this server",
                    status_code=409,
                )
            gpu_ids = {resource.gpu_id for resource in resources}
            gpus = [session.get(GPUDevice, gpu_id) for gpu_id in gpu_ids]

            now = utcnow()
            unreachable = self._endpoint_is_unreachable(session, endpoint_id, now)
            if unreachable and actor.session_id is not None:
                # A person may settle the ledger for a machine that is gone; an
                # agent clears a task only on proof that its cards are empty,
                # and a machine that does not answer gives none.
                raise BrokerError(
                    "conflict_observation_stale",
                    "the server is unreachable, so its cards cannot be shown empty; a person must handle this in the ServerPilot App",
                    status_code=409,
                    details={"endpoint_unreachable": True},
                )
            cutoff = now - timedelta(seconds=self.collector.stale_after_seconds)
            host = session.get(EndpointTelemetryCurrent, (endpoint_id, "self"))
            provider_state = session.scalar(
                select(ProviderState).where(
                    ProviderState.provider == "raw-ssh",
                    ProviderState.endpoint_id == endpoint_id,
                )
            )
            host_collected_at = _as_utc(host.collected_at) if host is not None else None
            host_observed_at = _as_utc(host.observed_at) if host is not None else None
            last_success_at = (
                _as_utc(provider_state.last_success_at) if provider_state is not None else None
            )
            if not unreachable and (
                host_collected_at is None
                or host_collected_at < barrier
                or host_collected_at < cutoff
                or provider_state is None
                or last_success_at is None
                or last_success_at < barrier
            ):
                raise BrokerError(
                    "conflict_observation_stale",
                    "releasing idle cards needs a complete, fresh server observation",
                    status_code=409,
                )

            for gpu in [] if unreachable else gpus:
                assert gpu is not None
                telemetry = session.get(TelemetryCurrent, gpu.id)
                telemetry_collected_at = (
                    _as_utc(telemetry.collected_at) if telemetry is not None else None
                )
                observed_at = _as_utc(telemetry.observed_at) if telemetry is not None else None
                if not gpu.present:
                    # A vanished GPU cannot still be running this endpoint's
                    # processes. Host freshness above already required a
                    # complete observation.
                    continue
                if (
                    telemetry_collected_at is None
                    or telemetry_collected_at < barrier
                    or observed_at is None
                    or observed_at < cutoff
                    # This card's reading must belong to the same snapshot as
                    # the host's, the way `_validate_keepalive_observation`
                    # requires.  A later probe that refreshed the host but not
                    # this GPU is not an observation of this GPU.
                    or observed_at != host_observed_at
                ):
                    raise BrokerError(
                        "conflict_observation_incomplete",
                        "the latest observation did not fully cover this GPU, so it stays held",
                        status_code=409,
                        details={"gpu_id": gpu.id},
                    )

            # The machine's proof is in; the holder's side is one answer, and
            # the same one the snapshot published as `manual_release`.
            verdict = self._manual_release_verdict(
                session,
                lease,
                resources,
                {gpu_id: self._current_processes(session, gpu_id, now) for gpu_id in gpu_ids},
                now,
                endpoint_unreachable=unreachable,
            )
            if not verdict["allowed"]:
                raise BrokerError(
                    verdict["blocked_reason"],
                    verdict["message"],
                    status_code=409,
                    details=verdict["details"],
                )

            revision = self._bump_revision(session, now)
            before = self._lease_dict(session, lease)
            reason = (
                "server unreachable; operator settled the ledger"
                if unreachable
                else "empty fresh observation cleared endpoint ownership"
            )
            self._settle_cards(lease, resources, reason=reason, released_by=actor.id, now=now)
            if len(resources) == len(held):
                lease.state = "RELEASED"
                lease.released_at = now
                lease.release_reason = reason
            event = self._audit(
                session,
                actor_id=actor.id,
                action="lease.empty_cleared",
                resource_type="lease",
                resource_id=lease.id,
                result="success",
                before=before,
                after=self._lease_dict(session, lease),
                summary={
                    "source": "endpoint_operator" if actor.session_id is None else "agent",
                    "agent_project": actor.session_project,
                    "endpoint_id": endpoint_id,
                    "endpoint_unreachable": unreachable,
                    "lease_kind": lease.kind,
                },
                now=now,
            )
            result = {
                "event_id": event.id,
                "snapshot_revision": revision,
                "released": True,
                "lease": self._lease_dict(session, lease),
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="lease.empty.release",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    def _normalize_legacy_workload_conflicts(
        self,
        session: Session,
        now: datetime,
        *,
        actor_id: str,
    ) -> int:
        """Retire persisted workload PID-attribution conflicts safely.

        ``CONFLICT`` was previously created only when a workload's sampled
        process identity diverged. Workload assignments are now durable
        task-to-GPU records, so normalize those legacy rows at startup as well
        as during reconciliation. Keepalive conflicts deliberately stay out
        of this repair path because their sealed-worker identity remains an
        active controller safety check.
        """

        leases = session.scalars(
            select(Lease).where(
                Lease.kind == "workload",
                Lease.state == "CONFLICT",
            )
        ).all()
        for lease in leases:
            before = self._lease_dict(session, lease)
            lease.state = "ACTIVE"
            # Normalising a legacy state observed nothing about the holder.
            # `_lease_liveness_age_seconds` reads `last_heartbeat_at` as
            # first-hand evidence that somebody is still there, and the control
            # plane must never write that on its own behalf.
            self._audit(
                session,
                actor_id=actor_id,
                action="lease.conflict_resolved",
                resource_type="lease",
                resource_id=lease.id,
                result="success",
                before=before,
                after=self._lease_dict(session, lease),
                summary={"source": "retired_process_attribution_policy"},
                now=now,
            )
        return len(leases)

    def _lease_liveness_age_seconds(
        self,
        session: Session,
        lease: Lease,
        resources: Iterable[LeaseResource],
        now: datetime,
    ) -> float:
        """Return how long ago this lease's holder was last evidenced to be alive.

        Two facts count as that evidence and nothing else does:

        * the newest process sighting on a GPU the lease still holds, read
          whatever that row's ``active`` flag now says.  A row goes inactive
          once the endpoint has stopped showing it, which is an absence of
          samples, not the moment the work ended.
        * ``lease.last_heartbeat_at``, which the holder itself moved by asking
          the control plane about its own hold.

        This is the only definition of holder liveness in the control plane.
        Every question of the form "is whoever took these GPUs still there" is
        answered from here, so that the manual return path, the automatic one
        and what a person is shown cannot drift apart.  It is total: a lease
        always carries a heartbeat stamp from the moment it was issued, so a
        claim nothing has been observed on reads as its own age.
        """

        last_seen = _as_utc(lease.last_heartbeat_at) or now
        gpu_ids = [resource.gpu_id for resource in resources]
        if gpu_ids:
            observed = _as_utc(
                session.scalar(
                    select(func.max(ProcessObservation.last_seen_at)).where(
                        ProcessObservation.gpu_id.in_(gpu_ids)
                    )
                )
            )
            if observed is not None and observed > last_seen:
                last_seen = observed
        return (now - last_seen).total_seconds()

    def _card_idleness(
        self,
        session: Session,
        resource: LeaseResource,
        now: datetime,
    ) -> bool | None:
        """Whether this one GPU is observed to run nothing; None when nobody can see it."""

        if self._current_processes(session, resource.gpu_id, now):
            return False
        return True if self._resources_have_fresh_telemetry(session, [resource], now) else None

    def _idle_anchor(self, row: LeaseResource | ResourceAllocation, now: datetime) -> datetime | None:
        """When a streak effectively began, leaving out a stretch nobody could see."""

        since = _as_utc(row.idle_since)
        if since is None:
            return None
        gap = now - (_as_utc(row.idle_checked_at) or now)
        return since + gap if gap.total_seconds() > self.collector.stale_after_seconds else since

    def _advance_idle_clock(
        self, row: LeaseResource | ResourceAllocation, idle: bool | None, now: datetime
    ) -> None:
        """Move a streak on from one look at the card.

        The clock is wall time, but only observed time may count. Nothing runs
        while the Mac sleeps, not even a failure to record, so the gap has to be
        noticed here, on the next look.
        """

        checked = _as_utc(row.idle_checked_at)
        long_outage = (
            checked is not None and (now - checked).total_seconds() >= IDLE_OUTAGE_RESET_SECONDS
        )
        if idle is False or (idle is None and long_outage):
            row.idle_since = None
            row.idle_checked_at = None
        elif idle:
            row.idle_since = now if long_outage else self._idle_anchor(row, now) or now
            row.idle_checked_at = now

    @staticmethod
    def _gpu_uuid(session: Session, gpu_id: str) -> str:
        """The name a card goes by outside: its UUID, the identity boundary."""

        return session.get(GPUDevice, gpu_id).gpu_uuid

    @staticmethod
    def _endpoint_enforces_keepalive_idle_reclaim(endpoint: Endpoint | None) -> bool:
        """Whether idle workload cards on this server must be reclaimed strictly.

        On a server with keepalive enabled, claiming a card stops ServerPilot's
        own occupancy worker. Leaving that card idle exposes the host to 0% load
        and forced shutdown, so idle cards here have a short hard reclaim window
        and cannot be postponed by heartbeats or keep_idle.
        """

        return endpoint is not None and endpoint.keepalive_policy == "idle_keepalive"

    def _keepalive_enforced_endpoints(
        self, session: Session, resources: Iterable[LeaseResource]
    ) -> set[str]:
        """Servers among these cards whose keepalive policy forbids holding idle cards."""

        endpoint_ids = {session.get(GPUDevice, resource.gpu_id).endpoint_id for resource in resources}
        return {
            endpoint_id
            for endpoint_id in endpoint_ids
            if self._endpoint_enforces_keepalive_idle_reclaim(session.get(Endpoint, endpoint_id))
        }

    def lease_keepalive_idle_reclaim_seconds(self, lease_id: str) -> int | None:
        """Hard idle reclaim window when this lease holds cards on a keepalive server."""

        def operation(session: Session) -> int | None:
            cards = session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease_id, LeaseResource.active.is_(True)
                )
            ).all()
            if not cards or not self._keepalive_enforced_endpoints(session, cards):
                return None
            return min(
                self.inventory.keepalive_idle_reclaim_seconds,
                self.inventory.idle_card_reclaim_seconds,
                self.inventory.idle_lease_reclaim_seconds,
            )

        return self._read(operation)

    def _keep_idle_cards(
        self, session: Session, lease: Lease, actor: ActorContext, now: datetime
    ) -> list[dict[str, Any]]:
        """Extend each idle card one window past now, up to the limit.

        Cards on keepalive-enabled servers have zero extension windows: keeping
        them idle stops ServerPilot's own hold and exposes the host to low-load
        shutdown.
        """

        window = self.inventory.idle_card_reclaim_seconds
        held = session.scalars(
            select(LeaseResource).where(
                LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
            )
        ).all()
        working_endpoints = self._working_endpoints(session, held, now)
        keepalive_endpoints = self._keepalive_enforced_endpoints(session, held)
        cards = [card for card in held if card.idle_since is not None]
        kept: list[dict[str, Any]] = []
        changed: list[str] = []
        for card in cards:
            idle_since = self._idle_anchor(card, now) or now
            endpoint_id = session.get(GPUDevice, card.gpu_id).endpoint_id
            keepalive_enabled = endpoint_id in keepalive_endpoints
            working = endpoint_id in working_endpoints
            if keepalive_enabled:
                card.keep_idle_windows = 0
                windows_left = 0
            else:
                elapsed = int((now - idle_since).total_seconds())
                windows = min(MAX_KEEP_IDLE_WINDOWS, elapsed // window + 2)
                if windows > card.keep_idle_windows:
                    card.keep_idle_windows = windows
                    changed.append(card.gpu_id)
                windows_left = MAX_KEEP_IDLE_WINDOWS - card.keep_idle_windows
            kept.append({
                "gpu_id": self._gpu_uuid(session, card.gpu_id),
                "reclaim_at": _iso(idle_since + timedelta(seconds=self._card_reclaim_after_seconds(
                    card,
                    working=working,
                    keepalive_enabled=keepalive_enabled,
                ))),
                "windows_left": windows_left,
            })
        if changed:
            self._audit(
                session,
                actor_id=actor.id,
                action="lease.keep_idle",
                resource_type="lease",
                resource_id=lease.id,
                result="success",
                summary={"gpu_ids": changed},
                now=now,
            )
        return kept

    def _card_reclaim_after_seconds(
        self, resource: LeaseResource, *, working: bool, keepalive_enabled: bool = False
    ) -> int:
        """Idle time after which this card goes, counting windows its holder kept.

        ``working`` says a card on the same server is in use. Then this card is
        one the job has stopped needing, not a pause in the job, and it goes
        sooner, whether or not the holder is still checking in.

        ``keepalive_enabled`` says this server runs idle keepalive. Then holding
        a card idle suppresses keepalive and exposes the host to low-utilization
        shutdown, so the card is reclaimed after ``keepalive_idle_reclaim_seconds``
        (never longer than the ordinary base) and ignores ``keep_idle_windows``.
        """

        base = (
            self.inventory.idle_card_reclaim_seconds
            if working
            else self.inventory.idle_lease_reclaim_seconds
        )
        if keepalive_enabled:
            return min(base, self.inventory.keepalive_idle_reclaim_seconds)
        return base * max(1, resource.keep_idle_windows)

    def _working_endpoints(
        self, session: Session, resources: Iterable[LeaseResource], now: datetime
    ) -> set[str]:
        """Servers on which any of these cards is running something."""

        return {
            session.get(GPUDevice, resource.gpu_id).endpoint_id
            for resource in resources
            if self._current_processes(session, resource.gpu_id, now)
        }

    @staticmethod
    def _settle_cards(
        lease: Lease,
        resources: Iterable[LeaseResource],
        *,
        reason: str,
        released_by: str,
        now: datetime,
    ) -> None:
        """Take cards off a lease, recording why, so the holder can be told."""

        for resource in resources:
            resource.active = False
            resource.released_at = now
            resource.release_reason = reason[:500]
            resource.released_by = released_by
            resource.idle_since = None
            resource.keep_idle_windows = 0
        lease.resource_epoch += 1

    def _reconcile_idle_lease(
        self,
        session: Session,
        lease: Lease,
        resources: list[LeaseResource],
        now: datetime,
        *,
        actor_id: str,
    ) -> None:
        """Track and reclaim the GPUs of a claim that holds them but runs nothing.

        A routine claim never expires, so nothing else ever returns its GPUs
        when the agent forgets to release or its process dies.  This is the
        two-phase evidence-based path: warn once the idle window is long enough
        to be worth a human's attention, reclaim once it is long enough to be
        certain, and only ever act on *observed* idleness.

        Idleness is tracked per GPU, so a claim that keeps eight cards and uses
        one returns the other seven instead of counting as busy as a whole.  The
        clock of a GPU is reset whenever a process appears on it or it goes
        unseen for ``IDLE_OUTAGE_RESET_SECONDS``, so each streak is an observed
        window and an outage can never accumulate into a reclaim.  A shorter
        blip only pauses the clock: it could not have hidden a job, and on a
        flaky link a reset would mean a forgotten claim is never returned.

        A claim running nothing *anywhere* is a different case from a claim
        running something on one card and nothing on another.  The second is a
        card this claim is not using, and returning it is the point of the
        per-GPU streaks: one running process cannot hold seven idle cards.
        The first is what a staged job looks like between two batches of
        shards, and there the only evidence left is
        ``_lease_liveness_age_seconds`` -- whether the holder was heard from,
        by a sighting on its own cards or by asking about its own hold.  While
        it was, none of its cards are taken, because taking them walks back
        into p8908: the cards leave the claim, the cooldown lapses, and
        keepalive puts most of their VRAM under a job that is about to use them
        again.  The gate covers every card, not just the last one -- streaks
        desynchronise whenever a card's telemetry blips or a phase used a
        subset of the claim, and a gate that only fires when *all* cards happen
        to mature together would miss exactly those.  Idle cards still show
        as held_idle while the holder is alive, so a person can see a claim
        sitting on cards it does not use and end it deliberately.

        This gate replaces the declared-duration exemption, which a routine
        claim could never reach: that path clears ``expires_at`` by
        construction, so the exemption covered every lease except the ones
        that needed it.  A lease that did declare a duration is now reclaimed
        on the same terms as any other, which is a real change for the CLI and
        App paths that used to be exempt outright.
        """

        if not resources:
            return

        reclaim_after = self.inventory.idle_lease_reclaim_seconds
        # Asked per server, because a lease may span several. A card idle next
        # to a working card on its own server is a card this claim is not
        # using. A server with nothing running is the shape of a staged job
        # between batches, or one still being prepared, and then the only
        # evidence left is whether the holder was heard from -- a process on
        # some other server says nothing about this one.
        #
        # Servers with keepalive enabled opt out of heartbeat protection: while
        # a workload lease holds a card idle, ServerPilot's keepalive is stopped
        # and the card sits at 0% load, so heartbeats must not hold idle cards.
        by_endpoint: dict[str, list[LeaseResource]] = defaultdict(list)
        for resource in resources:
            by_endpoint[session.get(GPUDevice, resource.gpu_id).endpoint_id].append(resource)
        keepalive_endpoints = self._keepalive_enforced_endpoints(session, resources)
        working_endpoints = self._working_endpoints(session, resources, now)
        protected_endpoints = {
            endpoint_id
            for endpoint_id, cards in by_endpoint.items()
            if endpoint_id not in working_endpoints
            and endpoint_id not in keepalive_endpoints
            and self._lease_liveness_age_seconds(session, lease, cards, now) < reclaim_after
        }
        endpoint_of = {
            resource.id: endpoint_id
            for endpoint_id, cards in by_endpoint.items()
            for resource in cards
        }
        reclaimed: list[LeaseResource] = []
        for resource in resources:
            idle = self._card_idleness(session, resource, now)
            self._advance_idle_clock(resource, idle, now)
            anchor = self._idle_anchor(resource, now)
            if anchor is None:
                resource.keep_idle_windows = 0
                continue
            if idle is None:
                # Nothing is known right now: not a recovery, and not grounds to act.
                continue
            endpoint_id = endpoint_of[resource.id]
            keepalive_enabled = endpoint_id in keepalive_endpoints
            working = endpoint_id in working_endpoints
            idle_seconds = (now - anchor).total_seconds()
            if (
                idle_seconds >= self._card_reclaim_after_seconds(
                    resource, working=working, keepalive_enabled=keepalive_enabled
                )
                and endpoint_id not in protected_endpoints
            ):
                reclaimed.append(resource)

        remaining = [resource for resource in resources if resource not in reclaimed]
        # The lease-level streak stays defined as "every GPU idle", which keeps
        # the whole-claim reclaim below reading the same way it always has.
        idle_starts = [_as_utc(resource.idle_since) for resource in resources]
        lease.idle_since = min(idle_starts) if all(idle_starts) else None

        if not reclaimed:
            return

        before = self._lease_dict(session, lease)
        self._settle_cards(
            lease,
            reclaimed,
            reason="idle without observed process",
            released_by=actor_id,
            now=now,
        )
        if remaining:
            # Part of the claim is still doing real work, so the lease lives on
            # with a smaller resource set.
            action = "lease.idle_gpu_reclaimed"
        else:
            action = "lease.idle_reclaimed"
            lease.state = "EXPIRED_EMPTY"
            lease.released_at = now
            lease.release_reason = "idle without observed process"
            lease.idle_since = None
        self._sync_direct_allocations(session, lease, [session.get(GPUDevice, item.gpu_id) for item in remaining], now)
        self._audit(
            session,
            actor_id=actor_id,
            action=action,
            resource_type="lease",
            resource_id=lease.id,
            result="success",
            before=before,
            after=self._lease_dict(session, lease),
            summary={
                "reason": "idle without observed process",
                "reclaimed_gpu_count": len(reclaimed),
                "remaining_gpu_count": len(remaining),
            },
            now=now,
        )

    def _remember_plugin_release(
        self,
        session: Session,
        lease: Lease,
        releases: list[dict[str, str]],
    ) -> None:
        payload = self._plugin_allocation_payload(session, lease)
        if payload is not None:
            releases.append(payload)

    def _return_confirmed_idle(
        self, session: Session, pending: OperatorReturn, now: datetime,
    ) -> bool:
        """Never infer success from silence or from a probe predating the interruption."""

        since = _as_utc(pending.recover_after)
        if since is None:
            return False  # The original request may still be sending signals.
        cards = session.scalars(select(GPUDevice).join(LeaseResource).where(
            LeaseResource.lease_id == pending.lease_id, LeaseResource.active.is_(True),
        )).all()
        cutoff = max(since, now - timedelta(seconds=self.collector.stale_after_seconds))
        for card in cards:
            if not card.present or self._current_processes(session, card.id, now):
                return False
            node = session.get(NodeObservationState, (card.endpoint_id, card.node_id))
            telemetry = session.get(TelemetryCurrent, card.id)
            observed = _as_utc(telemetry.observed_at) if telemetry else None
            if (not node or node.error_code or not observed or observed < cutoff
                    or observed != _as_utc(node.last_success_at)
                    or _as_utc(telemetry.collected_at) != _as_utc(node.last_attempt_at)):
                return False
        for endpoint_id in {card.endpoint_id for card in cards}:
            latest = self._endpoint_freshness(session, endpoint_id, now)
            if latest.error_code or not latest.observed_at or latest.observed_at < cutoff:
                return False
        return bool(cards)

    def _reconcile_leases(
        self, session: Session, now: datetime, *, actor_id: str
    ) -> list[dict[str, str]]:
        """Reconcile expiry and legacy attribution state; never kill/restart anything."""

        self._normalize_legacy_workload_conflicts(session, now, actor_id=actor_id)
        leases = session.scalars(select(Lease).where(Lease.state.in_(ACTIVE_LEASE_STATES))).all()
        plugin_releases: list[dict[str, str]] = []
        for lease in leases:
            if lease.pending_return:
                if self._return_confirmed_idle(session, lease.pending_return, now):
                    self._finish_operator_return(session, lease, lease.pending_return, None)
                continue
            if lease.kind == "keepalive":
                # Keepalive is durable controller ownership, not a timed user
                # workload. Current worker liveness is projected separately as
                # ON/OFF/ERROR and the endpoint policy drives reconciliation.
                lease.expires_at = None
                continue
            if self._held_for_queue(lease):
                # A server's queue starts its jobs on these and takes them back
                # when they exit. A job still loading data is not idle.
                continue
            allocation = session.scalar(select(ResourceAllocation).where(
                ResourceAllocation.lease_id == lease.id, ResourceAllocation.release_granularity == "allocation",
            ))
            if allocation is not None:
                if allocation.state == "release_pending":
                    continue
                idle = self._allocation_idle(allocation, now)
                self._advance_idle_clock(allocation, idle, now)
                if not idle:
                    continue
                duration = (now - (_as_utc(allocation.idle_since) or now)).total_seconds()
                alive = (now - (_as_utc(lease.last_heartbeat_at) or now)).total_seconds()
                if (duration >= self.inventory.idle_lease_reclaim_seconds
                        and alive >= self.inventory.idle_lease_reclaim_seconds):
                    allocation.state = "release_pending"
                    self._remember_plugin_release(session, lease, plugin_releases)
                continue
            resources = session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True)
                )
            ).all()
            processes = [
                process
                for resource in resources
                for process in self._current_processes(session, resource.gpu_id, now)
            ]
            if lease.state in {"HELD", "ACTIVE"}:
                self._reconcile_idle_lease(session, lease, resources, now, actor_id=actor_id)
                if lease.state == "EXPIRED_EMPTY":
                    self._remember_plugin_release(session, lease, plugin_releases)
                    continue
            expires_at = _as_utc(lease.expires_at)
            if lease.state in {"HELD", "ACTIVE"} and expires_at is not None and expires_at <= now:
                before = self._lease_dict(session, lease)
                if processes:
                    lease.state = "ORPHANED_BUSY"
                else:
                    lease.state = "EXPIRED_EMPTY"
                    lease.released_at = now
                    lease.release_reason = "expired without observed process"
                    for resource in resources:
                        resource.active = False
                        resource.released_at = now
                    self._remember_plugin_release(session, lease, plugin_releases)
                self._audit(
                    session,
                    actor_id=actor_id,
                    action="lease.expiry_reconciled",
                    resource_type="lease",
                    resource_id=lease.id,
                    result="success",
                    before=before,
                    after=self._lease_dict(session, lease),
                    summary={"reason": lease.release_reason},
                    now=now,
                )
        return plugin_releases

    def endpoint_for_verification(
        self, actor: ActorContext, endpoint_id: str, *, trust: EndpointTrust | None = None,
    ) -> dict[str, Any]:
        def operation(session: Session) -> dict[str, Any]:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            data = self._project_endpoint(session, endpoint)
            if trust is not None:
                if (endpoint.observation_profile != "linux" or trust.host != normalize_host(endpoint.host)
                        or endpoint.port != trust.port):
                    raise BrokerError("host_key_changed", "verify the current SSH address again", status_code=409)
                try:
                    self.host_trust.check(data, trust.confirmation, trust.fingerprint)
                except HostKeyError as exc:
                    raise BrokerError(exc.code, str(exc), status_code=409) from exc
            return data

        return self._read(operation)

    def pending_host_key(self, actor: ActorContext, endpoint_id: str) -> dict[str, Any]:
        endpoint = self.endpoint_for_verification(actor, endpoint_id)
        challenge = None
        if (endpoint["observation_profile"] == "linux"
                and self.endpoint_reachability(endpoint_id)["error_code"] == "host_key_rejected"):
            challenge = self.host_trust.pending(endpoint)
        return {"version": endpoint["version"], "host_key": challenge}

    def endpoint_report(
        self, actor: ActorContext, previous: dict[str, Any],
    ) -> dict[str, Any]:
        """Only report schedulability when a current collection supports it."""
        endpoint_id = previous["id"]
        endpoint = self.endpoint_for_verification(actor, endpoint_id)
        if endpoint["created_at"] != previous["created_at"] or endpoint["version"] != previous["version"]:
            raise BrokerError(
                "state_changed", "the server changed during verification; check its current details",
                status_code=409,
            )
        observation = self.endpoint_reachability(endpoint_id)
        verified = observation["fresh"] and not observation["error_code"]
        available = None
        if verified:
            data = self.snapshot(actor, endpoint_id=endpoint_id, job_scope="none")["data"]
            available = data["endpoints"][0].get("largest_allocatable_block")
        return {
            "endpoint": endpoint, "registered": True,
            "observation": {**observation, "verified": verified, "available_gpu_count": available},
        }

    def trust_endpoint(
        self, actor: ActorContext, endpoint_id: str, trust: EndpointTrust, key: HostKey,
    ) -> dict[str, Any]:
        """Bind the human decision to the fresh scan and current endpoint incarnation."""
        def operation(session: Session) -> dict[str, Any]:
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            payload = self._project_endpoint(session, endpoint)
            if (endpoint.observation_profile != "linux" or normalize_host(endpoint.host) != trust.host
                    or endpoint.port != trust.port or key.fingerprint != trust.fingerprint):
                raise BrokerError("host_key_changed", "verify the current SSH fingerprint again", status_code=409)
            try:
                changed = self.host_trust.accept(payload, trust.confirmation, key)
            except HostKeyError as exc:
                raise BrokerError(exc.code, str(exc), status_code=409) from exc
            except OSError as exc:
                raise BrokerError("host_key_write_failed", "could not update known_hosts", status_code=409) from exc
            if changed:
                now = utcnow()
                self._bump_revision(session, now)
                self._audit(
                    session, actor_id=actor.id, action="endpoint.trusted", resource_type="endpoint",
                    resource_id=endpoint_id, result="success", now=now,
                    summary={"host": trust.host, "port": trust.port, "fingerprint": key.fingerprint},
                )
            return {"changed": changed, "endpoint": payload}

        return self._write(operation)

    @staticmethod
    def _reject_assigned_job(session: Session, endpoint_id: str) -> None:
        """Moving or deleting a server cannot redirect an accepted command."""
        assigned = session.scalar(select(Job.id).where(
            Job.ended_at.is_(None),
            or_(Job.endpoint_id == endpoint_id, Job.pinned_endpoint_id == endpoint_id,
                Job.moving_to == endpoint_id),
        ).limit(1))
        if assigned is not None:
            raise BrokerError(
                "endpoint_has_active_jobs", "this server has unfinished queue work; resolve it first",
                status_code=409, details={"job_id": assigned},
            )

    def create_endpoint(
        self, actor: ActorContext, endpoint_data: EndpointCreate, *, idempotency_key: str
    ) -> dict[str, Any]:
        """Create one active endpoint; identity is never updated in place."""

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session, actor=actor, action="endpoint.create", key=idempotency_key
            )
            if existing is not None:
                return existing
            if endpoint_data.owner_project_id == SYSTEM_PROJECT_ID:
                raise BrokerError(
                    "reserved_project_id",
                    "the ServerPilot internal project cannot own an endpoint",
                    status_code=422,
                )
            group = None
            if endpoint_data.server_group_id is not None:
                group = session.get(ServerGroup, endpoint_data.server_group_id)
                if group is None:
                    raise BrokerError(
                        "server_group_not_found",
                        "server group does not exist",
                        status_code=404,
                    )
                self._check_version(group, endpoint_data.group_version)
            stored_override = endpoint_data.stored_workspace_override()
            self._require_effective_workspace(
                override=stored_override,
                group=group,
            )
            now = utcnow()
            # An alias or an automatically generated slug is not a second
            # machine. Compare the actual connection, including its port.
            for prior in session.scalars(select(Endpoint).where(Endpoint.port == endpoint_data.port)):
                try:
                    host = normalize_host(prior.host)
                except ValueError:
                    continue
                if host != endpoint_data.host:
                    continue
                payload = self._project_endpoint(session, prior)
                fields = {"ssh_user", "server_group_id", "observation_profile"} | (
                    endpoint_data.model_fields_set & {
                        "ssh_alias", "expected_gpu_count", "expected_gpu_total_vram_mib",
                        "owner_project_id", "keepalive_policy", "keepalive_adapter_id",
                    }
                )
                differences = sorted(
                    field for field in fields if getattr(prior, field) != getattr(endpoint_data, field)
                )
                if prior.workspace_path != stored_override:
                    differences.append("workspace_path_override")
                if endpoint_data.guide:
                    current = directory.guide_detail(prior)["guide"]
                    if any(current.get(k) != v for k, v in endpoint_data.guide.items()):
                        differences.append("guide")
                if differences:
                    raise BrokerError(
                        "endpoint_address_exists", "the registered SSH address has different settings",
                        status_code=409, details={"endpoint": payload, "fields": differences},
                    )
                result = {
                    "event_id": None, "snapshot_revision": self._revision(session),
                    "endpoint": payload, "changed": False,
                }
                self._remember_idempotency(
                    session, actor=actor, action="endpoint.create", key=idempotency_key,
                    response=result, now=now,
                )
                return result
            if session.get(Endpoint, endpoint_data.id) is not None:
                raise BrokerError("endpoint_exists", "endpoint id already exists", status_code=409)
            revision = self._bump_revision(session, now)
            endpoint = Endpoint(
                id=endpoint_data.id,
                host=endpoint_data.host,
                port=endpoint_data.port,
                ssh_user=endpoint_data.ssh_user,
                ssh_alias=endpoint_data.ssh_alias,
                workspace_path=stored_override,
                observation_profile=endpoint_data.observation_profile,
                keepalive_adapter_id=endpoint_data.keepalive_adapter_id,
                keepalive_policy=endpoint_data.keepalive_policy,
                labels_json=json_dump(endpoint_data.labels),
                server_group_id=endpoint_data.server_group_id,
                expected_gpu_count=endpoint_data.expected_gpu_count,
                expected_gpu_total_vram_mib=endpoint_data.expected_gpu_total_vram_mib,
                resource_kind="unknown",
                owner_project_id=endpoint_data.owner_project_id,
                created_at=now,
                updated_at=now,
            )
            self._update_guide(endpoint, endpoint_data.guide, actor, now)
            session.add(endpoint)
            session.flush()
            session.execute(
                delete(EndpointDeletion).where(EndpointDeletion.endpoint_id == endpoint.id)
            )
            payload = self._project_endpoint(session, endpoint)
            event = self._audit(
                session,
                actor_id=actor.id,
                action="endpoint.created",
                resource_type="endpoint",
                resource_id=endpoint.id,
                result="success",
                after=payload,
                now=now,
            )
            result = {
                "event_id": event.id,
                "snapshot_revision": revision,
                "endpoint": payload,
                "changed": True,
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="endpoint.create",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    def update_endpoint(
        self,
        actor: ActorContext,
        endpoint_id: str,
        endpoint_data: EndpointUpdate,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Update only safe monitoring metadata on an endpoint."""

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session, actor=actor, action="endpoint.update", key=idempotency_key
            )
            if existing is not None:
                return existing
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            self._check_version(endpoint, endpoint_data.expected_version)
            before = self._project_endpoint(session, endpoint)
            fields = endpoint_data.model_fields_set - {"guide", "expected_version", "group_version"}
            values = endpoint_data.model_dump()
            if values.get("owner_project_id") == SYSTEM_PROJECT_ID:
                raise BrokerError(
                    "reserved_project_id",
                    "the ServerPilot internal project cannot own an endpoint",
                    status_code=422,
                )
            next_group_id = (
                values["server_group_id"]
                if "server_group_id" in fields
                else endpoint.server_group_id
            )
            next_group = (
                session.get(ServerGroup, next_group_id) if next_group_id is not None else None
            )
            if next_group_id is not None and next_group is None:
                raise BrokerError(
                    "server_group_not_found",
                    "server group does not exist",
                    status_code=404,
                )
            if next_group is not None:
                self._check_version(next_group, endpoint_data.group_version)
            next_override = (
                endpoint_data.stored_workspace_override()
                if endpoint_data.workspace_override_specified()
                else endpoint.workspace_path
            )
            effective_after = self._require_effective_workspace(
                override=next_override,
                group=next_group,
            )
            effective_before = self._endpoint_effective_workspace(session, endpoint)
            protected_keepalive_fields = {
                "host",
                "port",
                "keepalive_adapter_id",
                "ssh_user",
                "ssh_alias",
                "observation_profile",
            }
            changed_protected_fields = sorted(
                field
                for field in fields.intersection(protected_keepalive_fields)
                if values[field] != getattr(endpoint, field)
            )
            if effective_before != effective_after:
                changed_protected_fields = sorted({*changed_protected_fields, "workspace_path"})
            if changed_protected_fields or next_group_id != endpoint.server_group_id:
                self._reject_assigned_job(session, endpoint_id)
                if "workload" in self._endpoint_active_lease_kinds(session, endpoint_id):
                    raise BrokerError(
                        "endpoint_has_active_leases",
                        "return active tasks before moving or changing a server connection",
                        status_code=409,
                    )
            if (
                changed_protected_fields
                and self._active_keepalive_for_endpoint(session, endpoint.id) is not None
            ):
                raise BrokerError(
                    "keepalive_endpoint_connection_in_use",
                    "stop the active endpoint keepalive before changing its connection or verification settings",
                    status_code=409,
                    details={"fields": changed_protected_fields},
                )
            if (
                "keepalive_adapter_id" in fields
                and values["keepalive_adapter_id"] is None
                and endpoint.keepalive_policy == "idle_keepalive"
            ):
                raise BrokerError(
                    "keepalive_adapter_required",
                    "disable idle keepalive before removing its sealed endpoint adapter",
                    status_code=409,
                )
            now = utcnow()
            changed = self._update_guide(endpoint, endpoint_data.guide, actor, now)
            for field in fields:
                if field in {"workspace_path", "workspace_path_override"}:
                    continue
                value = values[field]
                attribute = "labels_json" if field == "labels" else field
                if field == "labels":
                    value = json_dump(value)
                if getattr(endpoint, attribute) != value:
                    setattr(endpoint, attribute, value)
                    changed = True
            if (
                endpoint_data.workspace_override_specified()
                and endpoint.workspace_path != next_override
            ):
                endpoint.workspace_path = next_override
                changed = True
            if changed:
                if {"ssh_user", "observation_profile"}.intersection(changed_protected_fields):
                    # The old login may see a different device namespace.
                    # Keep its history, but no live capacity or connection verdict.
                    endpoint.resource_kind = "unknown"
                    session.execute(delete(ProviderState).where(ProviderState.endpoint_id == endpoint_id))
                    for state in session.scalars(select(NodeObservationState).where(
                        NodeObservationState.endpoint_id == endpoint_id,
                    )):
                        state.last_success_at = None
                        state.error_code = "state_changed"
                        state.message = "waiting for a fresh observation from the updated connection"
                endpoint.updated_at = now
                revision = self._bump_revision(session, now)
                session.flush()
                payload = self._project_endpoint(session, endpoint)
                event = self._audit(
                    session,
                    actor_id=actor.id,
                    action="endpoint.updated",
                    resource_type="endpoint",
                    resource_id=endpoint.id,
                    result="success",
                    before=before,
                    after=payload,
                    now=now,
                )
                event_id: int | None = event.id
            else:
                revision = self._revision(session)
                payload = before
                event_id = None
            result = {
                "event_id": event_id,
                "snapshot_revision": revision,
                "endpoint": payload,
                "changed": changed,
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="endpoint.update",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    def delete_endpoint(
        self, actor: ActorContext, endpoint_id: str, *, idempotency_key: str,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        """Hard-delete one endpoint from the local control plane.

        Active leases fail closed. Released history that would block SQLite
        RESTRICT is removed first; telemetry and GPUs then follow the endpoint
        CASCADE.
        """

        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session, actor=actor, action="endpoint.delete", key=idempotency_key
            )
            if existing is not None:
                return existing
            endpoint = session.get(Endpoint, endpoint_id)
            if endpoint is None:
                raise BrokerError("endpoint_not_found", "endpoint does not exist", status_code=404)
            self._require_endpoint_manager(actor, endpoint)
            self._check_version(endpoint, expected_version)
            now = utcnow()
            unreachable = self._endpoint_is_unreachable(session, endpoint.id, now)
            if not unreachable:
                self._reject_assigned_job(session, endpoint_id)
            unresolved = session.scalar(select(ResourceAllocation.id).where(
                ResourceAllocation.endpoint_id == endpoint.id,
                ResourceAllocation.provider_id != "builtin",
                ResourceAllocation.state.not_in(["released", "expired", "failed"]),
            ).limit(1))
            if unresolved is not None:
                raise BrokerError("endpoint_has_active_allocations", "remote allocations are not yet confirmed returned, so the connection cannot be deleted", status_code=409)
            held_by = set() if unreachable else self._endpoint_active_lease_kinds(session, endpoint.id)
            if "workload" in held_by:
                raise BrokerError(
                    "endpoint_has_active_leases",
                    "this server still has active tasks; return them before deleting it",
                    status_code=409,
                )
            if held_by:
                raise BrokerError(
                    "endpoint_keepalive_active",
                    "keepalive is running on this server; stop it before deleting the server",
                    status_code=409,
                )
            # Deleting a server that stopped answering is how an operator says
            # the machine is gone. Refusing until its leases are released was a
            # deadlock: releasing them needs proof from that same machine. The
            # leases are settled here instead, named for what actually
            # happened, so no lease is left pointing at an endpoint row that no
            # longer exists.
            settled = (
                self._settle_leases_for_deleted_endpoint(session, endpoint.id, actor, now=now)
                if unreachable
                else []
            )
            before = self._project_endpoint(session, endpoint)
            tombstone = session.get(EndpointDeletion, endpoint.id)
            if tombstone is None:
                session.add(
                    EndpointDeletion(
                        endpoint_id=endpoint.id,
                        host=endpoint.host,
                        port=endpoint.port,
                        deleted_at=now,
                    )
                )
            else:
                tombstone.host = endpoint.host
                tombstone.port = endpoint.port
                tombstone.deleted_at = now
            self._purge_endpoint_restrict_history(session, endpoint.id, now=now)
            session.delete(endpoint)
            session.flush()
            revision = self._bump_revision(session, now)
            event = self._audit(
                session,
                actor_id=actor.id,
                action="endpoint.deleted",
                resource_type="endpoint",
                resource_id=endpoint_id,
                result="success",
                before=before,
                summary={"unreachable": unreachable, "settled_lease_ids": settled},
                now=now,
            )
            result = {
                "event_id": event.id,
                "snapshot_revision": revision,
                "endpoint_id": endpoint_id,
                "endpoint": before,
                "settled_lease_ids": settled,
                "changed": True,
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="endpoint.delete",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    def create_server_group(
        self, actor: ActorContext, group_data: ServerGroupCreate, *, idempotency_key: str
    ) -> dict[str, Any]:
        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session, actor=actor, action="server_group.create", key=idempotency_key
            )
            if existing is not None:
                return existing
            group_id = group_data.id or f"group-{secrets.token_hex(12)}"
            if session.get(ServerGroup, group_id) is not None:
                raise BrokerError(
                    "server_group_exists", "server group id already exists", status_code=409
                )
            self._require_free_group_name(session, group_data.display_name)
            now = utcnow()
            revision = self._bump_revision(session, now)
            group = ServerGroup(
                id=group_id,
                display_name=group_data.display_name,
                workspace_path=group_data.workspace_path,
                description=group_data.description,
                created_at=now,
                updated_at=now,
            )
            self._update_guide(group, group_data.guide, actor, now)
            session.add(group)
            session.flush()
            payload = self._server_group_dict(group)
            event = self._audit(
                session,
                actor_id=actor.id,
                action="server_group.created",
                resource_type="server_group",
                resource_id=group.id,
                result="success",
                after=payload,
                now=now,
            )
            result = {
                "event_id": event.id,
                "snapshot_revision": revision,
                "server_group": payload,
                "changed": True,
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="server_group.create",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    def update_server_group(
        self,
        actor: ActorContext,
        group_id: str,
        group_data: ServerGroupUpdate,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session, actor=actor, action="server_group.update", key=idempotency_key
            )
            if existing is not None:
                return existing
            group = session.get(ServerGroup, group_id)
            if group is None:
                raise BrokerError(
                    "server_group_not_found", "server group does not exist", status_code=404
                )
            self._check_version(group, group_data.expected_version)
            if group_data.display_name is not None:
                self._require_free_group_name(session, group_data.display_name, except_id=group_id)
            before = self._server_group_dict(group)
            fields = group_data.model_fields_set - {"guide", "expected_version"}
            values = group_data.model_dump()
            if "workspace_path" in fields and values["workspace_path"] != group.workspace_path:
                self._reject_group_workspace_change_if_keepalive(
                    session, group.id, fields=["workspace_path"]
                )
            now = utcnow()
            changed = self._update_guide(group, group_data.guide, actor, now)
            for field in fields:
                value = values[field]
                if getattr(group, field) != value:
                    setattr(group, field, value)
                    changed = True
            if changed:
                group.updated_at = now
                revision = self._bump_revision(session, now)
                session.flush()
                payload = self._server_group_dict(group)
                event = self._audit(
                    session,
                    actor_id=actor.id,
                    action="server_group.updated",
                    resource_type="server_group",
                    resource_id=group.id,
                    result="success",
                    before=before,
                    after=payload,
                    now=now,
                )
                event_id: int | None = event.id
            else:
                revision = self._revision(session)
                payload = before
                event_id = None
            result = {
                "event_id": event_id,
                "snapshot_revision": revision,
                "server_group": payload,
                "changed": changed,
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="server_group.update",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    def delete_server_group(
        self, actor: ActorContext, group_id: str, *, idempotency_key: str, expected_version: str | None = None,
    ) -> dict[str, Any]:
        self._require_role(actor, MUTATING_ROLES)

        def operation(session: Session) -> dict[str, Any]:
            existing = self._idempotent(
                session, actor=actor, action="server_group.delete", key=idempotency_key
            )
            if existing is not None:
                return existing
            group = session.get(ServerGroup, group_id)
            if group is None:
                raise BrokerError(
                    "server_group_not_found", "server group does not exist", status_code=404
                )
            self._check_version(group, expected_version)
            member_ids = list(
                session.scalars(
                    select(Endpoint.id).where(Endpoint.server_group_id == group.id)
                ).all()
            )
            if member_ids:
                raise BrokerError(
                    "server_group_has_members",
                    "server group still has member endpoints",
                    status_code=409,
                    details={"endpoint_ids": member_ids},
                )
            self._check_delegated_group(session, group.id)
            now = utcnow()
            before = self._server_group_dict(group)
            session.delete(group)
            session.flush()
            revision = self._bump_revision(session, now)
            event = self._audit(
                session,
                actor_id=actor.id,
                action="server_group.deleted",
                resource_type="server_group",
                resource_id=group_id,
                result="success",
                before=before,
                now=now,
            )
            result = {
                "event_id": event.id,
                "snapshot_revision": revision,
                "server_group_id": group_id,
                "changed": True,
            }
            self._remember_idempotency(
                session,
                actor=actor,
                action="server_group.delete",
                key=idempotency_key,
                response=result,
                now=now,
            )
            return result

        return self._write(operation)

    # ---- filtered read surfaces ------------------------------------------------

    def list_leases(self, actor: ActorContext) -> dict[str, Any]:
        def operation(session: Session) -> dict[str, Any]:
            leases = session.scalars(select(Lease).order_by(Lease.issued_at.desc())).all()
            visible = [
                self._lease_dict(session, lease) for lease in leases if lease.actor_id == actor.id
            ]
            return self.envelope(session, visible)

        return self._read(operation)

    def list_events(
        self,
        actor: ActorContext,
        *,
        after_id: int = 0,
        limit: int = 200,
        latest_first: bool = False,
    ) -> dict[str, Any]:
        if limit < 1 or limit > 1000:
            raise BrokerError("invalid_limit", "limit must be between 1 and 1000", status_code=422)

        def operation(session: Session) -> dict[str, Any]:
            events = session.scalars(
                select(AuditEvent)
                .where(AuditEvent.id > after_id)
                .order_by(AuditEvent.id.desc() if latest_first else AuditEvent.id)
                .limit(limit)
            ).all()
            values = []
            for event in events:
                # Non-admins see their own event stream plus events for their project leases.
                visible = actor.is_admin or event.actor_id == actor.id
                if not visible and event.resource_type == "lease":
                    lease = session.get(Lease, event.resource_id)
                    visible = lease is not None and lease.project_id in actor.project_ids
                if (
                    not visible
                    and event.resource_type == "endpoint"
                    and event.action in {"telemetry.failed", "telemetry.recovered"}
                ):
                    endpoint = session.get(Endpoint, event.resource_id)
                    visible = endpoint is not None and actor.role in {
                        "viewer",
                        "allocator",
                        "operator",
                        "admin",
                    }
                if not visible:
                    continue
                values.append(
                    {
                        "id": event.id,
                        "actor_id": event.actor_id,
                        "action": event.action,
                        "resource_type": event.resource_type,
                        "resource_id": event.resource_id,
                        "result": event.result,
                        "before": json_load(event.before_json) if event.before_json else None,
                        "after": json_load(event.after_json) if event.after_json else None,
                        "summary": json_load(event.summary_json),
                        "created_at": _iso(event.created_at),
                    }
                )
            return self.envelope(session, values)

        return self._read(operation)

    def doctor(self, actor: ActorContext) -> dict[str, Any]:
        self._require_role(actor, {"viewer", "allocator", "operator", "admin"})

        def operation(session: Session) -> dict[str, Any]:
            from serverpilot.mcp_entry import mcp_entry_status
            from serverpilot.plugins import discover_plugins_with_failures

            now = utcnow()
            gpus = session.scalars(select(GPUDevice)).all()
            present_gpus = [gpu for gpu in gpus if gpu.present]
            stale = sum(
                1
                for gpu in present_gpus
                if self._gpu_state(session, gpu, now)[0] in {"UNKNOWN_STALE", "UNKNOWN_RECOVERING"}
            )
            provider_states = session.scalars(
                select(ProviderState).order_by(ProviderState.endpoint_id)
            ).all()
            endpoints = session.scalars(select(Endpoint).order_by(Endpoint.id)).all()
            plugins, plugin_failures = discover_plugins_with_failures()
            plugin_ids = {plugin.plugin_id for plugin in plugins}
            collectors = []
            version_mismatches: list[dict[str, Any]] = []
            next_steps: list[str] = []
            for endpoint in endpoints:
                applies = (
                    endpoint.observation_profile in REMOTE_COLLECTOR_PROFILES
                    or endpoint.observation_profile in plugin_ids
                )
                fact = session.get(EndpointObservationFact, endpoint.id)
                reported = fact.collector_version if fact is not None else None
                if not applies:
                    status = "not_applicable"
                elif reported is None:
                    status = "unreported"
                    version_mismatches.append(
                        {
                            "component": "collector",
                            "id": endpoint.id,
                            "expected": __version__,
                            "actual": None,
                            "next_step": f"reinstall the collector on {endpoint.id} at the control plane's version",
                        }
                    )
                    next_steps.append(f"reinstall the collector on {endpoint.id} at the control plane's version")
                elif reported != __version__:
                    status = "mismatch"
                    version_mismatches.append(
                        {
                            "component": "collector",
                            "id": endpoint.id,
                            "expected": __version__,
                            "actual": reported,
                            "next_step": f"reinstall the collector on {endpoint.id} at the control plane's version",
                        }
                    )
                    next_steps.append(f"reinstall the collector on {endpoint.id} at the control plane's version")
                else:
                    status = "ok"
                collectors.append(
                    {
                        "endpoint_id": endpoint.id,
                        "observation_profile": endpoint.observation_profile,
                        "implementation_version": reported,
                        "reported": reported is not None,
                        "applies": applies,
                        "status": status,
                    }
                )
            mcp = mcp_entry_status()
            mcp_version = __version__ if mcp["available"] else None
            if not mcp["available"]:
                version_mismatches.append(
                    {
                        "component": "mcp",
                        "id": None,
                        "expected": __version__,
                        "actual": None,
                        "next_step": "serverpilot-mcp not found; install it or check the local MCP entry",
                    }
                )
                next_steps.append("serverpilot-mcp not found; install it or check the local MCP entry")
            failure_payload = [
                {
                    "path": str(failure.path),
                    "source": failure.source,
                    "error": failure.error,
                    "plugin_id": failure.plugin_id,
                }
                for failure in plugin_failures
            ]
            for failure in failure_payload:
                label = failure["plugin_id"] or failure["path"]
                next_steps.append(f"plugin {label} discovery failed: {failure['error']}")
            return self.envelope(
                session,
                {
                    "database_ready": self.database.ready(),
                    "snapshot_revision": self._revision(session),
                    "inventory_endpoints": len(endpoints),
                    "discovered_gpus": len(present_gpus),
                    "historical_gpu_records": len(gpus),
                    "stale_or_recovering_gpus": stale,
                    "collector_enabled": self.collector.enabled,
                    "providers": [
                        {
                            "provider": state.provider,
                            "endpoint_id": state.endpoint_id,
                            "last_success_at": _iso(state.last_success_at),
                            "last_attempt_at": _iso(state.last_attempt_at),
                            "has_error": state.last_error is not None,
                            "revision": state.revision,
                        }
                        for state in provider_states
                    ],
                    "versions": {
                        "control_plane": __version__,
                        "mcp": {
                            "available": mcp["available"],
                            "command": mcp["command"],
                            "version": mcp_version,
                        },
                        "collectors": collectors,
                    },
                    "plugin_discovery_failures": failure_payload,
                    "version_mismatches": version_mismatches,
                    "next_steps": next_steps,
                },
            )

        return self._read(operation)

    def backup(self, actor: ActorContext, destination: str) -> dict[str, Any]:
        self._require_role(actor, ADMIN_ROLES)
        path = self.database.backup(destination=Path(destination))
        return {"path": str(path), "created_at": _iso(utcnow())}
