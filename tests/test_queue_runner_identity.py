"""A running job can still hold its cards without being safe to signal."""

from pathlib import Path
from unittest.mock import mock_open, patch

import pytest

from serverpilot import queue_runner
from tests.test_queue_runner import FakeHost, cards, control, spec


@pytest.fixture
def server(tmp_path: Path):
    host = FakeHost(tmp_path)
    root = str(tmp_path / "queue")

    def sync(**payload):
        return queue_runner.sync(root, payload, host)

    return host, sync


@pytest.mark.parametrize("missing", ["ticks", "boot"])
@pytest.mark.parametrize("already_stopping", [False, True])
def test_incomplete_adopted_identity_never_permits_a_signal(server, missing, already_stopping):
    host, sync = server
    host.alive[77] = 1234
    record = {
        **spec("old", 0), "run": "old-1", "pid": 77, "boot": host.boot, "ticks": 1234,
        "cards": ["GPU-0"], "stop": host.clock if already_stopping else None,
    }
    record[missing] = None
    sync(cards=cards(0), adopt=[record], put=[spec("next", 1)], controls=[control("old", "stop_running")])
    host.clock += queue_runner.TERM_GRACE_SECONDS
    reply = sync(controls=[control("old", "stop_running")], cards=[])
    assert host.signals == []
    assert reply["running"] == ["old"] and reply["pending"] == ["next"]
    assert reply["events"] == [] and reply["cards"] == ["GPU-0"]

    # The wrapper's exit file settles the job even if the PID now belongs to someone else.
    run_dir = Path(host.home()) / ".serverpilot" / "jobs" / "old-1"
    run_dir.mkdir(parents=True)
    (run_dir / "exit").write_text("0\n")
    reply = sync()
    assert reply["events"][0]["state"] == ("cancelled" if already_stopping else "succeeded")
    assert reply["running"] == ["next"]
    assert host.signals == []


def test_unreadable_launch_ticks_do_not_get_filled_in_from_a_later_process(server):
    host, sync = server
    with patch.object(host, "start_ticks", side_effect=PermissionError):
        reply = sync(cards=cards(0), put=[spec("a", 1), spec("b", 2)])
    assert reply["events"][0]["ticks"] is None
    assert sync(controls=[control("a", "stop_running")])["running"] == ["a"]
    host.clock += queue_runner.TERM_GRACE_SECONDS
    assert sync()["pending"] == ["b"]
    assert host.signals == []

    host.die("a", 1)
    assert sync()["running"] == ["b"]


def test_grace_period_starts_when_identity_is_confirmed_and_term_is_sent(server):
    host, sync = server
    sync(cards=cards(0), put=[spec("a", 1)])
    pid = host.spawned[0]["pid"]
    with patch.object(host, "start_ticks", side_effect=PermissionError):
        assert sync(controls=[control("a", "stop_running")])["running"] == ["a"]
        assert host.signals == []
    host.clock += queue_runner.TERM_GRACE_SECONDS
    sync()
    assert host.signals == [(pid, "TERM")]
    host.clock += queue_runner.TERM_GRACE_SECONDS
    with patch.object(host, "start_ticks", side_effect=ValueError):
        assert sync()["running"] == ["a"]
        assert host.signals == [(pid, "TERM")]
    sync()
    assert host.signals == [(pid, "TERM"), (pid, "KILL")]


@pytest.mark.parametrize("after_term", [False, True])
def test_reused_pid_does_not_receive_a_signal(server, after_term):
    host, sync = server
    sync(cards=cards(0), put=[spec("a", 1)])
    pid = host.spawned[0]["pid"]
    if after_term:
        sync(controls=[control("a", "stop_running")])
        host.clock += queue_runner.TERM_GRACE_SECONDS
    host.alive[pid] += 1
    assert sync(controls=[control("a", "stop_running")])["running"] == []
    assert host.signals == ([(pid, "TERM")] if after_term else [])


def test_process_stat_distinguishes_absence_from_read_failures():
    host = queue_runner.Host()
    with patch("builtins.open", side_effect=FileNotFoundError):
        assert host.start_ticks(77) is None
    with patch("builtins.open", side_effect=PermissionError), pytest.raises(PermissionError):
        host.start_ticks(77)
    with patch("builtins.open", mock_open(read_data="77 (name) S")), pytest.raises(ValueError):
        host.start_ticks(77)
    for state, ticks in [("S", 1234), ("Z", None)]:
        raw = f"77 (with ) spaces) {state} " + "0 " * 18 + "1234"
        with patch("builtins.open", mock_open(read_data=raw)):
            assert host.start_ticks(77) == ticks
