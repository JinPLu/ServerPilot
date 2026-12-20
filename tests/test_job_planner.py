"""When queued jobs are expected to start on a server whose queue keeps its order (2026-12-20)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from serverpilot.job_planner import QueuedJob, Server, estimate

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
HOUR = 3600


def job(job_id, gpus=1, *, most=None, hours=None, after=()):  # type: ignore[no-untyped-def]
    return QueuedJob(job_id, gpus, most or gpus, None if hours is None else int(hours * HOUR), tuple(after))


def starts(server: Server, jobs: list[QueuedJob], **known) -> dict[str, tuple[int, float | None]]:  # type: ignore[no-untyped-def]
    return {
        item.job_id: (item.gpu_count, None if item.start is None else (item.start - NOW).total_seconds() / HOUR)
        for item in estimate(server, jobs, NOW, **known)
    }


def test_single_card_jobs_fill_every_free_card_at_once() -> None:
    placed = starts(Server("a", 8, 8), [job(f"sweep-{index}", hours=1) for index in range(10)])
    assert [placed[f"sweep-{index}"][1] for index in range(8)] == [0] * 8
    assert placed["sweep-8"][1] == 1 and placed["sweep-9"][1] == 1


def test_a_range_takes_as_many_cards_as_are_free() -> None:
    assert starts(Server("a", 8, 5), [job("ddp", 1, most=8, hours=2)])["ddp"] == (5, 0)


def test_nothing_starts_before_the_job_ahead_of_it() -> None:
    # Six cards free now, two come free in two hours: the 8-card job starts
    # then, and the small jobs behind it wait for it even though they fit now.
    server = Server("a", 8, 6, releases=((NOW + timedelta(hours=2), 2),))
    placed = starts(server, [job("big", 8, hours=4), job("short", 2, hours=1)])
    assert placed["big"] == (8, 2)
    assert placed["short"] == (2, 6)


def test_a_job_with_no_end_leaves_everything_behind_it_without_a_start() -> None:
    placed = starts(Server("a", 2, 2), [job("open", 2), job("next", 1, hours=1), job("later", 1, hours=1)])
    assert placed["open"] == (2, 0)
    assert placed["next"][1] is None and placed["later"][1] is None


def test_a_job_waits_for_the_one_it_names() -> None:
    placed = starts(Server("a", 4, 4), [job("prep", 1, hours=1), job("train", 1, hours=2, after=("prep",))])
    assert placed["train"] == (1, 1)


def test_a_job_waiting_on_an_unknown_end_has_no_start_and_holds_the_line() -> None:
    placed = starts(
        Server("a", 4, 4), [job("train", 1, hours=1, after=("prep",)), job("eval", 1, hours=1)],
        known_ends={"prep": None},
    )
    assert placed["train"][1] is None and placed["eval"][1] is None


def test_a_job_larger_than_the_server_never_starts() -> None:
    assert starts(Server("a", 4, 4), [job("huge", 8, hours=1)])["huge"] == (8, None)
