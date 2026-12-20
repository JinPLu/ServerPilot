"""When each queued job is expected to start: one estimate per server, in its queue's order.

A server's queue starts its jobs strictly in order: the first waiting job starts
once enough of the cards the queue can have are free, and nothing behind it
goes first. This module only draws that for the App and the agents; the queue
on the server decides by itself and reads no estimate.

A server's cards come free at the end their holder declared. A job, or any
other hold, that declared no duration keeps its cards with no end, so nothing
after it on that server has a start. A job that waits for another (``after``)
starts no sooner than that one is expected to end, and while one of them has no
known end, neither it nor anything behind it has a start.

Cards are counted, not named: which cards a job gets is the server's choice
when it starts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

#: A window with no end: a job or a hold that declared no duration.
FOREVER = datetime.max.replace(tzinfo=UTC)


@dataclass(frozen=True)
class QueuedJob:
    job_id: str
    gpu_min: int
    gpu_max: int
    duration_seconds: int | None
    after: tuple[str, ...] = ()
    """Jobs that must succeed first and have not yet."""


@dataclass(frozen=True)
class Server:
    server_id: str
    total: int
    free_now: int
    """Cards the queue holds idle, or could take now."""
    releases: tuple[tuple[datetime, int], ...] = ()
    """Cards that come free later, at the end their holder declared."""


@dataclass(frozen=True)
class Estimate:
    job_id: str
    gpu_count: int
    start: datetime | None
    """None when nothing can say when it would have its cards."""
    end: datetime | None = None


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


def _end(start: datetime, duration_seconds: int | None) -> datetime:
    return FOREVER if duration_seconds is None else start + timedelta(seconds=duration_seconds)


def estimate(
    server: Server,
    jobs: Sequence[QueuedJob],
    now: datetime,
    *,
    known_ends: Mapping[str, datetime | None] | None = None,
) -> list[Estimate]:
    """Each job's expected start and card count on this server, in queue order.

    ``known_ends`` says when jobs already running are expected to end (None
    when they named no duration or ran past it), for the jobs that wait on them.
    """

    lane = _Lane(server)
    ends: dict[str, datetime | None] = dict(known_ends or {})
    previous = now
    blocked = False
    estimates: list[Estimate] = []
    for job in jobs:
        before = [ends.get(other) for other in job.after]
        if blocked or job.gpu_min > server.total or any(end is None or end >= FOREVER for end in before):
            # It has no start, and in a queue that keeps its order, nothing behind it does.
            blocked = True
            ends[job.job_id] = None
            estimates.append(Estimate(job.job_id, job.gpu_min, None))
            continue
        not_before = max([previous, *[end for end in before if end is not None]])
        start = next((
            moment for moment in lane.openings(not_before)
            if lane.free_through(moment, _end(moment, job.duration_seconds)) >= job.gpu_min
        ), None)
        if start is None:
            blocked = True
            ends[job.job_id] = None
            estimates.append(Estimate(job.job_id, job.gpu_min, None))
            continue
        end = _end(start, job.duration_seconds)
        count = min(job.gpu_max, lane.free_through(start, end))
        lane.holds.append((start, end, count))
        ends[job.job_id] = end
        previous = start
        estimates.append(Estimate(job.job_id, count, start, None if end >= FOREVER else end))
    return estimates
