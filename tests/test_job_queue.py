"""The job queue end to end: submit, start on free cards, watch, return the cards.

The server is a fake that answers the dispatcher's three fixed commands the way
a Linux host would; nothing here reaches SSH or a GPU.
"""

from __future__ import annotations

import asyncio
import base64
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from serverpilot import job_runner
from serverpilot.adapters import RawSSHResult
from serverpilot.models import Lease, LeaseResource
from serverpilot.timeutil import utcnow
from tests.helpers import observation

HEADERS = {"X-ServerPilot-Actor": "claude-code"}
HOUR = 3600


class FakeServer:
    """A Linux host as the three job commands see it."""

    def __init__(self) -> None:
        self.boot = "boot-1"
        self.jobs: dict[str, dict] = {}
        self.signals: list[tuple[int, str]] = []
        self.refuse_launch = False
        self._pid = 1000

    def started(self, task_fragment: str = "") -> list[dict]:
        return [job for job in self.jobs.values() if task_fragment in job["command"]]

    def exit(self, command_fragment: str, code: int) -> None:
        for job in self.jobs.values():
            if command_fragment in job["command"]:
                job["exit"] = code

    async def run(self, endpoint, command: str) -> RawSSHResult:  # type: ignore[no-untyped-def]
        if command.startswith("set -e"):
            if self.refuse_launch:
                return RawSSHResult(1, "", "cd: /missing: No such file or directory")
            job_id = re.search(r'jobs/([0-9a-f-]+)"', command).group(1)
            self._pid += 1
            self.jobs[job_id] = {
                "pid": self._pid, "server": endpoint.id, "exit": None, "gone": False,
                "progress": None,
                "devices": re.search(r"CUDA_VISIBLE_DEVICES=(\S+)", command).group(1),
                "count": int(re.search(r"SERVERPILOT_GPU_COUNT=(\d+)", command).group(1)),
                "command": base64.b64decode(re.search(r"printf '%s' (\S+) \| base64", command).group(1)).decode(),
            }
            return RawSSHResult(0, f"pid {self._pid}\nboot {self.boot}\nstart 5000\nlog /srv/logs/{job_id}.log\n", "")
        if '/pid ]; then' in command:
            run_id = re.search(r'jobs/([0-9a-f-]+)"', command).group(1)
            job = self.jobs.get(run_id)
            if job is None:
                return RawSSHResult(0, f"boot {self.boot}\n", "")
            return RawSSHResult(0, f"boot {self.boot}\npid {job['pid']}\nstart 5000\nlog /srv/logs/{run_id}.log\n", "")
        if "kill -" in command:
            signal, pid = re.search(r"kill -(\w+) -- -(\d+)", command).groups()
            target = next(job for job in self.jobs.values() if job["pid"] == int(pid))
            if target["gone"] or target["exit"] is not None:
                return RawSSHResult(0, "gone\n", "")
            self.signals.append((int(pid), signal))
            target["gone"] = True
            return RawSSHResult(0, "sent\n", "")
        lines = [f"boot {self.boot}"]
        for job_id in re.findall(r'jobs/([0-9a-f-]+)"/exit \]', command):
            job = self.jobs[job_id]
            if job["exit"] is not None:
                lines.append(f"exit {job_id} {job['exit']}")
            elif job["gone"]:
                lines.append(f"gone {job_id}")
            else:
                lines.append(f"alive {job_id} 5000")
                if job.get("progress") is not None:
                    lines.append(f"progress {job_id} {job['progress']}")
        return RawSSHResult(0, "\n".join(lines) + "\n", "")


@pytest.fixture
def queue(build_app, monkeypatch):  # type: ignore[no-untyped-def]
    app = build_app("jobs")
    server = FakeServer()
    app.state.job_command_runner = server.run
    monkeypatch.setattr(job_runner, "TERM_GRACE_SECONDS", 0)
    loop = asyncio.new_event_loop()

    class Queue:
        service = app.state.service
        rest = TestClient(app)
        fake = server

        def cards(self, count: int, endpoint: str = "endpoint-a") -> None:
            self.service.ingest_observation(observation(endpoint, count=count))

        def submit(self, *jobs: dict, project: str = "project-a", replace: bool = False) -> dict:
            body: dict = {"project": project, "jobs": list(jobs)}
            if replace:
                body["replace"] = True
            return self.rest.post("/api/v2/jobs", json=body, headers=HEADERS).json()

        def dispatch(self) -> None:
            loop.run_until_complete(app.state.dispatch_jobs())

        def jobs(self) -> dict[str, dict]:
            listed = self.rest.get("/api/v2/jobs", headers=HEADERS).json()["jobs"]
            return {job["task"]: job for job in listed}

        def cancel(self, task: str) -> dict:
            return self.rest.post("/api/v2/jobs/cancel", json={"project": "project-a", "task": task}, headers=HEADERS).json()

    yield Queue()
    loop.close()


def sweep(count: int, **extra) -> list[dict]:  # type: ignore[no-untyped-def]
    return [{"task": f"lr-{index}", "command": f"python train.py --run {index}", "duration_seconds": HOUR, **extra}
            for index in range(count)]


def test_single_card_jobs_run_side_by_side_and_the_next_takes_a_freed_card(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    submitted = queue.submit(*sweep(3))
    assert [job["state"] for job in submitted["jobs"]] == ["queued"] * 3

    queue.dispatch()
    jobs = queue.jobs()
    assert [jobs[f"lr-{index}"]["state"] for index in range(3)] == ["running", "running", "queued"]
    assert sorted(job["devices"] for job in queue.fake.started()) == ["0", "1"]
    assert jobs["lr-2"]["position"] == 1
    assert jobs["lr-2"]["expected_start"] is not None

    queue.fake.exit("--run 0", 0)
    queue.dispatch()
    jobs = queue.jobs()
    assert jobs["lr-0"]["state"] == "succeeded" and jobs["lr-0"]["progress"] == 1.0
    assert jobs["lr-2"]["state"] == "running"
    released = queue.service._read(lambda session: session.get(Lease, jobs["lr-0"]["lease_id"]).state)
    assert released == "RELEASED"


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


def test_cancelling_a_queued_job_drops_it_and_a_running_one_is_stopped(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(2))
    queue.dispatch()
    assert queue.cancel("lr-1")["job"]["state"] == "cancelled"
    assert queue.cancel("lr-0")["job"]["state"] == "stopping"
    queue.dispatch()
    jobs = queue.jobs()
    assert jobs["lr-0"]["state"] == "cancelled"
    assert queue.fake.signals == [(queue.fake.started("--run 0")[0]["pid"], "TERM")]


def test_a_job_that_cannot_start_fails_and_gives_its_cards_back(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.fake.refuse_launch = True
    queue.submit(*sweep(1))
    queue.dispatch()
    job = queue.jobs()["lr-0"]
    assert job["state"] == "failed" and "could not be started" in job["end_reason"]
    assert queue.service._read(lambda session: session.get(Lease, job["lease_id"]).state) == "RELEASED"


def test_a_reboot_loses_the_job(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(1))
    queue.dispatch()
    queue.fake.boot = "boot-2"
    queue.dispatch()
    assert queue.jobs()["lr-0"]["state"] == "lost"


def test_a_job_still_loading_is_never_reclaimed_as_idle(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(1))
    queue.dispatch()
    lease_id = queue.jobs()["lr-0"]["lease_id"]
    long_ago = utcnow() - timedelta(hours=3)

    def age(session):  # type: ignore[no-untyped-def]
        session.get(Lease, lease_id).last_heartbeat_at = long_ago
        for card in session.scalars(select(LeaseResource).where(LeaseResource.lease_id == lease_id)).all():
            card.idle_since = long_ago

    queue.service._write(age)
    queue.cards(1)
    assert queue.service._read(lambda session: session.get(Lease, lease_id).state) in {"HELD", "ACTIVE"}


def test_an_agent_sees_the_queue_not_the_jobs_leases(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(2))
    queue.dispatch()
    mine = queue.rest.get("/api/v2/leases/mine", params={"project": "project-a"}, headers=HEADERS).json()
    assert mine["mine"] == [] and mine["recoverable"] == []
    assert [job["state"] for job in mine["jobs"]["active"]] == ["running", "queued"]
    view = queue.rest.post("/api/v2/leases/heartbeat", json={"task": "lr-1", "project": "project-a"},
                           headers=HEADERS).json()
    assert view["job"]["state"] == "queued"
    refused = queue.rest.post("/api/v2/leases", json={"project": "project-a", "task": "lr-0"}, headers=HEADERS).json()
    assert refused["error"]["code"] == "task_is_job"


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
    assert len(queue.fake.started("flaky.py")) == 2
    for run in queue.fake.started("flaky.py"):
        run["exit"] = 0
    queue.dispatch()
    assert queue.jobs()["flaky"]["state"] == "succeeded"


def test_projects_take_turns_in_the_queue(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit(*sweep(3))
    queue.submit({"task": "b-0", "command": "python b.py", "duration_seconds": HOUR}, project="project-b")
    positions = {task: job.get("position") for task, job in queue.jobs().items()}
    assert positions == {"lr-0": 1, "b-0": 2, "lr-1": 3, "lr-2": 4}


def test_a_claim_outside_the_queue_leaves_a_waiting_job_its_cards(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    held = queue.rest.post("/api/v2/leases", json={"project": "project-b", "task": "hour", "duration_seconds": HOUR},
                           headers=HEADERS).json()
    assert held["lease"]["state"] in {"HELD", "ACTIVE"}
    queue.submit({"task": "pair", "command": "python pair.py", "gpu_count": 2, "duration_seconds": HOUR})
    open_ended = queue.rest.post("/api/v2/leases", json={"project": "project-b", "task": "open"}, headers=HEADERS).json()
    assert open_ended["error"]["code"] == "no_capacity"
    assert open_ended["error"]["details"]["reason"] == "reserved_for_queue"
    short = queue.rest.post("/api/v2/leases", json={"project": "project-b", "task": "short", "duration_seconds": 1800},
                            headers=HEADERS).json()
    assert short["lease"]["state"] in {"HELD", "ACTIVE"}


def test_a_job_caught_mid_start_is_taken_back_or_put_back_in_line(queue, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    queue.cards(2)
    queue.submit(*sweep(2))
    real_launch = job_runner.launch

    async def stopped_mid_start(run, endpoint, **job):  # type: ignore[no-untyped-def]
        if "--run 0" in job["command"]:
            await real_launch(run, endpoint, **job)
        raise asyncio.CancelledError

    monkeypatch.setattr(job_runner, "launch", stopped_mid_start)
    with pytest.raises(asyncio.CancelledError):
        queue.dispatch()
    monkeypatch.setattr(job_runner, "launch", real_launch)
    assert queue.jobs()["lr-0"]["state"] == "starting"
    queue.dispatch()
    jobs = queue.jobs()
    # lr-0 reached the server and is taken back; lr-1 never did and starts now.
    assert jobs["lr-0"]["state"] == "running"
    assert jobs["lr-1"]["state"] == "running"
    assert len(queue.fake.started("--run 0")) == 1


def test_the_mac_stays_awake_only_while_jobs_are_in_play() -> None:
    from serverpilot.sleep_guard import SleepGuard

    spawned: list[list[str]] = []

    class Process:
        def __init__(self, argv, **_kwargs):  # type: ignore[no-untyped-def]
            spawned.append(argv)
            self.ended = False

        def poll(self):  # type: ignore[no-untyped-def]
            return 0 if self.ended else None

        def terminate(self) -> None:
            self.ended = True

    guard = SleepGuard(spawn=Process, platform="darwin")
    guard.hold(True)
    guard.hold(True)
    assert len(spawned) == 1 and spawned[0][:2] == ["/usr/bin/caffeinate", "-i"]
    guard.hold(False)
    assert not guard.holding
    SleepGuard(spawn=Process, platform="linux").hold(True)
    assert len(spawned) == 1


def test_a_job_whose_server_is_gone_fails_instead_of_waiting_forever(queue, admin_actor) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1, "endpoint-b")
    # Nothing is dispatched until the queue runs, so the job is still waiting.
    queue.submit({"task": "pinned", "command": "x", "server_id": "endpoint-b"})
    queue.service.delete_endpoint(admin_actor, "endpoint-b", idempotency_key="delete-endpoint-b")
    queue.dispatch()
    job = queue.jobs()["pinned"]
    assert job["state"] == "failed" and "no longer exists" in job["end_reason"]


def test_unscheduled_flexible_queued_job_exposes_range_and_no_speculative_server(queue) -> None:  # type: ignore[no-untyped-def]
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
    assert jobs["wait-flex"]["expected_start"] is None
    assert jobs["wait-flex"]["server_id"] is None
    assert jobs["wait-flex"]["max_gpus"] == 8
    assert jobs["wait-pinned"]["server_id"] == "endpoint-b"
    assert "max_gpus" not in jobs["wait-pinned"]

    mine = queue.rest.get("/api/v2/leases/mine", params={"project": "project-a"}, headers=HEADERS).json()
    by_task = {item["task"]: item for item in mine["jobs"]["active"]}
    assert by_task["wait-flex"]["max_gpus"] == 8
    assert "server_id" not in by_task["wait-flex"]
    assert by_task["wait-pinned"]["server_id"] == "endpoint-b"


def test_job_progress_file_is_parsed_reported_and_cleared_on_retry(queue) -> None:  # type: ignore[no-untyped-def]
    assert job_runner.parse_progress("1893/2000") == (0.9465, "1893/2000")
    assert job_runner.parse_progress("SERVERPILOT_PROGRESS=1,893 / 2,000 episodes") == (0.9465, "1,893/2,000 episodes")
    assert job_runner.parse_progress("94.7%") == (0.947, None)
    assert job_runner.parse_progress("0.5 half") == (0.5, "half")
    assert job_runner.parse_progress("garbage line") is None

    cmd = job_runner.launch_command(
        job_id="run-1", task="eval", command="echo hi", cwd="/tmp", visible_devices="0", gpu_count=1,
    )
    assert 'SERVERPILOT_PROGRESS_FILE="$d/progress"' in cmd

    queue.cards(1)
    queue.submit({"task": "eval", "command": "python eval.py", "retries": 1})
    queue.dispatch()
    queue.fake.started("eval.py")[0]["progress"] = "1893/2000"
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


def test_unpinned_queued_job_does_not_block_explicit_server_when_another_host_fits(queue) -> None:  # type: ignore[no-untyped-def]
    from serverpilot.models import Endpoint

    queue.cards(4, "endpoint-a")
    queue.cards(4, "endpoint-b")
    # Register a third host so the predecessor runs there while both endpoint-a
    # and endpoint-b stay equally free when the dependent 4-GPU job is planned.
    # Tie-breaking places the unpinned dependent job on endpoint-a even though
    # endpoint-b is equally free.
    def add_third_endpoint(session):  # type: ignore[no-untyped-def]
        base = session.get(Endpoint, "endpoint-a")
        assert base is not None
        now = utcnow()
        session.add(
            Endpoint(
                id="endpoint-c",
                host="10.0.0.3",
                port=22,
                ssh_user=base.ssh_user,
                workspace_path=base.workspace_path,
                observation_profile=base.observation_profile,
                labels_json="[]",
                created_at=now,
                updated_at=now,
            )
        )

    queue.service._write(add_third_endpoint)
    queue.cards(1, "endpoint-c")
    queue.submit(
        {"task": "prep", "command": "python prep.py", "gpu_count": 1, "server_id": "endpoint-c",
         "duration_seconds": HOUR},
        {"task": "after-prep", "command": "python train.py", "gpu_count": 4,
         "duration_seconds": HOUR, "after": ["prep"]},
    )
    queue.dispatch()
    assert queue.jobs()["after-prep"]["server_id"] == "endpoint-a"

    # An open-ended claim pinned to endpoint-a succeeds because after-prep moves
    # cleanly to endpoint-b at the exact same expected_start.
    first = queue.rest.post(
        "/api/v2/leases",
        json={"project": "project-b", "task": "claim-a", "gpu_count": 4, "server_id": "endpoint-a"},
        headers=HEADERS,
    ).json()
    assert first["lease"]["state"] in {"HELD", "ACTIVE"}
    assert queue.jobs()["after-prep"]["server_id"] == "endpoint-b"

    # A second open-ended claim on endpoint-b would truly delay after-prep, so
    # it is still held back for the queue.
    second = queue.rest.post(
        "/api/v2/leases",
        json={"project": "project-b", "task": "claim-b", "gpu_count": 4, "server_id": "endpoint-b"},
        headers=HEADERS,
    ).json()
    assert second["error"]["code"] == "no_capacity"
    assert second["error"]["details"]["reason"] == "reserved_for_queue"


def test_stopping_job_on_deleted_server_settles_instead_of_looping(queue, admin_actor) -> None:  # type: ignore[no-untyped-def]
    from serverpilot.models import Endpoint, Job

    queue.cards(1, "endpoint-b")
    queue.submit({"task": "doomed", "command": "python doomed.py", "server_id": "endpoint-b"})
    queue.dispatch()
    assert queue.cancel("doomed")["job"]["state"] == "stopping"

    # Simulate an endpoint row already gone while a stopping job still points at it.
    def drop_endpoint(session):  # type: ignore[no-untyped-def]
        job = session.scalar(select(Job).where(Job.task_ref == "doomed"))
        assert job is not None
        lease = session.get(Lease, job.lease_id)
        if lease is not None:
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
    assert queue.jobs()["eval"]["state"] == "queued" or queue.jobs()["eval"]["state"] == "running"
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


def test_replace_on_retrying_queued_job_keeps_run_id_monotonic(queue) -> None:  # type: ignore[no-untyped-def]
    queue.cards(1)
    queue.submit({"task": "flaky", "command": "python flaky.py --v1", "retries": 1})
    queue.dispatch()
    first_run_ids = set(queue.fake.jobs)
    queue.fake.exit("--v1", 1)
    # After failure with retries=1, it re-queues and immediately restarts in the same
    # dispatch pass unless cards are busy; occupy the card first so it stays queued.
    queue.service.ingest_observation(observation("endpoint-a", count=1))
    # Force a clean fail -> queued state by stopping dispatch between watch and start.
    queue.service.finish_job(queue.jobs()["flaky"]["job_id"], "failed", reason="boom", exit_code=1)
    assert queue.jobs()["flaky"]["state"] == "queued"

    replaced = queue.submit(
        {"task": "flaky", "command": "python flaky.py --v2", "retries": 1},
        replace=True,
    )
    assert replaced["replaced"] == ["flaky"]
    queue.dispatch()
    new_run_ids = set(queue.fake.jobs) - first_run_ids
    assert len(new_run_ids) == 1
    assert len(queue.fake.started("--v2")) == 1
    # Replaced job still honors its requested retry count without colliding on run dirs.
    queue.fake.exit("--v2", 1)
    queue.dispatch()
    assert len(queue.fake.started("--v2")) == 2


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


@pytest.fixture
def admin_actor(queue):  # type: ignore[no-untyped-def]
    return queue.service.local_actor("claude-code")
