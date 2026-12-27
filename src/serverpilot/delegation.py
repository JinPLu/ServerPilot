"""Compute a project's shared card budget inside one domain transaction.

A queue can start pending work while the Mac is offline. Its budget is
therefore charged before sending, and can only fall after a matching receipt.
Running jobs consume that same budget, not an additional set of cards.
"""

from __future__ import annotations

import secrets
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from serverpilot.models import Endpoint, Job, ProjectDelegation, ServerQueue
from serverpilot.timeutil import json_dump, json_load


def expiry(policy: ProjectDelegation) -> datetime | None:
    value = policy.expires_at
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def policy_state(policy: ProjectDelegation | None, now: datetime) -> str:
    if policy is None:
        return "none"
    if policy.max_gpus is None:
        return "cleared"
    deadline = expiry(policy)
    return "expired" if deadline and deadline <= now else "active"


def denied(
    policy: ProjectDelegation | None, now: datetime, *, groups: set[str | None],
    queued: bool, authorized_once: bool,
) -> str | None:
    state = policy_state(policy, now)
    if state == "none":
        return None
    if state != "active":
        return None if authorized_once else f"project_{state}"
    if not groups or not groups.issubset(json_load(policy.group_ids_json)):
        return "project_scope"
    if queued and not policy.allow_queue:
        return "project_queue_disabled"
    return None


class Ledger:
    """Local leases plus the peak a host can spend on the project's offline jobs."""

    def __init__(
        self, session: Session, now: datetime, leases: dict[str, int],
        queue_cards: Counter[str],
    ) -> None:
        self.now = now
        self.policies = {p.project_id: p for p in session.scalars(select(ProjectDelegation))}
        self.used = Counter(leases)
        self.host_groups = dict(session.execute(select(Endpoint.id, Endpoint.server_group_id)).all())
        self.charged: Counter[tuple[str, str]] = Counter()
        self.running: Counter[tuple[str, str]] = Counter()
        self.jobs: dict[tuple[str, str | None], list[Job]] = defaultdict(list)
        self.grants = {s.endpoint_id: json_load(s.limits_json) for s in session.scalars(select(ServerQueue))}
        for job in session.scalars(select(Job).where(Job.ended_at.is_(None)).order_by(Job.sequence)):
            self.jobs[job.project_id, job.endpoint_id].append(job)
        for (project, server), jobs in self.jobs.items():
            if not server:
                continue
            key = project, server
            running = sum(job.gpu_count or 0 for job in jobs if job.lease_id is not None)
            self.running[key] = running
            self.charged[key] = running
            delivered = [job for job in jobs if job.delivered_hash is not None]
            if not delivered:
                continue
            grant = self.grants.get(server, {}).get(project)
            if grant is not None:
                budget = grant["max_gpus"]
            else:
                # A project may receive a delegation after jobs were delivered.
                # Until the first receipt, assume the queue can still start them.
                budget = min(queue_cards[server], sum(job.gpu_max for job in delivered))
            self.charged[key] = max(running, budget)
            self.used[project] += self.charged[key] - running

    def available(self, project: str, server: str, capacity: int, *, planned_elsewhere: int = 0) -> int:
        """Maximum across the project's jobs here, including its running ones."""
        policy = self.policies.get(project)
        if policy_state(policy, self.now) != "active":
            return capacity
        elsewhere = self.used[project] - self.charged[project, server] + planned_elsewhere
        return min(capacity, max(0, policy.max_gpus - elsewhere))

    def blocked(self, job: Job, server: str | None) -> str | None:
        groups = {job.server_group_id} if job.server_group_id else set()
        if server:
            groups.add(self.host_groups.get(server))
        return denied(
            self.policies.get(job.project_id), self.now, groups=groups, queued=True,
            authorized_once=job.authorized_once,
        )

    def wait_reason(self, job: Job, server: str | None) -> str | None:
        if job.state != "queued":
            return None
        if reason := self.blocked(job, server):
            return reason
        if server and self.available(job.project_id, server, job.gpu_min) < job.gpu_min:
            return "project_quota"
        return None

    def pending(self, job: Job) -> bool:
        if not job.delivered_hash or job.project_id not in self.policies:
            return False
        grant = self.grants.get(job.endpoint_id, {}).get(job.project_id, {})
        return (
            grant.get("revision") != self.policies[job.project_id].revision
            or grant.get("pending", False)
            or job.id not in grant.get("jobs", [])
        )

    def reserve(
        self, state: ServerQueue, payload: dict[str, Any], peaks: Counter[tuple[str, str]],
    ) -> None:
        """Persist the higher of old and new until we hear what the server installed."""
        server = state.endpoint_id
        physical = len(payload["cards"])
        limits: dict[str, Any] = {}
        reserved: dict[str, Any] = {}
        for (project, endpoint), jobs in self.jobs.items():
            if endpoint != server or project not in self.policies:
                continue
            policy = self.policies[project]
            deadline = expiry(policy) if policy_state(policy, self.now) == "active" else None
            blocked = {job.id for job in jobs if self.blocked(job, server)}
            key = project, server
            budget = min(self.available(project, server, physical), peaks[key] + self.running[key])
            # The queue cannot start an eight-card job on four cards. Leave
            # the project budget available to other hosts while it waits.
            if not any(job.gpu_min <= budget and job.id not in blocked for job in jobs):
                budget = 0
            grant = {
                "jobs": [job.id for job in jobs], "blocked": sorted(blocked),
                "max_gpus": budget, "expires_at": deadline.timestamp() if deadline else None,
                "revision": policy.revision,
            }
            limits[project] = grant
            previous = self.grants.get(server, {}).get(project)
            reserved[project] = grant if grant == previous else {
                **grant, "max_gpus": max(self.charged[key], budget), "pending": True,
            }
        if not limits and not self.grants.get(server):
            return
        state.limits_version = secrets.token_hex(16)
        state.limits_json = json_dump(reserved)
        payload.update(limits_version=state.limits_version, limits=limits)


def acknowledge(state: ServerQueue, payload: dict[str, Any], reply: dict[str, Any]) -> bool:
    if not state.limits_version or not (state.limits_version == payload.get("limits_version") == reply.get("limits_ack")):
        return False
    previous = state.limits_json
    state.limits_json = json_dump(payload["limits"])
    state.limits_version = None
    return previous != state.limits_json
