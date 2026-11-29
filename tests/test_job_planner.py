"""Where and when queued jobs run, as the person chose it on 2026-11-29."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from serverpilot.job_planner import Placement, Plan, QueuedJob, Server, plan

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
HOUR = 3600


def job(job_id, gpus=1, *, most=None, servers=("a",), hours=None, after=()):  # type: ignore[no-untyped-def]
    return QueuedJob(job_id, gpus, most or gpus, tuple(servers), None if hours is None else int(hours * HOUR), tuple(after))


def starts(result: Plan) -> dict[str, tuple[str | None, int, float | None]]:
    placements: list[Placement] = result.placements
    return {
        item.job_id: (
            item.server_id,
            item.gpu_count,
            None if item.start is None else (item.start - NOW).total_seconds() / HOUR,
        )
        for item in placements
    }


def test_single_card_jobs_fill_every_free_card_at_once() -> None:
    jobs = [job(f"sweep-{index}", hours=1) for index in range(10)]
    placed = starts(plan(jobs, [Server("a", 8, 8)], NOW))
    assert [placed[f"sweep-{index}"][2] for index in range(8)] == [0] * 8
    assert placed["sweep-8"][2] == 1 and placed["sweep-9"][2] == 1


def test_a_range_takes_as_many_cards_as_are_free() -> None:
    placed = starts(plan([job("ddp", 1, most=8, hours=2)], [Server("a", 8, 5)], NOW))
    assert placed["ddp"] == ("a", 5, 0)


def test_a_range_goes_where_it_gets_the_most_cards() -> None:
    servers = [Server("small", 4, 4), Server("big", 8, 8)]
    assert starts(plan([job("ddp", 1, most=8, servers=("small", "big"), hours=2)], servers, NOW))["ddp"] == ("big", 8, 0)


def test_a_fixed_job_keeps_a_whole_server_whole() -> None:
    servers = [Server("whole", 8, 8), Server("partly", 8, 3)]
    placed = starts(plan([job("one", servers=("whole", "partly"), hours=1)], servers, NOW))
    assert placed["one"] == ("partly", 1, 0)


def test_a_small_job_fills_a_gap_only_if_it_ends_before_the_big_one_starts() -> None:
    # Six cards free now, two come free in two hours: the 8-card job starts then.
    server = Server("a", 8, 6, releases=((NOW + timedelta(hours=2), 2),))
    jobs = [job("big", 8, hours=4), job("short", 2, hours=1), job("long", 2, hours=3)]
    placed = starts(plan(jobs, [server], NOW))
    assert placed["big"] == ("a", 8, 2)
    assert placed["short"] == ("a", 2, 0)
    assert placed["long"][2] == 6


def test_a_job_without_a_duration_never_jumps_ahead() -> None:
    server = Server("a", 8, 6, releases=((NOW + timedelta(hours=2), 2),))
    placed = starts(plan([job("big", 8, hours=4), job("open-ended", 1)], [server], NOW))
    assert placed["open-ended"][2] == 6


def test_a_job_whose_cards_have_no_known_end_holds_its_server() -> None:
    # Two cards are held by work that named no end: the 8-card job cannot be
    # promised a time, so nothing later is placed on that server.
    servers = [Server("a", 8, 6), Server("b", 4, 4)]
    jobs = [job("big", 8, servers=("a", "b"), hours=4), job("small", 1, servers=("a", "b"), hours=1)]
    placed = starts(plan(jobs, servers, NOW))
    assert placed["big"] == ("a", 8, None)
    assert placed["small"] == ("b", 1, 0)


def test_a_server_too_small_for_a_job_is_never_chosen() -> None:
    placed = starts(plan([job("big", 8, hours=1)], [Server("a", 4, 4)], NOW))
    assert placed["big"] == (None, 8, None)


def test_queue_order_decides_who_goes_first() -> None:
    placed = starts(plan([job("first", 8, hours=1), job("second", 8, hours=1)], [Server("a", 8, 8)], NOW))
    assert placed["first"][2] == 0 and placed["second"][2] == 1


def test_a_job_waits_for_the_jobs_it_names_to_end() -> None:
    placed = starts(plan([job("train", 8, hours=3), job("eval", 1, hours=1, after=("train",))], [Server("a", 8, 8)], NOW))
    assert placed["train"][2] == 0
    assert placed["eval"][2] == 3


def test_waiting_on_a_running_job_starts_at_its_expected_end_or_not_at_all() -> None:
    server = [Server("a", 8, 7)]
    ends = {"running": NOW + timedelta(hours=2)}
    assert starts(plan([job("next", hours=1, after=("running",))], server, NOW, known_ends=ends))["next"][2] == 2
    unknown = plan([job("next", hours=1, after=("open",))], server, NOW, known_ends={"open": None})
    assert starts(unknown)["next"] == (None, 1, None)


def test_a_job_whose_servers_are_gone_can_never_start() -> None:
    result = plan([job("orphan", servers=())], [Server("a", 8, 8)], NOW)
    assert result.placements[0].never is True


def test_a_claim_outside_the_queue_may_take_only_what_no_placed_job_needs() -> None:
    # Four cards free now; a queued 4-card job starts in an hour, when its
    # cards come back. An open-ended claim may take nothing it needs.
    server = Server("a", 8, 4, releases=((NOW + timedelta(hours=1), 4),))
    result = plan([job("big", 8, hours=2)], [server], NOW)
    assert result.free_through("a", NOW, datetime.max.replace(tzinfo=UTC)) == 0
    assert result.free_through("a", NOW, NOW + timedelta(minutes=30)) == 4
    assert result.free_through("missing", NOW, NOW) is None
