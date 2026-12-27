"""The queue a server runs by itself: order, cards, retries, stops and the event record."""

from __future__ import annotations

import asyncio
import io
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from serverpilot import adapters, job_runner, queue_runner
from serverpilot.config import EndpointConfig


class FakeHost(queue_runner.Host):
    def __init__(self, home: Path) -> None:
        self._home = home
        self.clock = 1_000.0
        self.boot = "boot-1"
        self.alive: dict[int, int] = {}
        self.next_pid = 100
        self.spawned: list[dict] = []
        self.signals: list[tuple[int, str]] = []
        self.runner_starts = 0

    def now(self) -> float:
        return self.clock

    def home(self) -> str:
        return str(self._home)

    def boot_id(self) -> str:
        return self.boot

    def start_ticks(self, pid):
        return self.alive.get(int(pid))

    def spawn(self, argv, cwd, env, log_path):
        self.next_pid += 1
        self.alive[self.next_pid] = 5_000 + self.next_pid
        self.spawned.append({"pid": self.next_pid, "argv": argv, "cwd": cwd, "env": env, "log": log_path})
        return self.next_pid

    def signal_group(self, pid, name):
        self.signals.append((int(pid), name))

    def reap(self):
        return None

    def start_runner(self, root):
        self.runner_starts += 1

    def finish(self, job: str, attempt: int, code: int, at: float | None = None) -> None:
        run_dir = self._home / ".serverpilot" / "jobs" / f"{job}-{attempt}"
        (run_dir / "exit").write_text(f"{code} {at if at is not None else self.clock}\n")
        pid = next(item["pid"] for item in self.spawned if item["argv"][-1] == str(run_dir))
        self.alive.pop(pid, None)

    def die(self, job: str, attempt: int) -> None:
        run_dir = self._home / ".serverpilot" / "jobs" / f"{job}-{attempt}"
        pid = next(item["pid"] for item in self.spawned if item["argv"][-1] == str(run_dir))
        self.alive.pop(pid, None)


@pytest.fixture
def queue(tmp_path: Path):
    home = tmp_path / "home"
    (home / "work").mkdir(parents=True)
    root = home / ".serverpilot" / "queue" / "gpu-a"
    root.mkdir(parents=True)
    host = FakeHost(home)

    def sync(**payload):
        return queue_runner.sync(str(root), payload, host)

    return host, root, sync


def cards(*ordinals: int) -> list[dict]:
    return [{"uuid": f"GPU-{index}", "ordinal": index} for index in ordinals]


def spec(job: str, order: int, gpu_min: int = 1, gpu_max: int | None = None, **extra) -> dict:
    value = {
        "job": job, "task": f"task-{job}", "command": f"python train.py --run {job}", "cwd": None,
        "log": f"task-{job}-{job[:8]}.log", "gpu_min": gpu_min, "gpu_max": gpu_max or gpu_min,
        "attempt": 1, "retries": 0, "after": [], "order": order,
    }
    value.update(extra)
    return value


def control(job: str, action: str = "cancel_waiting", attempt: int = 1) -> dict:
    return {"job": job, "action": action, "attempt": attempt}


def kinds(reply: dict) -> list[tuple[str, str]]:
    return [(event["kind"], event["job"]) for event in reply["events"]]


def test_jobs_start_strictly_in_order_on_the_queue_cards(queue) -> None:
    host, _root, sync = queue
    reply = sync(cards=cards(0, 1), put=[spec("a", 1), spec("b", 2, gpu_min=2), spec("c", 3)])

    # b needs both cards and a holds one: c, behind it, does not go first.
    assert kinds(reply) == [("started", "a")]
    assert reply["pending"] == ["b", "c"]
    assert reply["runner"] == "started" and host.runner_starts == 1
    assert reply["events"][0]["cards"] == ["GPU-0"]

    host.clock += 60
    host.finish("a", 1, 0, at=1_030.0)
    reply = sync(ack=reply["events"][-1]["seq"])
    assert kinds(reply) == [("ended", "a"), ("started", "b")]
    ended = reply["events"][0]
    assert ended["state"] == "succeeded" and ended["at"] == 1_030.0 and ended["retry"] is False
    assert reply["events"][1]["cards"] == ["GPU-0", "GPU-1"]

    host.finish("b", 1, 0)
    reply = sync(ack=reply["events"][-1]["seq"])
    assert kinds(reply) == [("ended", "b"), ("started", "c")]


def test_a_job_runs_with_its_cards_working_directory_and_log(queue, tmp_path: Path) -> None:
    host, _root, sync = queue
    work = str(tmp_path / "home" / "work")
    sync(cards=cards(2, 3, 5), put=[spec("a", 1, gpu_min=1, gpu_max=2, cwd=work)])

    launched = host.spawned[0]
    run_dir = tmp_path / "home" / ".serverpilot" / "jobs" / "a-1"
    assert launched["argv"][:3] == ["sh", "-c", queue_runner.WRAPPER]
    assert launched["cwd"] == work
    assert launched["env"]["CUDA_VISIBLE_DEVICES"] == "2,3"
    assert launched["env"]["SERVERPILOT_GPU_COUNT"] == "2"
    assert launched["env"]["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    assert launched["env"]["SERVERPILOT_PROGRESS_FILE"] == str(run_dir / "progress")
    assert launched["log"] == f"{work}/serverpilot-logs/task-a-a.log"
    assert (run_dir / "run.sh").read_text() == "python train.py --run a"


def test_a_failed_job_with_retries_goes_back_in_its_place(queue) -> None:
    host, _root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1, retries=1), spec("b", 2)])
    host.finish("a", 1, 3)
    reply = sync()

    ended = next(event for event in reply["events"] if event["kind"] == "ended")
    assert ended["state"] == "failed" and ended["code"] == 3 and ended["retry"] is True
    started = [event for event in reply["events"] if event["kind"] == "started"]
    assert [(event["job"], event["attempt"], event["run"]) for event in started] == [("a", 1, "a-1"), ("a", 2, "a-2")]

    host.finish("a", 2, 3)
    reply = sync(ack=reply["events"][-1]["seq"])
    assert kinds(reply) == [("ended", "a"), ("started", "b")]
    assert reply["events"][0]["retry"] is False


def test_a_job_whose_predecessor_failed_is_skipped_and_the_line_moves_on(queue) -> None:
    host, _root, sync = queue
    sync(cards=cards(0), put=[
        spec("a", 1), spec("b", 2, after=[{"job": "a", "task": "task-a"}]), spec("c", 3),
    ])
    host.finish("a", 1, 1)
    reply = sync()

    skipped = next(event for event in reply["events"] if event["job"] == "b" and event["kind"] == "ended")
    assert skipped["state"] == "skipped" and skipped["reason"] == "task-a did not succeed"
    assert ("started", "c") in kinds(reply)


def test_a_job_the_mac_skips_leaves_the_line(queue) -> None:
    _host, _root, sync = queue
    sync(put=[spec("a", 1), spec("b", 2)])
    reply = sync(cards=cards(0), skip={"a": "task-x did not succeed", "ghost": "gone"})

    skipped = next(event for event in reply["events"] if event["job"] == "a" and event["kind"] == "ended")
    assert skipped["state"] == "skipped" and skipped["reason"] == "task-x did not succeed"
    assert ("started", "b") in kinds(reply)


def test_a_waiting_dependency_holds_the_line(queue) -> None:
    host, _root, sync = queue
    reply = sync(cards=cards(0, 1), put=[
        spec("a", 1), spec("b", 2, after=[{"job": "a", "task": "task-a"}]), spec("c", 3),
    ])
    assert kinds(reply) == [("started", "a")]
    host.finish("a", 1, 0)
    reply = sync()
    assert kinds(reply)[-2:] == [("started", "b"), ("started", "c")]


def test_stopping_a_waiting_job_and_a_running_one(queue) -> None:
    host, _root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1), spec("b", 2)])
    reply = sync(controls=[control("b"), control("a", "stop_running"), control("ghost")])

    cancelled = next(event for event in reply["events"] if event["job"] == "b" and event["kind"] == "ended")
    assert cancelled["state"] == "cancelled" and cancelled["reason"] == "cancelled before it started"
    pid = host.spawned[0]["pid"]
    assert host.signals == [(pid, "TERM")]
    assert reply["unknown"] == ["ghost"]

    host.clock += queue_runner.TERM_GRACE_SECONDS
    sync()
    assert host.signals == [(pid, "TERM"), (pid, "KILL")]
    host.die("a", 1)
    reply = sync()
    ended = [event for event in reply["events"] if event["job"] == "a" and event["kind"] == "ended"]
    assert ended[-1]["state"] == "cancelled" and ended[-1]["retry"] is False


def test_taking_a_job_back_only_while_it_waits(queue) -> None:
    host, _root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1), spec("b", 2)])
    reply = sync(remove=["a", "b"])
    assert reply["removed"] == ["b"] and reply["kept"] == ["a"]
    assert reply["pending"] == []


def test_the_cards_a_running_job_uses_stay_until_it_ends(queue) -> None:
    host, _root, sync = queue
    sync(cards=cards(0, 1), put=[spec("a", 1)])
    reply = sync(cards=[])
    assert reply["cards"] == ["GPU-0"]
    host.finish("a", 1, 0)
    reply = sync(cards=[])
    assert reply["cards"] == []
    assert reply["runner"] == "idle"


def test_read_events_are_forgotten_and_the_count_goes_on(queue) -> None:
    host, root, sync = queue
    reply = sync(cards=cards(0), put=[spec("a", 1)])
    first = reply["events"][-1]["seq"]
    host.finish("a", 1, 0)
    reply = sync(ack=first)
    assert [event["seq"] for event in reply["events"]] == [first + 1]
    reply = sync(ack=first + 1)
    assert reply["events"] == []
    sync(put=[spec("b", 2)])
    assert queue_runner.Queue(str(root), host).events()[0]["seq"] == first + 2


def test_batch_stop_recovers_the_journal_once_and_respects_intervening_writes(queue, monkeypatch):
    host, root, sync = queue
    loop = queue_runner.Queue(str(root), host)
    with loop.lock():
        loop.emit("ended", "earlier")
    (root / "seq").unlink()  # Simulate a crash after the append.
    reads = 0
    events = queue_runner.Queue.events

    def counted_read(self):
        nonlocal reads
        reads += 1
        return events(self)

    monkeypatch.setattr(queue_runner.Queue, "events", counted_read)
    jobs = [spec(str(i), i) for i in range(256)]
    reply = sync(put=jobs, controls=[control(job["job"]) for job in jobs], cards=cards(0))
    assert not host.spawned and not reply["pending"]
    assert [event["seq"] for event in reply["events"]] == list(range(1, 258))
    assert reads == 2  # One recovery, one reply.
    with loop.lock():
        loop.emit("ended", "later")
    assert loop.events()[-1]["seq"] == 258


def test_a_restarted_server_loses_the_running_job_and_retries_it(queue) -> None:
    host, _root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1, retries=1)])
    host.boot = "boot-2"
    host.alive.clear()
    reply = sync()
    ended = next(event for event in reply["events"] if event["kind"] == "ended")
    assert ended["state"] == "lost" and ended["reason"] == "the server restarted while it ran"
    assert ended["retry"] is True
    assert kinds(reply)[-1] == ("started", "a")


def test_an_adopted_job_is_watched_like_its_own(queue) -> None:
    host, _root, sync = queue
    host.alive[77] = 1234
    run_dir = Path(host.home()) / ".serverpilot" / "jobs" / "old-1"
    run_dir.mkdir(parents=True)
    record = {**spec("old", 0), "run": "old-1", "pid": 77, "boot": "boot-1", "ticks": 1234,
              "cards": ["GPU-0"], "log": "/w/serverpilot-logs/old.log", "started": 900.0}
    reply = sync(cards=cards(0, 1), adopt=[record], put=[spec("b", 1, gpu_min=2)])
    # Adopted jobs are already known to the Mac, so they are not announced.
    assert kinds(reply) == []
    assert reply["running"] == ["old"]
    (run_dir / "exit").write_text("0\n")
    host.alive.pop(77)
    reply = sync()
    assert kinds(reply) == [("ended", "old"), ("started", "b")]
    assert sync(adopt=[record])["events"] == reply["events"]


def test_progress_is_read_from_the_last_line(queue) -> None:
    host, _root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1)])
    run_dir = Path(host.home()) / ".serverpilot" / "jobs" / "a-1"
    (run_dir / "progress").write_text("10/100\n57/100 epochs\n")
    assert sync()["progress"] == {"a": "57/100 epochs"}


def test_the_loop_ends_when_nothing_waits_or_runs(queue, monkeypatch: pytest.MonkeyPatch) -> None:
    host, root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1)])
    host.finish("a", 1, 0)
    monkeypatch.setattr(queue_runner.time, "sleep", lambda _seconds: None)
    assert queue_runner.run(str(root), host) == 0
    # The loop let go of its lock, so the next sync starts a new one.
    reply = sync(put=[spec("b", 2)])
    assert reply["runner"] == "started"


def test_a_cut_install_keeps_the_previous_runner_and_version(tmp_path: Path) -> None:
    command = job_runner.install_command("training")
    root = tmp_path / ".serverpilot" / "queue" / "training"
    root.mkdir(parents=True)
    (root / "runner.py").write_bytes(b"old")
    (root / "version").write_text("previous")

    def install(data: bytes):
        return subprocess.run(["/bin/sh", "-c", command], input=data, env={"HOME": str(tmp_path)}, capture_output=True)

    assert install(job_runner.RUNNER_SOURCE[:-1]).returncode != 0
    assert (root / "runner.py").read_bytes() == b"old"
    assert (root / "version").read_text() == "previous"
    assert install(job_runner.RUNNER_SOURCE).returncode == 0
    assert (root / "runner.py").read_bytes() == job_runner.RUNNER_SOURCE
    assert (root / "version").read_text() == job_runner.RUNNER_VERSION


def test_cut_update_does_nothing_then_retry_cancels_before_start_and_replays_once(queue, monkeypatch, capsys):
    host, root, sync = queue
    sync(put=[spec("first", 1)], controls=[control("first")])
    previous = queue_runner.Queue(str(root), host).events()
    assert len(previous) == 1
    rng = random.Random(83)
    order = {rng.randbytes(16).hex(): index for index in range(1, 8_001)}
    jobs = [spec(name, index, command="echo 训练") for name, index in list(order.items())[:3]]
    a, b, c = [job["job"] for job in jobs]
    order[b], order[c] = order[c], order[b]
    payload = {"ack": previous[0]["seq"], "order": order, "put": jobs, "controls": [control(a)], "cards": cards(0)}
    data = json.dumps(payload, ensure_ascii=False).encode()
    assert len(data) > 128 * 1024
    monkeypatch.setattr(queue_runner, "Host", lambda: host)

    def send(body: bytes):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(body)))
        return queue_runner.main(["runner.py", "sync", str(root)])

    assert send(data[:-1]) != 0
    assert "incomplete" in capsys.readouterr().err
    state = queue_runner.Queue(str(root), host)
    assert state.events() == previous
    assert not state.pending() and not state.cards() and not host.spawned

    assert send(data) == 0
    reply = json.loads(capsys.readouterr().out)
    assert kinds(reply) == [("ended", a), ("started", c)]
    assert reply["events"][0]["state"] == "cancelled"
    assert reply["pending"] == [b]
    # If the answer was lost, the identical update must not launch a second copy.
    assert send(data) == 0
    assert json.loads(capsys.readouterr().out) == reply
    assert len(host.spawned) == 1


def test_a_lost_reply_cannot_rewind_a_retry_already_waiting_on_the_server(queue):
    host, root, sync = queue
    job = spec("a", 1, retries=1)
    sync(cards=cards(0), put=[job])
    host.finish("a", 1, 1)
    assert sync(cards=[])["pending"] == ["a"]
    sync(put=[job])
    assert queue_runner.Queue(str(root), host).pending()["a"]["attempt"] == 2
    assert sync(cards=cards(0))["events"][-1]["attempt"] == 2


def test_sealed_queue_stream_handles_large_input_and_reply_with_a_fixed_command(tmp_path, monkeypatch):
    endpoint = EndpointConfig(id="training", host="gpu.example.test", ssh_user="gpu", port=22, workspace_path="/work")
    monkeypatch.setenv("HOME", str(tmp_path))
    commands = []
    # Fill stdout before reading stdin to exercise both sides' backpressure.
    worker = """
import json, sys
print("login banner")
json.dump({"pending": ["a" * 32] * 40000}, sys.stdout)
sys.stdout.flush()
assert json.load(sys.stdin.buffer)["label"] == "训练" * 200000
"""

    def local_worker(_endpoint, *, control_dir, remote_command):
        commands.append(remote_command)
        if len(commands) <= 2:
            # The real version check exits without reading stdin and asks for installation.
            return "/bin/sh", "-c", remote_command
        return sys.executable, "-c", worker

    monkeypatch.setattr(adapters, "endpoint_ssh_argv", local_worker)
    run = job_runner.sealed_runner(tmp_path)
    reply = asyncio.run(job_runner.sync(run, endpoint, endpoint.id, {"label": "训练" * 200_000}))
    sync = job_runner.sync_command(endpoint.id)
    assert commands == [sync, job_runner.install_command(endpoint.id), sync]
    assert len(commands[0]) < 1024 and job_runner.RUNNER_VERSION in commands[0]
    assert len(reply["pending"]) == 40_000

    monkeypatch.setattr(job_runner, "MAX_QUEUE_REPLY_BYTES", 1024)
    with pytest.raises(job_runner.JobRunnerError, match="reply exceeded"):
        asyncio.run(job_runner.sync(run, endpoint, endpoint.id, {"label": "训练" * 200_000}))


def test_controls_never_cross_a_launch_or_retry(queue):
    host, root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1, retries=1), spec("b", 2)])
    reply = sync(controls=[control("a"), control("b", "stop_running")])
    assert reply["changed"] == ["a", "b"]
    assert not host.signals
    assert reply["running"] == ["a"] and reply["pending"] == ["b"]
    host.finish("a", 1, 1)
    sync(cards=[])
    reply = sync(controls=[control("a")], freeze={"a": 1}, cards=cards(0))
    assert "a" in reply["changed"] and reply["running"] == ["a"]
    reply = sync(controls=[control("a", "stop_running")])
    assert reply["changed"] == ["a"] and not host.signals
    assert not queue_runner.Queue(str(root), host).running()["a"].get("cancel_requested")


def test_limits_bound_project_parallelism_offline_and_allow_other_projects(queue):
    host, root, sync = queue
    limits = {"alpha": {"jobs": ["a", "b", "c"], "max_gpus": 1, "expires_at": host.clock + 5}}
    reply = sync(
        limits=limits, limits_version="v1", cards=cards(0, 1, 2),
        put=[spec("a", 1, gpu_max=2), spec("b", 2), spec("c", 3), spec("d", 4)],
    )
    assert reply["limits_ack"] == "v1" and reply["running"] == ["a", "d"]
    assert host.spawned[0]["env"]["SERVERPILOT_GPU_COUNT"] == "1"
    remote = queue_runner.Queue(str(root), host)
    host.finish("a", 1, 0)
    remote.tick()
    assert set(remote.running()) == {"b", "d"}
    host.clock += 5
    host.finish("b", 1, 0)
    remote.tick()
    assert set(remote.running()) == {"d"} and set(remote.pending()) == {"c"}
    assert sync()["offline_ready"] == ["d"]
    limits["alpha"].update(expires_at=None, blocked=["c"])
    reply = sync(limits=limits, limits_version="v2", put=[spec("e", 5, after=[{"job": "c"}])])
    assert reply["limits_ack"] == "v2" and reply["pending"] == ["c", "e"]
    assert sync(limits={}, limits_version="v3")["running"] == ["c", "d"]


def test_queue_takeover_isolates_work_from_an_already_running_older_loop(queue):
    host, root, sync = queue
    (root / "pending").mkdir()
    (root / "pending" / "a.json").write_text(json.dumps(spec("a", 1)))
    (root / "cards.json").write_text(json.dumps(cards(0)))
    with queue_runner.FileLock(str(root / "runner.lock")):
        reply = sync(limits={"alpha": {"jobs": ["a"], "max_gpus": 0}}, limits_version="v1")
    assert reply["pending"] == ["a"] and not host.spawned and host.runner_starts == 1
    assert not (root / "cards.json").exists() and not list((root / "pending").iterdir())
    assert sync(limits={})["running"] == ["a"]


def test_runner_fails_closed_on_malformed_limits(queue):
    host, root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1)], limits={"restricted": {"jobs": ["a"], "max_gpus": 0}})
    remote = queue_runner.Queue(str(root), host)
    (root / "v2" / "limits.json").write_text("broken")
    with pytest.raises(ValueError, match="unreadable project limits"):
        remote.tick()
    assert not host.spawned
    assert sync(limits={})["running"] == ["a"]


def test_stop_signal_denied_cannot_claim_a_termination(queue, monkeypatch):
    host, _root, sync = queue
    sync(cards=cards(0), put=[spec("a", 1)])
    with monkeypatch.context() as scoped:
        scoped.setattr(host, "signal_group", lambda *args: False)
        reply = sync(controls=[control("a", "stop_running")])
        assert reply["running"] == reply["unverified"] == ["a"]
    host.finish("a", 1, 0)
    reply = sync()
    assert reply["events"][-1]["state"] == "succeeded" and not host.signals


def test_blocked_dependency_does_not_block_unrelated_work(queue):
    _host, _root, sync = queue
    reply = sync(
        cards=cards(0, 1),
        put=[spec("parent", 1), spec("child", 2, after=[{"job": "parent"}]), spec("other", 3)],
        limits={"alpha": {"jobs": ["parent", "child"], "blocked": ["parent"], "max_gpus": 1}},
    )
    assert reply["running"] == reply["offline_ready"] == ["other"]
    assert reply["pending"] == ["child", "parent"]


def test_damaged_remote_record_never_allows_reusing_an_unverified_card(queue):
    host, root, sync = queue
    sync(cards=cards(0), put=[spec("active", 1), spec("next", 2)])
    (root / "v2" / "running" / "active.json").write_text("broken")
    with pytest.raises(ValueError, match="cannot verify card ownership"):
        sync(controls=[control("active", "stop_running")])
    assert not host.signals and len(host.spawned) == 1
