"""Where and when each queued job runs: one plan, from the queue's own order.

Every job, in queue order, takes the earliest window on one server where its
cards are free for as long as it says it runs, without cutting into a window
an earlier job already holds. A later job therefore fills a gap only when it
ends before the earlier one needs those cards, and a job that names no
duration holds its cards with no end, so it never jumps ahead. The jobs whose
window opens now are the ones to start; the rest carry an expected start the
App draws on each server's lane.

A job that must wait for others (``after``) cannot open before they are
expected to end, and while one of them has no known end, it has no start.

Cards are counted, not named: which cards a job gets is still the claim path's
choice when it starts. A server's cards come free only when something declared
an end for them; cards held by work with no end, by another program, or in a
fault never come back in this plan.

The finished plan also answers the claim path's question: how many cards on a
server a claim outside the queue may take for a while without delaying any job
the plan has already placed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

#: A window with no end: a job or a hold that declared no duration.
FOREVER = datetime.max.replace(tzinfo=UTC)


@dataclass(frozen=True)
class QueuedJob:
    job_id: str
    gpu_min: int
    gpu_max: int
    servers: tuple[str, ...]
    """The servers this job may run on, in no particular order."""
    duration_seconds: int | None
    after: tuple[str, ...] = ()
    """Jobs that must succeed first and have not yet."""


@dataclass(frozen=True)
class Server:
    server_id: str
    total: int
    free_now: int
    releases: tuple[tuple[datetime, int], ...] = ()
    """Cards that come free later, at the end their holder declared."""


@dataclass(frozen=True)
class Placement:
    job_id: str
    server_id: str | None
    gpu_count: int
    start: datetime | None
    """None when no server can say when it would have the cards."""
    end: datetime | None = None
    never: bool = False
    """No server in this job's reach could ever hold it."""


@dataclass
class _Lane:
    server: Server
    holds: list[tuple[datetime, datetime, int]] = field(default_factory=list)

    def free_at(self, moment: datetime) -> int:
        released = sum(count for at, count in self.server.releases if at <= moment)
        held = sum(count for start, end, count in self.holds if start <= moment < end)
        return self.server.free_now + released - held

    def free_through(self, start: datetime, end: datetime) -> int:
        # Free cards only drop where a hold begins, so those are the only
        # moments inside the window that can be lower than its start.
        moments = [start] + [begin for begin, _end, _count in self.holds if start < begin < end]
        return min(self.free_at(moment) for moment in moments)

    def openings(self, not_before: datetime) -> list[datetime]:
        times = {not_before}
        times.update(at for at, _count in self.server.releases if at > not_before)
        times.update(end for _start, end, _count in self.holds if not_before < end < FOREVER)
        return sorted(times)


@dataclass
class Plan:
    placements: list[Placement]
    _lanes: dict[str, _Lane]
    _waited_on: set[str]

    def free_through(self, server_id: str, start: datetime, end: datetime) -> int | None:
        """Cards a claim outside the queue may hold on a server over [start, end).

        None when the plan does not know the server. A server a waiting job is
        holding for itself gives nothing.
        """

        lane = self._lanes.get(server_id)
        if lane is None:
            return None
        if server_id in self._waited_on:
            return 0
        return max(0, lane.free_through(start, end))


def _end(start: datetime, duration_seconds: int | None) -> datetime:
    return FOREVER if duration_seconds is None else start + timedelta(seconds=duration_seconds)


def plan(
    jobs: Sequence[QueuedJob],
    servers: Iterable[Server],
    now: datetime,
    *,
    known_ends: Mapping[str, datetime | None] | None = None,
) -> Plan:
    """Place every queued job, in order; the ones starting at ``now`` run now.

    ``known_ends`` says when jobs already running are expected to end (None
    when they named no duration or ran past it), for the jobs that wait on
    them. Among servers that open at the same moment, a job asking for a range
    of cards goes where it gets the most, and a job asking for a fixed number
    goes where the fewest cards are left over, so a whole server stays whole
    for the job that needs all of it.
    """

    lanes = {server.server_id: _Lane(server) for server in servers}
    ends: dict[str, datetime | None] = dict(known_ends or {})
    waited_on: set[str] = set()
    placements: list[Placement] = []
    for job in jobs:
        if not job.servers:
            # Its server was deleted or its group emptied: no wait can help.
            placements.append(Placement(job.job_id, None, job.gpu_min, None, never=True))
            ends[job.job_id] = None
            continue
        reachable = [
            server_id for server_id in sorted(job.servers)
            if server_id in lanes and lanes[server_id].server.total >= job.gpu_min
        ]
        before = [ends.get(other) for other in job.after]
        if any(end is None or end >= FOREVER for end in before):
            # Something it waits for has no known end: it has no start yet,
            # and it holds no server, since it may not be next when it can go.
            placements.append(Placement(job.job_id, None, job.gpu_min, None))
            ends[job.job_id] = None
            continue
        not_before = max([now, *[end for end in before if end is not None]])
        usable = [server_id for server_id in reachable if server_id not in waited_on]
        best: tuple[datetime, int, int, str] | None = None
        for server_id in usable:
            lane = lanes[server_id]
            for start in lane.openings(not_before):
                free = lane.free_through(start, _end(start, job.duration_seconds))
                if free >= job.gpu_min:
                    count = min(job.gpu_max, free)
                    key = (start, -count, free - count, server_id)
                    if best is None or key < best:
                        best = key
                    break
        if best is None:
            # Its cards are held by work that named no end, so no moment can
            # be promised. It waits on the server closest to holding it, and
            # nothing later is placed there: a gap filled now could be the
            # cards it needs when that work ends.
            server_id = max(
                usable,
                key=lambda item: lanes[item].server.free_now
                + sum(count for _at, count in lanes[item].server.releases),
                default=None,
            )
            if server_id is not None and not job.after:
                waited_on.add(server_id)
            placements.append(Placement(job.job_id, server_id, job.gpu_min, None))
            ends[job.job_id] = None
            continue
        start, negative_count, _left, server_id = best
        count = -negative_count
        end = _end(start, job.duration_seconds)
        lanes[server_id].holds.append((start, end, count))
        ends[job.job_id] = end
        placements.append(Placement(job.job_id, server_id, count, start, None if end >= FOREVER else end))
    return Plan(placements, lanes, waited_on)
