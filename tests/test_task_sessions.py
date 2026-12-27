"""The agent surface over real REST: identity, recovery, resizing, refusals."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from serverpilot.models import Actor, AgentSession, Lease, Project, TelemetryCurrent
from serverpilot.timeutil import utcnow
from tests.helpers import age_out_processes, observation, process_for_gpu


class Agent:
    def __init__(self, rest: TestClient, session_id: str, client: str = "claude-code", project: str = "storyboard") -> None:
        self.rest = rest
        self.project = project
        self.headers = {"X-ServerPilot-Actor": client, "X-ServerPilot-Session": session_id}
        opened = rest.post("/api/v2/sessions", headers=self.headers, json={
            "session_id": session_id, "client": client, "project": project,
        })
        assert opened.status_code == 200, opened.text

    def post(self, path: str, body: dict, *, expect: int = 200) -> dict:
        if path.startswith("/api/v2/leases/"):
            body = {"project": self.project, **body}
        response = self.rest.post(path, json=body, headers=self.headers)
        assert response.status_code == expect, response.text
        return response.json()

    def apply(self, task: str = "train", gpu_count: int = 1, **extra) -> dict:  # type: ignore[no-untyped-def]
        expect = extra.pop("expect", 200)
        return self.post("/api/v2/leases", {
            "project": self.project, "task": task, "duration_seconds": 3600,
            "gpu_count": gpu_count, **extra,
        }, expect=expect)


@pytest.fixture()
def rest(build_app):  # type: ignore[no-untyped-def]
    app = build_app("sessions")
    client = TestClient(app)
    client.service = app.state.service  # type: ignore[attr-defined]
    return client


def test_a_repeated_apply_is_the_same_lease(rest) -> None:  # type: ignore[no-untyped-def]
    rest.service.ingest_observation(observation(count=2))
    agent = Agent(rest, "session-one")
    first = agent.apply()
    # A task keeps its cards until it says otherwise, however long it runs.
    assert first["lease"]["expires_at"] is None
    assert first["lease"]["task_ref"] == "train"
    again = agent.apply()
    assert again["existing"] is True
    assert again["lease"]["id"] == first["lease"]["id"]
    refused = agent.apply(gpu_count=2, expect=409)
    assert refused["error"]["code"] == "task_already_held"


def test_sessions_of_one_project_share_its_tasks(rest) -> None:  # type: ignore[no-untyped-def]
    rest.service.ingest_observation(observation(count=2))
    coordinator, worker = Agent(rest, "session-lead"), Agent(rest, "session-worker")
    lease_id = coordinator.apply()["lease"]["id"]

    assert worker.apply()["lease"]["id"] == lease_id
    assert worker.post(f"/api/v2/leases/{lease_id}/heartbeat", {})["lease_id"] == lease_id
    grown = worker.post(f"/api/v2/leases/{lease_id}/resize", {"gpu_count": 2, "expected_epoch": 0})
    assert grown["resource_epoch"] == 1
    assert worker.post(f"/api/v2/leases/{lease_id}/release", {"expected_epoch": 1})["lease"]["state"] == "RELEASED"


def test_another_project_cannot_touch_a_lease_until_it_takes_over(rest) -> None:  # type: ignore[no-untyped-def]
    rest.service.ingest_observation(observation(count=2))
    old, new = Agent(rest, "session-old"), Agent(rest, "session-new", project="worldmodel")
    lease_id = old.apply()["lease"]["id"]

    assert new.post(f"/api/v2/leases/{lease_id}/heartbeat", {}, expect=403)["error"]["code"] == "lease_forbidden"
    assert new.post(f"/api/v2/leases/{lease_id}/release", {"expected_epoch": 0}, expect=403)

    import dataclasses

    new_actor = dataclasses.replace(
        rest.service.local_actor(new.headers["X-ServerPilot-Actor"]),
        session_id=new.headers["X-ServerPilot-Session"],
        session_project="worldmodel",
    )
    taken = rest.service.take_over_lease(
        new_actor,
        lease_id=lease_id,
        task=None,
        project_id="worldmodel",
        reason="接手",
        force=True,
    )
    assert taken["lease"]["id"] == lease_id
    assert new.post(f"/api/v2/leases/{lease_id}/heartbeat", {})["changes"][-1]["action"] == "taken_over"
    assert old.post(f"/api/v2/leases/{lease_id}/heartbeat", {}, expect=409)["error"]["code"] == "lease_taken_over"


def test_status_finds_the_lease_by_task_after_a_restart(rest) -> None:  # type: ignore[no-untyped-def]
    rest.service.ingest_observation(observation(count=1))
    agent = Agent(rest, "session-one")
    lease_id = agent.apply()["lease"]["id"]
    view = rest.get("/api/v2/leases/status", headers=agent.headers,
                    params={"task": "train", "project": "storyboard"}).json()
    assert view["lease_id"] == lease_id
    assert view["servers"] == ["endpoint-a"]


def test_cards_can_be_added_on_this_server_and_returned(rest) -> None:  # type: ignore[no-untyped-def]
    rest.service.ingest_observation(observation(count=3))
    agent = Agent(rest, "session-one")
    lease = agent.apply()["lease"]
    grown = agent.post(f"/api/v2/leases/{lease['id']}/resize", {"gpu_count": 3, "expected_epoch": 0})
    assert len(grown["added_gpu_ids"]) == 2
    assert grown["resource_epoch"] == 1
    assert grown["lease"]["resources"][0]["cuda_visible_devices"] == "0,1,2"

    stale = agent.post(f"/api/v2/leases/{lease['id']}/resize", {"gpu_count": 4, "expected_epoch": 0}, expect=409)
    assert stale["error"]["code"] == "epoch_conflict"

    shrunk = agent.post(f"/api/v2/leases/{lease['id']}/release", {"gpu_ids": grown["added_gpu_ids"][:1], "expected_epoch": 1})
    assert shrunk["resource_epoch"] == 2
    assert len(shrunk["lease"]["resources"][0]["cuda_visible_devices"].split(",")) == 2


def test_a_lease_can_reach_a_second_server_and_gives_both_entries(rest) -> None:  # type: ignore[no-untyped-def]
    rest.service.ingest_observation(observation("endpoint-a", count=1))
    rest.service.ingest_observation(observation("endpoint-b", count=2))
    agent = Agent(rest, "session-one")
    lease = agent.apply(server_id="endpoint-a")["lease"]

    # By default a lease grows only where it already is, and this one is full
    # for good there: the refusal says so and names where it looked.
    refused = agent.post(f"/api/v2/leases/{lease['id']}/resize", {"gpu_count": 2, "expected_epoch": 0}, expect=409)
    assert refused["error"]["code"] == "gpu_count_too_large"
    assert refused["error"]["details"]["grows_on"] == ["endpoint-a"]

    grown = agent.post(f"/api/v2/leases/{lease['id']}/resize", {"gpu_count": 3, "expected_epoch": 0, "server_id": "endpoint-b"})
    hosts = {item["endpoint"]["id"] for item in grown["lease"]["resources"]}
    assert hosts == {"endpoint-a", "endpoint-b"}


def test_a_card_with_a_process_cannot_be_returned(rest) -> None:  # type: ignore[no-untyped-def]
    rest.service.ingest_observation(observation(count=2))
    agent = Agent(rest, "session-one")
    lease = agent.apply(gpu_count=2)["lease"]
    gpu_id = lease["resources"][0]["gpus"][0]["id"]
    uuid = lease["resources"][0]["gpus"][0]["gpu_uuid"]
    rest.service.ingest_observation(observation(count=2, processes=[process_for_gpu(uuid)]))
    refused = agent.post(f"/api/v2/leases/{lease['id']}/release", {"gpu_ids": [gpu_id], "expected_epoch": 0}, expect=409)
    assert refused["error"]["code"] == "card_in_use"
    assert len(agent.post(f"/api/v2/leases/{lease['id']}/heartbeat", {})["changes"]) == 0


def test_no_capacity_says_what_to_do_next(rest) -> None:  # type: ignore[no-untyped-def]
    rest.service.ingest_observation(observation("endpoint-a", count=1))
    first, second = Agent(rest, "session-one"), Agent(rest, "session-two")
    first.apply(task="running", server_id="endpoint-a")
    details = second.apply(task="waiting", expect=409)["error"]["details"]
    assert details["reason"] == "cards_busy"
    assert details["needed"] == 1
    assert details["eta"] is not None
    assert details["eta_basis"] == "declared_durations"
    assert 54 <= details["retry_after_seconds"] <= 1980


def test_pulse_is_small_and_moves_with_the_state(rest) -> None:  # type: ignore[no-untyped-def]
    before = rest.get("/api/v2/pulse").json()
    rest.service.ingest_observation(observation(count=1))
    Agent(rest, "session-one").apply()
    after = rest.get("/api/v2/pulse").json()
    assert after["revision"] > before["revision"]
    assert len(rest.get("/api/v2/pulse").content) < 200


def test_every_route_is_health_or_v2(build_app) -> None:  # type: ignore[no-untyped-def]
    paths = {route.path for route in build_app("routes").routes if hasattr(route, "methods")}
    served = {path for path in paths if not path.startswith(("/docs", "/redoc", "/openapi"))}
    assert served
    assert all(path.startswith(("/health/", "/api/v2/")) for path in served), sorted(served)


def test_unregistered_status_preserves_heartbeat_and_change_cursor(rest):
    rest.service.ingest_observation(observation(count=2))
    agent = Agent(rest, "session-one")
    lease_id = agent.apply()["lease"]["id"]
    agent.post(f"/api/v2/leases/{lease_id}/resize", {"gpu_count": 2, "expected_epoch": 0})

    def persisted(session):
        lease = session.get(Lease, lease_id)
        return lease.last_heartbeat_at, lease.agent_seen_audit_id, session.get(AgentSession, "new-session")

    before = rest.service._read(persisted)
    headers = {"X-ServerPilot-Actor": "new-agent", "X-ServerPilot-Session": "new-session"}
    for target in ({"task": "train"}, {"run": lease_id}):
        response = rest.get("/api/v2/leases/status", headers=headers, params={"project": agent.project, **target})
        assert response.status_code == 200
        assert response.json()["changes"][-1]["action"] == "resized"
        assert response.json()["resource_epoch"] == 1
    assert rest.service._read(persisted) == before
    assert rest.service._read(lambda session: session.get(Actor, "new-agent")) is None
    other = Agent(rest, "new-session", client="new-agent")
    resumed = other.post(f"/api/v2/leases/{lease_id}/resume", {})
    assert resumed["changes"][-1]["action"] == "resized"
    assert resumed["lease"]["id"] == lease_id
    assert rest.service._read(persisted)[0] > before[0]
    assert other.post(f"/api/v2/leases/{lease_id}/heartbeat", {})["changes"] == []


def test_preview_respects_joint_host_constraints_and_does_not_allocate(rest):
    rest.service.ingest_observation(observation(count=4, host={"memory_available_mib": 512}))
    rest.service.ingest_observation(observation("endpoint-b", count=4, host={"cpu_count": 8}))
    args = {"project": "new-project", "gpu_count": 4, "min_available_memory_mib": 1024}
    before = rest.service.pulse()
    path = "/api/v2/leases/preview"
    ok = rest.get(path, params=args)
    assert ok.status_code == 200 and ok.json()["server_id"] == "endpoint-b"
    unavailable = rest.get(path, params={**args, "min_available_cpu_cores": 16}).json()["error"]
    assert unavailable["details"]["reason"] == "insufficient_host_resources"
    impossible = rest.get(path, params={**args, "gpu_count": 8}).json()["error"]
    assert impossible["code"] == "gpu_count_too_large" and impossible["details"]["largest_server"] == 4
    assert rest.service.pulse() == before
    assert rest.service._read(lambda session: session.get(Project, "new-project")) is None
    actual = rest.post("/api/v2/leases", json={**args, "task": "check"}).json()["lease"]
    assert actual["resources"][0]["endpoint"]["id"] == ok.json()["server_id"]


def test_unobserved_server_is_unknown_not_physically_empty(rest):
    args = {"project": "project-a", "server_id": "endpoint-a", "gpu_count": 8}
    preview = rest.get("/api/v2/leases/preview", params=args)
    claim = rest.post("/api/v2/leases", json={**args, "task": "train"})
    for response in (preview, claim):
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "no_capacity"
        assert response.json()["error"]["details"]["reason"] == "unknown_capacity"


def test_release_all_requires_current_idle_evidence_and_an_exact_set(rest):
    rest.service.ingest_observation(observation(count=2))
    agent = Agent(rest, "first-window")
    lease = agent.apply(gpu_count=2)["lease"]
    path = f"/api/v2/leases/{lease['id']}/release"
    gpu = lease["resources"][0]["gpus"][0]
    refused = agent.post(path, {"gpu_ids": [gpu["id"], gpu["gpu_uuid"]], "expected_epoch": 0}, expect=422)
    assert refused["error"]["code"] == "duplicate_gpu"

    def stale(session):
        session.get(TelemetryCurrent, gpu["id"]).observed_at = utcnow() - timedelta(days=1)

    rest.service._write(stale)
    assert agent.post(path, {"expected_epoch": 0}, expect=409)["error"]["code"] == "observation_required"
    rest.service.ingest_observation(observation(count=2, processes=[process_for_gpu(gpu["gpu_uuid"])]))
    assert agent.post(path, {"expected_epoch": 0}, expect=409)["error"]["code"] == "card_in_use"
    rest.service.ingest_observation(observation(count=2))
    assert agent.post(path, {"expected_epoch": 0}, expect=409)["error"]["code"] == "card_in_use"
    age_out_processes(rest.service)
    rest.service.ingest_observation(observation(count=2))
    assert agent.post(path, {"expected_epoch": 0})["ended"]
    replacement = agent.apply(gpu_count=2)["lease"]["id"]
    assert agent.post(path, {"expected_epoch": 0})["lease"]["id"] != replacement
    for action in ("resume", "heartbeat", "stop"):
        body = {"expected_epoch": 0, "expected_process_keys": []} if action == "stop" else {}
        agent.post(f"/api/v2/leases/{lease['id']}/{action}", body, expect=409)
    assert agent.apply(gpu_count=2)["lease"]["id"] == replacement


@pytest.mark.parametrize("outcome", ["stopped", "failed", "missing"])
def test_stop_checks_observed_epoch_and_never_repeats_a_signal(build_app, monkeypatch, outcome):
    class Collector:
        control_dir = None

        async def collect_selected(self, service, endpoints):
            return {}

    app = build_app("explicit-stop", collector=Collector())
    rest = TestClient(app)
    service = app.state.service
    service.ingest_observation(observation(count=2))
    agent = Agent(rest, "session-one")
    lease = agent.apply()["lease"]
    run = lease["id"]
    agent.post(f"/api/v2/leases/{run}/resize", {"gpu_count": 2, "expected_epoch": 0})
    gpu = lease["resources"][0]["gpus"][0]
    service.ingest_observation(observation(count=2, processes=[process_for_gpu(gpu["gpu_uuid"])]))
    signals = []

    async def stop(endpoint, plan, *, run):
        signals.extend(item.pid for item in plan.seen)
        return [] if outcome == "missing" else [{"pid": 1234, "result": outcome}]

    monkeypatch.setattr("serverpilot.api.stop_processes", stop)
    path = f"/api/v2/leases/{run}/stop"
    current = rest.get("/api/v2/leases/status", params={"project": agent.project, "run": run}).json()
    keys = current["lease"]["process_keys"]
    assert len(keys) == 1
    decision = {"expected_epoch": 1, "expected_process_keys": keys}
    assert agent.post(path, {**decision, "expected_epoch": 0}, expect=409)["error"]["code"] == "epoch_conflict"
    wrong = Agent(rest, "session-two", project="other")
    assert wrong.post(path, decision, expect=403)["error"]["code"] == "lease_forbidden"
    stale = rest.post(f"/api/v2/operator/leases/{run}/release", headers={
        "X-ServerPilot-Client": "desktop-app", "Idempotency-Key": "old-dialog",
    }, json={"reason": "release", "expected_epoch": 0})
    assert stale.json()["error"]["code"] == "epoch_conflict"
    idle_only = rest.post(f"/api/v2/operator/leases/{run}/release", headers={
        "X-ServerPilot-Client": "desktop-app", "Idempotency-Key": "was-idle",
    }, json={"reason": "release", "expected_epoch": 1, "expected_process_keys": []})
    assert idle_only.json()["error"]["code"] == "process_set_changed"
    different = agent.post(path, {**decision, "expected_process_keys": ["different"]}, expect=409)
    assert different["error"]["code"] == "process_set_changed"
    assert not signals
    if outcome == "stopped":
        assert agent.post(path, decision)["ended"]
        assert agent.post(path, decision)["ended"]
    else:
        assert agent.post(path, decision, expect=409)["error"]["code"] == "process_stop_unconfirmed"
        assert agent.post(path, decision, expect=409)["error"]["code"] == "lease_return_pending"
        response = rest.get("/api/v2/leases/status", params={"project": agent.project, "run": run})
        assert response.json()["return_pending"] and response.json()["gpu_count"] == 2
        age_out_processes(service)
        service.ingest_observation(observation(count=2))
        assert agent.post(path, decision)["recovered_after_interruption"]
    assert signals == [1234]
