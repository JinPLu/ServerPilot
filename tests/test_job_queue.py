"""The job queue end to end: submit, hand to a server's own queue, replay what it did.

Each fake server runs the real ``queue_runner`` in this process, on a temporary
directory, behind the same commands the daemon sends over SSH; nothing here
reaches SSH or a GPU. ``tick`` is one step of the loop a server runs by itself,
which is how a test shows the queue going on while this Mac is away.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from serverpilot import job_runner, queue_runner
from serverpilot.adapters import RawSSHResult
from serverpilot.models import Job, Lease, LeaseResource, ServerQueue
from serverpilot.timeutil import utcnow
from tests.helpers import observation, process_for_gpu

HEADERS = {"X-ServerPilot-Actor": "claude-code"}
HOUR = 3600


class FakeHost(queue_runner.Host):
    """One Linux server as its queue sees it, with processes that only pretend to run."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.clock: float | None = None
        self.boot = "boot-1"
        self.alive: dict[int, int] = {}
        self.spawned: list[dict] = []
        self.signals: list[tuple[int, str]] = []
        self.refuse_launch = False
        self.installed = False
        self._pid = 1000

    def now(self) -> float:
        return time.time() if self.clock is None else self.clock

    def home(self) -> str:
        return str(self.root / "home")

    def boot_id(self) -> str:
        return self.boot

    def start_ticks(self, pid):  # type: ignore[no-untyped-def]
        return self.alive.get(int(pid))

    def spawn(self, argv, cwd, env, log_path):  # type: ignore[no-untyped-def]
        if self.refuse_launch:
            raise OSError("cd: /missing: No such file or directory")
        self._pid += 1
        self.alive[self._pid] = 5000
        run_dir = Path(argv[-1])
        self.spawned.append({
            "pid": self._pid, "run_dir": run_dir, "command": (run_dir / "run.sh").read_text(),
            "devices": env["CUDA_VISIBLE_DEVICES"], "count": int(env["SERVERPILOT_GPU_COUNT"]),
            "cwd": cwd, "log": log_path,
        })
        return self._pid

    def signal_group(self, pid, name):  # type: ignore[no-untyped-def]
        self.signals.append((int(pid), name))
        # The fake command exits on the first signal, as a well-behaved one does.
        self.alive.pop(int(pid), None)

    def reap(self) -> None:
        return None

    def start_runner(self, root):  # type: ignore[no-untyped-def]
        return None


class FakeServers:
    """The servers the daemon's queue commands reach."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.hosts: dict[str, FakeHost] = {}
        self.away: set[str] = set()
        self.installs = 0

    def host(self, server: str = "endpoint-a") -> FakeHost:
        if server not in self.hosts:
            self.hosts[server] = FakeHost(self.tmp / "servers" / server)
        return self.hosts[server]

    def root(self, server: str) -> str:
        path = self.host(server).root / "queue"
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def started(self, fragment: str = "", server: str | None = None) -> list[dict]:
        return [
            {**item, "server": name}
            for name, host in self.hosts.items() if server in (None, name)
            for item in host.spawned if fragment in item["command"]
        ]

    def exit(self, fragment: str, code: int, *, at: float | None = None) -> None:
        for host in self.hosts.values():
            for item in host.spawned:
                if fragment in item["command"] and item["pid"] in host.alive:
                    (item["run_dir"] / "exit").write_text(f"{code} {at if at is not None else time.time()}\n")
                    host.alive.pop(item["pid"])

    def tick(self, server: str = "endpoint-a") -> None:
        """One step of the loop the server runs by itself."""

        queue = queue_runner.Queue(self.root(server), self.host(server))
        with queue.lock():
            queue.tick()

    async def run(self, endpoint, command: str, stdin_data: bytes) -> RawSSHResult:  # type: ignore[no-untyped-def]
        if endpoint.id in self.away:
            return RawSSHResult(255, "", "ssh: connect to host port 22: Operation timed out")
        host = self.host(endpoint.id)
        if command == job_runner.install_command(endpoint.id):
            assert stdin_data == job_runner.RUNNER_SOURCE
            self.installs += 1
            host.installed = True
            return RawSSHResult(0, "installed\n", "")
        if not host.installed:
            return RawSSHResult(0, '{"error": "needs_install"}', "")
        assert command == job_runner.sync_command(endpoint.id)
        payload = json.loads(stdin_data)
        for spec in payload.get("put", []):
            # The server's own paths, kept under this test's directory.
            spec["cwd"] = str(host.root / "fs" / (spec.get("cwd") or "home").lstrip("/"))
        reply = queue_runner.sync(self.root(endpoint.id), payload, host)
        return RawSSHResult(0, json.dumps(reply) + "\n", "")


@pytest.fixture
def queue(build_app, tmp_path):  # type: ignore[no-untyped-def]
    app = build_app("jobs")
    servers = FakeServers(tmp_path)
    app.state.job_command_runner = servers.run
    loop = asyncio.new_event_loop()

    class Queue:
        service = app.state.service
        rest = TestClient(app)
        fake = servers

        def cards(self, count: int, endpoint: str = "endpoint-a") -> None:
            self.service.ingest_observation(observation(endpoint, count=count))

        def submit(self, *jobs: dict, project: str = "project-a", replace: bool = False) -> dict:
            body: dict = {"project": project, "jobs": list(jobs)}
            if replace:
                body["replace"] = True
            return self.rest.post("/api/v2/jobs", json=body, headers=HEADERS).json()

        def dispatch(self, times: int = 1) -> None:
            for _ in range(times):
                loop.run_until_complete(app.state.dispatch_jobs())

        def jobs(self) -> dict[str, dict]:
            listed = self.rest.get("/api/v2/jobs", headers=HEADERS).json()["jobs"]
            return {job["task"]: job for job in listed}

        def cancel(self, task: str) -> dict:
            return self.rest.post("/api/v2/jobs/cancel", json={"project": "project-a", "task": task}, headers=HEADERS).json()

        def leases(self) -> list[Lease]:
            return self.service._read(lambda session: list(session.scalars(select(Lease).where(
                Lease.released_at.is_(None), Lease.kind == "workload",
            )).all()))

        def queue_holds(self) -> dict[str, int]:
            def read(session):  # type: ignore[no-untyped-def]
                return {
                    lease.owner_session_id: len(session.scalars(select(LeaseResource).where(
                        LeaseResource.lease_id == lease.id, LeaseResource.active.is_(True),
                    )).all())
                    for lease in session.scalars(select(Lease).where(
                        Lease.released_at.is_(None), Lease.owner_session_id.like("queue:%"),
                    )).all()
                }

            return self.service._read(read)

    yield Queue()
    loop.close()


def sweep(count: int, **extra) -> list[dict]:  # type: ignore[no-untyped-def]
    return [{"task": f"lr-{index}", "command": f"python train.py --run {index}", "duration_seconds": HOUR, **extra}
            for index in range(count)]


def at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def test_one_sync_hands_over_every_changed_job_even_above_the_ssh_argument_limit(queue) -> None:
    queue.cards(1)
    jobs = sweep(12)
    rng = random.Random(83)
    for job in jobs:
        job["command"] += " --label 训练 --config " + rng.randbytes(8_000).hex()
    assert len(queue.submit(*jobs)["jobs"]) == len(jobs)
    queue.dispatch()
    remote = queue_runner.Queue(queue.fake.root("endpoint-a"), queue.fake.host())
    assert [item["command"] for item in queue.fake.started()] == [jobs[0]["command"]]
    pending = sorted(remote.pending().values(), key=lambda job: job["order"])
    assert [item["command"] for item in pending] == [job["command"] for job in jobs[1:]]
    assert queue.service.queue_payload("endpoint-a")["payload"]["put"] == []


def test_single_card_jobs_run_side_by_side_and_the_next_takes_a_freed_card(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    submitted = queue.submit(*sweep(3))
    assert [job["state"] for job in submitted["jobs"]] == ["queued"] * 3

    queue.dispatch()
    jobs = queue.jobs()
    assert [jobs[f"lr-{index}"]["state"] for index in range(3)] == ["running", "running", "queued"]
    assert sorted(job["devices"] for job in queue.fake.started()) == ["0", "1"]
    assert jobs["lr-2"]["position"] == 1 and jobs["lr-2"]["server_id"] == "endpoint-a"
    assert jobs["lr-2"]["expected_start"] is not None
    assert queue.fake.installs == 1

    queue.fake.exit("--run 0", 0)
    queue.dispatch()
    jobs = queue.jobs()
    assert jobs["lr-0"]["state"] == "succeeded" and jobs["lr-0"]["progress"] == 1.0
    assert jobs["lr-2"]["state"] == "running"
    assert queue.fake.started("--run 2")[0]["devices"] == queue.fake.started("--run 0")[0]["devices"]
    released = queue.service._read(lambda session: session.get(Lease, jobs["lr-0"]["lease_id"]).state)
    assert released == "RELEASED"
    assert queue.fake.installs == 1


def test_a_range_takes_every_free_card_and_tells_the_command_how_many(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(4)
    queue.submit({"task": "ddp", "command": "torchrun --nproc_per_node=$SERVERPILOT_GPU_COUNT train.py",
                  "gpu_count": 1, "max_gpus": 8, "duration_seconds": HOUR})
    queue.dispatch()
    (started,) = queue.fake.started("torchrun")
    assert started["count"] == 4 and started["devices"] == "0,1,2,3"
    assert queue.jobs()["ddp"]["gpu_count"] == 4


def test_a_failed_command_is_failed_and_the_queue_moves_on(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(2))
    queue.dispatch()
    queue.fake.exit("--run 0", 3)
    queue.dispatch()
    jobs = queue.jobs()
    assert (jobs["lr-0"]["state"], jobs["lr-0"]["exit_code"]) == ("failed", 3)
    assert jobs["lr-1"]["state"] == "running"


def test_cancelling_drops_a_waiting_job_and_stops_a_running_one(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(3))
    # No server has it yet, so it is simply dropped.
    assert queue.cancel("lr-2")["job"]["state"] == "cancelled"
    queue.dispatch()
    # The server's queue has it now: it says whether it ever started.
    assert queue.cancel("lr-1")["job"]["state"] == "stopping"
    assert queue.cancel("lr-0")["job"]["state"] == "stopping"
    queue.dispatch()
    jobs = queue.jobs()
    assert jobs["lr-1"]["state"] == "cancelled" and jobs["lr-1"]["end_reason"] == "cancelled before it started"
    assert jobs["lr-0"]["state"] == "cancelled"
    assert queue.fake.host().signals == [(queue.fake.started("--run 0")[0]["pid"], "TERM")]
    assert queue.fake.started("--run 1") == []


def test_a_stale_cancel_cannot_stop_a_new_job_with_the_same_name(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    first = queue.submit(*sweep(1))["jobs"][0]
    route = "/api/v2/jobs/cancel"
    body = {"project": "project-a", "task": first["task"], "job_id": first["job_id"]}
    assert queue.rest.post(route, headers=HEADERS, json=body).json()["job"]["state"] == "cancelled"
    ended = queue.rest.post(route, headers=HEADERS, json=body)
    assert ended.status_code == 409 and ended.json()["error"]["code"] == "job_changed"
    assert queue.cancel(first["task"])["error"]["code"] == "job_not_found"

    current = queue.submit(*sweep(1))["jobs"][0]
    assert current["job_id"] != first["job_id"]
    queue.dispatch()
    stale = queue.rest.post(route, headers=HEADERS, json=body)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "job_changed"
    queue.dispatch()
    assert queue.jobs()[first["task"]]["state"] == "running"
    assert queue.fake.host().signals == []
    body["job_id"] = current["job_id"]
    assert queue.rest.post(route, headers=HEADERS, json=body).json()["job"]["state"] == "stopping"
    queue.dispatch()
    assert queue.fake.host().signals == [(queue.fake.started()[0]["pid"], "TERM")]


def test_operator_release_never_stops_processes_on_queue_cards(queue, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(*sweep(1), {"task": "pair", "command": "python pair.py", "gpu_count": 2})
    queue.dispatch()
    leases = queue.leases()
    assert {lease.owner_session_id.split(":")[0] for lease in leases} == {"job", "queue"}
    gpus = queue.rest.get("/api/v2/state", headers=HEADERS).json()["data"]["current"]["gpus"]
    queue.service.ingest_observation(observation(count=2, processes=[
        process_for_gpu(gpu["gpu_uuid"], pid=4300 + i) for i, gpu in enumerate(gpus)
    ]))

    async def unexpected_stop(*args, **kwargs):  # type: ignore[no-untyped-def]
        pytest.fail("a queue process must only be stopped by its runner")

    monkeypatch.setattr("serverpilot.api.stop_processes", unexpected_stop)
    for lease in leases:
        refused = queue.rest.post(
            f"/api/v2/operator/leases/{lease.id}/release", json={"reason": "desktop release"},
            headers={"X-ServerPilot-Client": "desktop-app", "Idempotency-Key": lease.id},
        )
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "held_by_queue"
    assert queue.fake.host().signals == []
    assert {lease.id for lease in queue.leases()} == {lease.id for lease in leases}


def test_a_job_that_cannot_start_fails_and_its_cards_go_back(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.fake.host().refuse_launch = True
    queue.submit(*sweep(1))
    queue.dispatch()
    job = queue.jobs()["lr-0"]
    assert job["state"] == "failed" and "could not be started" in job["end_reason"]
    queue.dispatch()
    assert queue.leases() == []


def test_a_reboot_loses_the_job(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(1))
    queue.dispatch()
    queue.fake.host().boot = "boot-2"
    queue.dispatch()
    assert queue.jobs()["lr-0"]["state"] == "lost"


def test_a_job_still_loading_is_never_reclaimed_as_idle(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(*sweep(1), {"task": "pair", "command": "python pair.py", "gpu_count": 2})
    queue.dispatch()
    lease_id = queue.jobs()["lr-0"]["lease_id"]
    long_ago = utcnow() - timedelta(hours=3)

    def age(session):  # type: ignore[no-untyped-def]
        for lease in session.scalars(select(Lease).where(Lease.released_at.is_(None))).all():
            lease.last_heartbeat_at = long_ago
            for card in session.scalars(select(LeaseResource).where(LeaseResource.lease_id == lease.id)).all():
                card.idle_since = long_ago

    queue.service._write(age)
    queue.cards(2)
    assert queue.service._read(lambda session: session.get(Lease, lease_id).state) in {"HELD", "ACTIVE"}
    # The card the queue keeps for the pair, idle meanwhile, stays its own too.
    assert queue.queue_holds() == {"queue:endpoint-a": 1}


def test_an_agent_sees_the_queue_not_its_leases_and_cannot_pull_its_cards(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(2))
    queue.dispatch()
    mine = queue.rest.get("/api/v2/leases/mine", params={"project": "project-a"}, headers=HEADERS).json()
    assert mine["mine"] == [] and mine["recoverable"] == [] and mine.get("abandoned", []) == []
    assert [job["state"] for job in mine["jobs"]["active"]] == ["running", "queued"]
    view = queue.rest.post("/api/v2/leases/heartbeat", json={"task": "lr-1", "project": "project-a"},
                           headers=HEADERS).json()
    assert view["job"]["state"] == "queued"
    refused = queue.rest.post("/api/v2/leases", json={"project": "project-a", "task": "lr-0"}, headers=HEADERS).json()
    assert refused["error"]["code"] == "task_is_job"
    lease_id = queue.jobs()["lr-0"]["lease_id"]
    pulled = queue.rest.post(f"/api/v2/leases/{lease_id}/release", json={"outcome": "completed"},
                             headers=HEADERS).json()
    assert pulled["error"]["code"] == "held_by_queue"
    reserved = queue.rest.post("/api/v2/leases", json={"project": "serverpilot-queue", "task": "x"},
                               headers=HEADERS).json()
    assert reserved["error"]["code"] == "reserved_project_id"


def test_a_name_in_use_or_a_job_no_server_can_hold_is_refused(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(*sweep(1))
    assert queue.submit(*sweep(1))["error"]["code"] == "task_already_held"
    too_big = queue.submit({"task": "big", "command": "x", "gpu_count": 4})
    assert too_big["error"]["code"] == "gpu_count_too_large"
    backwards = queue.submit({"task": "r", "command": "x", "gpu_count": 2, "max_gpus": 1})
    assert backwards["error"]["code"] == "invalid_gpu_range"


def test_a_job_waits_for_the_jobs_it_names_and_is_skipped_if_one_fails(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(
        {"task": "prep", "command": "python prep.py", "duration_seconds": HOUR},
        {"task": "train", "command": "python train.py", "duration_seconds": HOUR, "after": ["prep"]},
        {"task": "eval", "command": "python eval.py", "duration_seconds": HOUR, "after": ["train"]},
    )
    queue.dispatch()
    jobs = queue.jobs()
    assert (jobs["prep"]["state"], jobs["train"]["state"]) == ("running", "queued")
    assert jobs["train"]["waiting_for"] == ["prep"]
    # Train takes the card prep gives back, so the queue keeps no other idle.
    assert queue.queue_holds() == {}
    queue.fake.exit("prep.py", 0)
    queue.dispatch()
    assert queue.jobs()["train"]["state"] == "running"
    queue.fake.exit("train.py", 1)
    queue.dispatch()
    jobs = queue.jobs()
    assert jobs["train"]["state"] == "failed"
    assert jobs["eval"]["state"] == "skipped" and "train" in jobs["eval"]["end_reason"]


def test_a_job_naming_one_not_handed_over_before_it_is_refused(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    refused = queue.submit(
        {"task": "eval", "command": "x", "after": ["train"]}, {"task": "train", "command": "y"},
    )
    assert refused["error"]["code"] == "unknown_dependency"


def test_a_failed_run_is_queued_again_as_many_times_as_asked(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit({"task": "flaky", "command": "python flaky.py", "duration_seconds": HOUR, "retries": 1})
    queue.dispatch()
    queue.fake.exit("flaky.py", 1)
    queue.dispatch()
    job = queue.jobs()["flaky"]
    assert job["state"] == "running" and job["attempt"] == 2
    runs = queue.fake.started("flaky.py")
    assert len(runs) == 2 and runs[0]["run_dir"] != runs[1]["run_dir"]
    queue.fake.exit("flaky.py", 0)
    queue.dispatch()
    assert queue.jobs()["flaky"]["state"] == "succeeded"


def test_projects_take_turns_in_the_queue(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(3))
    queue.submit({"task": "b-0", "command": "python b.py", "duration_seconds": HOUR}, project="project-b")
    positions = {task: job.get("position") for task, job in queue.jobs().items()}
    assert positions == {"lr-0": 1, "b-0": 2, "lr-1": 3, "lr-2": 4}


def test_capacity_skips_job_details_without_ignoring_the_queue(queue, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(*sweep(2))
    queue.cancel("lr-0")

    def unexpected_views(*args, **kwargs):  # type: ignore[no-untyped-def]
        pytest.fail("capacity should not materialize job views")

    with monkeypatch.context() as patch:
        patch.setattr(queue.service, "_job_views", unexpected_views)
        [capacity] = queue.rest.get("/api/v2/capacity", headers=HEADERS).json()["groups"]
    assert capacity["free"] == 2 and capacity["largest_block"] == 1
    snapshot = queue.rest.get("/api/v2/snapshot", headers=HEADERS).json()["data"]
    current = queue.rest.get("/api/v2/state", headers=HEADERS).json()["data"]["current"]
    for data in (snapshot, current):
        assert [job["state"] for job in data["jobs"]] == ["cancelled", "queued"]


def test_project_status_only_expands_its_live_jobs(queue, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(*sweep(3))
    queue.cancel("lr-0")
    queue.submit({"task": "other", "command": "python other.py"}, project="project-b")
    original = queue.service._job_views
    expanded = []

    def observe(session, now, *, jobs):  # type: ignore[no-untyped-def]
        expanded.extend(job.task_ref for job in jobs)
        return original(session, now, jobs=jobs)

    monkeypatch.setattr(queue.service, "_job_views", observe)
    mine = queue.rest.get("/api/v2/leases/mine", params={"project": "project-a"}, headers=HEADERS).json()
    assert expanded == ["lr-1", "lr-2"]
    assert mine["jobs"]["ended_today"] == {"cancelled": 1}
    assert [entry["position"] for entry in mine["jobs"]["active"]] == [1, 3]


def test_cards_a_server_queue_waits_for_are_kept_for_it(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    held = queue.rest.post("/api/v2/leases", json={"project": "project-b", "task": "hour", "duration_seconds": HOUR},
                           headers=HEADERS).json()
    assert held["lease"]["state"] in {"HELD", "ACTIVE"}
    queue.submit({"task": "pair", "command": "python pair.py", "gpu_count": 2, "duration_seconds": HOUR})
    [capacity] = queue.rest.get("/api/v2/capacity", headers=HEADERS).json()["groups"]
    assert capacity["free"] == 1 and capacity["largest_block"] == 0
    for body in ({"project": "project-b", "task": "open"},
                 {"project": "project-b", "task": "short", "duration_seconds": 60}):
        refused = queue.rest.post("/api/v2/leases", json=body, headers=HEADERS).json()
        assert refused["error"]["code"] == "no_capacity"
        assert refused["error"]["details"]["reason"] == "reserved_for_queue"
    queue.dispatch()
    assert queue.queue_holds() == {"queue:endpoint-a": 1}
    assert queue.jobs()["pair"]["state"] == "queued"

    queue.rest.post(f"/api/v2/leases/{held['lease']['id']}/release", json={"outcome": "completed"}, headers=HEADERS)
    queue.dispatch()
    assert queue.jobs()["pair"]["state"] == "running"
    assert queue.fake.started("pair.py")[0]["devices"] == "0,1"


def test_the_server_carries_on_while_this_mac_is_away(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(*sweep(4))
    host = queue.fake.host()
    began = time.time() - 3600
    host.clock = began
    queue.dispatch()
    assert queue.fake.installs == 1
    queue.fake.away.add("endpoint-a")

    # Away: the server starts the next jobs on the cards the last ones gave back.
    queue.fake.exit("--run 0", 0, at=began + 600)
    host.clock = began + 605
    queue.fake.tick()
    queue.fake.exit("--run 1", 1, at=began + 900)
    host.clock = began + 905
    queue.fake.tick()
    host.clock = None
    assert len(queue.fake.started()) == 4

    queue.dispatch()
    jobs = queue.jobs()
    # This Mac has not heard yet; it says when it last did and why not since.
    assert [jobs[f"lr-{index}"]["state"] for index in range(4)] == ["running", "running", "queued", "queued"]
    assert jobs["lr-2"]["synced_at"] is not None
    error = queue.service._read(lambda session: session.get(ServerQueue, "endpoint-a").sync_error)
    assert "timed out" in error

    queue.fake.away.clear()
    queue.dispatch()
    jobs = queue.jobs()
    assert [jobs[f"lr-{index}"]["state"] for index in range(4)] == ["succeeded", "failed", "running", "running"]
    # When things happened is the server's account, not when this Mac heard.
    assert abs(at(jobs["lr-0"]["started_at"]).timestamp() - began) < 1
    assert abs(at(jobs["lr-0"]["ended_at"]).timestamp() - (began + 600)) < 1
    assert abs(at(jobs["lr-2"]["started_at"]).timestamp() - (began + 605)) < 1
    assert abs(at(jobs["lr-3"]["started_at"]).timestamp() - (began + 905)) < 1
    assert queue.service._read(lambda session: session.get(ServerQueue, "endpoint-a").sync_error) is None
    assert {lease.task_ref for lease in queue.leases()} == {"lr-2", "lr-3"}
    assert queue.fake.installs == 1


def test_an_idle_server_takes_a_job_that_waits_elsewhere(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1, "endpoint-a")
    queue.cards(1, "endpoint-b")
    queue.submit(*sweep(3))
    queue.dispatch()
    jobs = queue.jobs()
    assert {jobs["lr-0"]["server_id"], jobs["lr-1"]["server_id"]} == {"endpoint-a", "endpoint-b"}
    waiting_on = jobs["lr-2"]["server_id"]
    other = "endpoint-b" if waiting_on == "endpoint-a" else "endpoint-a"
    finished_there = "--run 0" if jobs["lr-0"]["server_id"] == other else "--run 1"

    queue.fake.exit(finished_there, 0)
    queue.dispatch(3)
    jobs = queue.jobs()
    assert jobs["lr-2"]["state"] == "running" and jobs["lr-2"]["server_id"] == other
    assert queue.fake.started("--run 2", server=waiting_on) == []
    assert len(queue.fake.started("--run 2", server=other)) == 1


def test_a_job_changed_in_place_reaches_the_server_that_has_it(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(2))
    queue.dispatch()
    replaced = queue.submit({"task": "lr-1", "command": "python train.py --run 1 --fixed", "duration_seconds": HOUR},
                            replace=True)
    assert replaced["replaced"] == ["lr-1"]
    queue.dispatch()
    queue.fake.exit("--run 0", 0)
    queue.dispatch()
    assert queue.jobs()["lr-1"]["state"] == "running"
    (started,) = queue.fake.started("--run 1")
    assert "--fixed" in started["command"]


def test_jobs_the_old_daemon_started_are_watched_by_the_server(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(*sweep(1), {"task": "half", "command": "python half.py", "retries": 0})
    queue.dispatch()
    job_id = queue.jobs()["lr-0"]["job_id"]

    # As the daemon before this left things: its own launch, nothing in a server queue.
    def as_before(session):  # type: ignore[no-untyped-def]
        session.get(Job, job_id).delivered_hash = None
        half = session.scalar(select(Job).where(Job.task_ref == "half"))
        lease = session.get(Lease, half.lease_id)
        lease.state, lease.released_at = "RELEASED", utcnow()
        for card in session.scalars(select(LeaseResource).where(LeaseResource.lease_id == lease.id)).all():
            card.active = False
        half.state, half.pid, half.lease_id, half.delivered_hash, half.started_at = "starting", None, None, None, None

    queue.service._write(as_before)
    root = Path(queue.fake.root("endpoint-a"))
    for folder in ("pending", "running", "done"):
        for item in (root / folder).iterdir():
            item.unlink()
    (run,) = queue.fake.started("--run 0")
    queue.fake.host().alive[run["pid"]] = 5000

    queue.dispatch()
    jobs = queue.jobs()
    assert jobs["lr-0"]["state"] == "running"
    assert jobs["half"]["state"] == "lost" and "stopped while starting" in jobs["half"]["end_reason"]

    # The old launch wrote only the exit code.
    (run["run_dir"] / "exit").write_text("0\n")
    queue.fake.host().alive.pop(run["pid"])
    queue.dispatch()
    assert queue.jobs()["lr-0"]["state"] == "succeeded"


def test_a_job_whose_server_is_gone_fails_instead_of_waiting_forever(queue, admin_actor) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1, "endpoint-b")
    # Nothing is dispatched until the queue runs, so the job is still waiting.
    queue.submit({"task": "pinned", "command": "x", "server_id": "endpoint-b"})
    queue.service.delete_endpoint(admin_actor, "endpoint-b", idempotency_key="delete-endpoint-b")
    queue.dispatch()
    job = queue.jobs()["pinned"]
    assert job["state"] == "failed" and "no longer exists" in job["end_reason"]


def test_a_waiting_job_says_its_server_its_range_and_no_guessed_start(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(8, "endpoint-a")
    queue.cards(4, "endpoint-b")
    queue.submit(
        {"task": "run-a", "command": "python a.py", "gpu_count": 8},
        {"task": "run-b", "command": "python b.py", "gpu_count": 4},
        {"task": "wait-flex", "command": "python c.py", "gpu_count": 4, "max_gpus": 8},
        {"task": "wait-pinned", "command": "python d.py", "gpu_count": 4, "server_id": "endpoint-b"},
    )
    queue.dispatch()
    jobs = queue.jobs()
    assert jobs["wait-flex"]["state"] == "queued"
    # Nothing ahead of it said when it ends, so there is no honest start time.
    assert jobs["wait-flex"]["expected_start"] is None
    assert jobs["wait-flex"]["server_id"] in {"endpoint-a", "endpoint-b"}
    assert jobs["wait-flex"]["max_gpus"] == 8
    assert jobs["wait-pinned"]["server_id"] == "endpoint-b"
    assert "max_gpus" not in jobs["wait-pinned"]

    mine = queue.rest.get("/api/v2/leases/mine", params={"project": "project-a"}, headers=HEADERS).json()
    by_task = {item["task"]: item for item in mine["jobs"]["active"]}
    assert by_task["wait-flex"]["max_gpus"] == 8
    assert by_task["wait-pinned"]["server_id"] == "endpoint-b"


def test_job_progress_file_is_parsed_reported_and_cleared_on_retry(queue) -> None:  # type: ignore[no-untyped-def]
    assert job_runner.parse_progress("1893/2000") == (0.9465, "1893/2000")
    assert job_runner.parse_progress("SERVERPILOT_PROGRESS=1,893 / 2,000 episodes") == (0.9465, "1,893/2,000 episodes")
    assert job_runner.parse_progress("94.7%") == (0.947, None)
    assert job_runner.parse_progress("0.5 half") == (0.5, "half")
    assert job_runner.parse_progress("garbage line") is None

    queue.cards(1)
    queue.submit({"task": "eval", "command": "python eval.py", "retries": 1})
    queue.dispatch()
    (run,) = queue.fake.started("eval.py")
    (run["run_dir"] / "progress").write_text("12/2000\n1893/2000\n")
    queue.dispatch()

    job = queue.jobs()["eval"]
    assert job["progress"] == 0.9465
    assert job["reported_progress"] == 0.9465
    assert job["progress_label"] == "1893/2000"

    mine = queue.rest.get("/api/v2/leases/mine", params={"project": "project-a"}, headers=HEADERS).json()
    assert mine["jobs"]["active"][0]["progress"] == 0.9465
    assert mine["jobs"]["active"][0]["progress_label"] == "1893/2000"

    queue.fake.exit("eval.py", 1)
    queue.dispatch()
    retried = queue.jobs()["eval"]
    assert retried["attempt"] == 2
    assert retried["reported_progress"] is None
    assert retried["progress_label"] is None


def test_stopping_job_on_deleted_server_settles_instead_of_looping(queue, admin_actor) -> None:  # type: ignore[no-untyped-def]
    from serverpilot.models import Endpoint

    queue.cards(1, "endpoint-b")
    queue.submit({"task": "doomed", "command": "python doomed.py", "server_id": "endpoint-b"})
    queue.dispatch()
    assert queue.cancel("doomed")["job"]["state"] == "stopping"

    # Simulate an endpoint row already gone while a stopping job still points at it.
    def drop_endpoint(session):  # type: ignore[no-untyped-def]
        for lease in session.scalars(select(Lease).where(Lease.released_at.is_(None))).all():
            lease.state = "RELEASED"
            lease.released_at = utcnow()
        queue.service._purge_endpoint_restrict_history(session, "endpoint-b", now=utcnow())
        endpoint = session.get(Endpoint, "endpoint-b")
        if endpoint is not None:
            session.delete(endpoint)

    queue.service._write(drop_endpoint)
    queue.dispatch()
    settled = queue.jobs()["doomed"]
    assert settled["state"] == "cancelled"
    assert "no longer exists" in settled["end_reason"]


def test_replace_updates_queued_job_in_place_preserving_position_and_dependents(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    initial = queue.submit(
        {"task": "prep", "command": "python prep.py --sha old", "gpu_count": 2, "duration_seconds": HOUR},
        {"task": "mid", "command": "python mid.py", "gpu_count": 2, "duration_seconds": HOUR},
        {"task": "eval", "command": "python eval.py", "gpu_count": 1, "duration_seconds": HOUR, "after": ["prep"]},
    )
    prep_id = initial["jobs"][0]["job_id"]

    updated = queue.submit(
        {
            "task": "prep",
            "command": "python prep.py --sha new",
            "gpu_count": 1,
            "max_gpus": 2,
            "duration_seconds": 1800,
        },
        replace=True,
    )
    assert updated["replaced"] == ["prep"]
    assert updated["jobs"][0]["job_id"] == prep_id
    assert updated["jobs"][0]["position"] == 1
    assert [row["task"] for row in updated["existing_queued"]] == ["mid", "eval"]

    queue.dispatch()
    jobs = queue.jobs()
    assert jobs["prep"]["state"] == "running"
    assert jobs["eval"]["state"] == "queued" and jobs["eval"]["waiting_for"] == ["prep"]
    assert len(queue.fake.started("--sha new")) == 1
    assert queue.fake.started("--sha old") == []

    queue.fake.exit("--sha new", 0)
    queue.dispatch()
    assert queue.jobs()["prep"]["state"] == "succeeded"
    assert queue.jobs()["eval"]["state"] in {"queued", "running"}
    assert queue.jobs()["eval"]["waiting_for"] == []


def test_replace_refuses_running_job_and_invalid_dependency_order(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(
        {"task": "first", "command": "python a.py", "duration_seconds": HOUR},
        {"task": "second", "command": "python b.py", "duration_seconds": HOUR},
        {"task": "third", "command": "python c.py", "duration_seconds": HOUR},
    )
    queue.dispatch()
    assert queue.jobs()["first"]["state"] == "running"

    running_refusal = queue.submit(
        {"task": "first", "command": "python a.py --v2", "duration_seconds": HOUR},
        replace=True,
    )
    assert running_refusal["error"]["code"] == "task_already_held"
    assert running_refusal["error"]["details"]["existing"] == [
        {"task": "first", "kind": "job", "state": "running"}
    ]

    self_dep = queue.submit(
        {"task": "second", "command": "python b.py --v2", "after": ["second"]},
        replace=True,
    )
    assert self_dep["error"]["code"] == "unknown_dependency"

    later_dep = queue.submit(
        {"task": "second", "command": "python b.py --v2", "after": ["third"]},
        replace=True,
    )
    assert later_dep["error"]["code"] == "unknown_dependency"


def test_replace_after_a_failed_attempt_starts_a_new_run_directory(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit({"task": "flaky", "command": "python flaky.py --v1", "retries": 1})

    def one_attempt_behind(session):  # type: ignore[no-untyped-def]
        session.scalar(select(Job).where(Job.task_ref == "flaky")).attempts = 1

    queue.service._write(one_attempt_behind)
    replaced = queue.submit({"task": "flaky", "command": "python flaky.py --v2", "retries": 1}, replace=True)
    assert replaced["replaced"] == ["flaky"]
    queue.dispatch()
    (first,) = queue.fake.started("--v2")
    assert first["run_dir"].name.endswith("-2")
    queue.fake.exit("--v2", 1)
    queue.dispatch()
    runs = queue.fake.started("--v2")
    assert [run["run_dir"].name[-2:] for run in runs] == ["-2", "-3"]
    assert queue.jobs()["flaky"]["state"] == "running"


def test_duplicate_command_is_refused_across_calls_but_allowed_on_other_server_or_stopping(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1, "endpoint-a")
    queue.cards(1, "endpoint-b")
    queue.submit({"task": "run-1", "command": "python train.py --sha abc", "cwd": "/srv/work"})

    dup = queue.submit({"task": "run-2", "command": "  python train.py --sha abc\n", "cwd": "/srv/work/"})
    assert dup["error"]["code"] == "duplicate_command"
    assert dup["error"]["details"]["duplicates"] == [
        {"task": "run-2", "existing_task": "run-1", "existing_state": "queued"}
    ]

    # Updating run-1 in place with the same command (e.g. changing duration) is allowed.
    updated = queue.submit(
        {"task": "run-1", "command": "python train.py --sha abc", "cwd": "/srv/work", "duration_seconds": 7200},
        replace=True,
    )
    assert updated["replaced"] == ["run-1"]

    # Explicit different server pin is not treated as a duplicate of an unpinned job.
    pinned = queue.submit(
        {"task": "run-b", "command": "python train.py --sha abc", "cwd": "/srv/work", "server_id": "endpoint-b"}
    )
    assert pinned["jobs"][0]["task"] == "run-b"
    assert [row["task"] for row in pinned["existing_queued"]] == ["run-1"]

    # Once a running job enters stopping, queueing its replacement under a new name is allowed.
    queue.dispatch()
    assert queue.jobs()["run-1"]["state"] == "running"
    assert queue.cancel("run-1")["job"]["state"] == "stopping"
    requeued = queue.submit({"task": "run-1-retry", "command": "python train.py --sha abc", "cwd": "/srv/work"})
    assert requeued["jobs"][0]["task"] == "run-1-retry"


def test_queue_views_expose_command_summary_and_full_command(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    long_cmd = "set -euo pipefail\nCHECKOUT=/srv/sha12345\n" + ("echo step && " * 30) + "python run.py"
    queue.submit({"task": "long-job", "command": long_cmd, "cwd": "/srv/work", "duration_seconds": 1800})

    mine = queue.rest.get("/api/v2/leases/mine", params={"project": "project-a"}, headers=HEADERS).json()
    active = mine["jobs"]["active"][0]
    assert "\n" not in active["command"]
    assert active["command"].startswith("set -euo pipefail CHECKOUT=/srv/sha12345")
    assert active["command"].endswith("…")
    assert len(active["command"]) <= 240
    assert active["cwd"] == "/srv/work"
    assert active["duration_seconds"] == 1800

    detail = queue.rest.post(
        "/api/v2/leases/heartbeat", json={"task": "long-job", "project": "project-a"}, headers=HEADERS
    ).json()
    assert detail["job"]["command"] == long_cmd
    assert detail["job"]["cwd"] == "/srv/work"


def test_an_unknown_time_from_the_server_is_never_in_the_future(queue) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    assert queue.service._remote_time(now.timestamp() + 3600, now) == now
    assert queue.service._remote_time("garbage", now) == now


@pytest.fixture
def admin_actor(queue):  # type: ignore[no-untyped-def]
    return queue.service.local_actor("claude-code")
