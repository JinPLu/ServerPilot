"""A grant belongs to one project, across all windows and offline servers."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from serverpilot.config import InventoryConfig, ServerGroupConfig
from serverpilot.models import Project
from serverpilot.schemas import RequestCreate, ServerGroupUpdate
from serverpilot.service import BrokerError
from serverpilot.timeutil import utcnow
from tests.test_job_queue import HEADERS
from tests.test_job_queue import queue as queue
from tests.test_mcp_workflows import agent, register
from tests.test_mcp_workflows import sandbox as sandbox


@pytest.fixture
def inventory(inventory: InventoryConfig) -> InventoryConfig:
    inventory.server_groups = [
        ServerGroupConfig(id="pool-a", display_name="Training", workspace_path="/train"),
        ServerGroupConfig(id="pool-b", display_name="Testing", workspace_path="/test"),
    ]
    for endpoint in inventory.endpoints:
        endpoint.server_group_id = "pool-a"
    return inventory


def status(queue, project="project-a") -> dict:
    response = queue.rest.get("/api/v2/projects", params={"project": project}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()["projects"][0]


def delegate(queue, *, revision=0, limit=2, expect=200, **changes) -> dict:
    body = {
        "action": "set", "project": "project-a", "expected_revision": revision,
        "groups": ["Training"], "max_gpus": limit, "allow_queue": True, **changes,
    }
    response = queue.rest.post("/api/v2/projects", json=body, headers=HEADERS)
    assert response.status_code == expect, response.text
    return response.json()


def clear(queue, revision=1) -> dict:
    response = queue.rest.post("/api/v2/projects", json={
        "action": "clear", "project": "project-a", "expected_revision": revision,
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


def job(task: str, gpu_count=1, server="endpoint-a", **extra) -> dict:
    return {
        "task": task, "command": f"run {task}", "server_id": server,
        "server_group_id": "pool-a", "gpu_count": gpu_count, **extra,
    }


def request(task: str, count=1, group="pool-a", **kwargs) -> RequestCreate:
    return RequestCreate(
        project_id="project-a", task_ref=task, purpose=task, **kwargs,
        constraints={"gpu_count": count, "server_group_ids": [group]},
    )


def claim(queue, task="interactive", **kwargs) -> dict:
    return queue.service.create_request(
        queue.service.local_actor(task), request(task, **kwargs), idempotency_key=task,
    )


def test_project_reads_no_registration_normalized_names_replay_and_edit_conflicts(queue):
    assert status(queue, "WorldModel")["state"] == "none"
    assert queue.service._read(lambda session: session.get(Project, "worldmodel")) is None
    saved = delegate(queue, project="WorldModel")
    assert saved == status(queue, "worldmodel") == delegate(queue, project="WorldModel")
    assert saved["revision"] == 1 and saved["state"] == "active"
    conflict = delegate(queue, project="WorldModel", limit=5, expect=409)
    assert conflict["error"]["code"] == "project_changed"
    assert conflict["error"]["details"]["current"] == saved
    changed = delegate(queue, project="WorldModel", revision=1, limit=5)
    assert changed["revision"] == 2 and changed["max_gpus"] == 5
    assert "worldmodel" in {row["project"] for row in queue.rest.get("/api/v2/projects").json()["projects"]}


def test_project_validates_names_versions_and_expiry(queue):
    assert delegate(queue, groups=[], expect=422)["error"]["code"] == "validation_error"
    assert delegate(queue, groups=["no-such-group"], expect=404)["error"]["code"] == "server_group_not_found"
    assert delegate(queue, group_versions={"Training": "stale"}, expect=409)["error"]["code"] == "state_changed"
    assert delegate(queue, expires_at="2030-01-01T00:00:00", expect=422)["error"]["code"] == "validation_error"
    old = (utcnow() - timedelta(hours=1)).isoformat()
    assert delegate(queue, expires_at=old, expect=422)["error"]["code"] == "project_expired"
    assert status(queue)["revision"] == 0


def test_project_scope_survives_group_rename_and_refuses_outside_queue(queue):
    queue.cards(2)
    delegate(queue, allow_queue=False)
    actor = queue.service.local_actor("editor")
    queue.service.update_server_group(
        actor, "pool-a", ServerGroupUpdate(display_name="Research"), idempotency_key="name",
    )
    assert status(queue)["groups"] == ["Research"]
    assert queue.submit(job("hold"))["error"]["code"] == "project_queue_disabled"
    with pytest.raises(BrokerError) as denied:
        claim(queue, group="pool-b", authorized_once=True)
    assert denied.value.code == "project_scope"
    assert claim(queue)["lease"]["project_id"] == "project-a"


def test_interactive_previews_and_parallel_windows_share_budget(queue):
    queue.cards(4)
    delegate(queue, limit=2)

    def attempt(task):
        try:
            return claim(queue, task, count=2)["lease"]["project_id"]
        except BrokerError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, ["window-a", "window-b"])) == ["project-a", "project_quota"]
    assert status(queue)["used_gpus"] == 2
    with pytest.raises(BrokerError) as preview:
        queue.service.preview_request(request("new"))
    assert preview.value.code == "project_quota"
    assert preview.value.details["available_gpus"] == 0


def test_queued_minimum_and_once_cannot_bypass_active_quota(queue):
    queue.cards(8)
    delegate(queue, limit=2)
    assert queue.submit(job("too-big", 4))["error"]["code"] == "project_quota"
    response = queue.rest.post("/api/v2/jobs", json={
        "project": "project-a", "jobs": [job("bypass")], "authorized_once": True,
    }, headers=HEADERS)
    assert response.json()["error"]["code"] == "project_active"
    assert queue.submit(job("elastic", max_gpus=8))["jobs"]
    assert status(queue)["used_gpus"] == 0
    queue.dispatch()
    assert [run["count"] for run in queue.fake.started()] == [2]
    assert status(queue)["used_gpus"] == 2


def test_offline_reservation_survives_lost_ack_and_becomes_one_running_charge(queue):
    queue.cards(4)
    queue.cards(4, "endpoint-b")
    delegate(queue, limit=2)
    assert queue.submit(job("first", 2), job("next", 2, after=["first"]))["jobs"]
    queue.fake.away.add("endpoint-a")
    queue.dispatch()
    view = status(queue)
    assert view["used_gpus"] == 2 and all(item["pending"] for item in view["queued"])
    with pytest.raises(BrokerError) as denied:
        claim(queue)
    assert denied.value.code == "project_quota"
    queue.fake.away.clear()
    queue.dispatch()
    assert status(queue)["used_gpus"] == 2
    assert all(not item["pending"] for item in status(queue)["queued"])
    queue.fake.exit("first", 0)
    queue.fake.tick()
    assert [run["command"] for run in queue.fake.started()] == ["run first", "run next"]
    assert status(queue)["used_gpus"] == 2
    queue.dispatch()
    assert status(queue)["used_gpus"] == 2
    queue.fake.exit("next", 0)
    queue.dispatch()
    assert status(queue)["used_gpus"] == 0


def test_two_servers_cannot_spend_the_same_offline_budget(queue):
    queue.cards(2)
    queue.cards(2, "endpoint-b")
    delegate(queue)
    assert queue.submit(job("alpha", 2), job("beta", 2, server="endpoint-b"))["jobs"]
    assert queue.service.queue_growth("endpoint-a") + queue.service.queue_growth("endpoint-b") == 2
    queue.dispatch(2)
    started = queue.fake.started()
    assert len(started) == 1
    assert status(queue)["used_gpus"] == 2
    waiting = next(row for row in queue.jobs().values() if row["state"] == "queued")
    assert waiting["blocked_by"] == "project_quota" and waiting["expected_start"] is None
    queue.fake.exit(started[0]["command"], 0)
    queue.dispatch(3)
    assert len(queue.fake.started()) == 2 and status(queue)["used_gpus"] == 2


def test_revocation_waits_for_ack_and_cannot_stop_a_running_job(queue):
    queue.cards(2)
    delegate(queue, limit=1)
    assert queue.submit(job("first"), job("waiting"))["jobs"]
    queue.dispatch()
    revoked = clear(queue)
    assert revoked["state"] == "cleared" and revoked == clear(queue)
    assert all(item["pending"] for item in revoked["queued"])
    queue.fake.away.add("endpoint-a")
    queue.dispatch()
    assert all(item["pending"] for item in status(queue)["queued"])
    queue.fake.away.clear()
    queue.dispatch()
    assert all(not item["pending"] for item in status(queue)["queued"])
    assert queue.fake.host().signals == []
    assert queue.jobs()["first"]["state"] == "running"
    queue.fake.exit("first", 0)
    queue.fake.tick()
    queue.dispatch()
    assert queue.jobs()["waiting"]["blocked_by"] == "project_cleared"
    assert len(queue.fake.started()) == 1 and status(queue)["used_gpus"] == 0
    assert queue.submit(job("unapproved"))["error"]["code"] == "project_cleared"
    response = queue.rest.post("/api/v2/jobs", json={
        "project": "project-a", "jobs": [job("specific")], "authorized_once": True,
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    queue.dispatch()
    assert [run["command"] for run in queue.fake.started()] == ["run first", "run specific"]


def test_expiry_holds_on_remote_and_does_not_end_running_work(queue, monkeypatch):
    queue.cards(2)
    deadline = utcnow() + timedelta(hours=2)
    delegate(queue, limit=1, expires_at=deadline.isoformat())
    assert queue.submit(job("first"), job("waiting"))["jobs"]
    queue.dispatch()
    queue.fake.host().clock = deadline.timestamp() + 1
    queue.fake.exit("first", 0)
    queue.fake.tick()
    assert len(queue.fake.started()) == 1 and not queue.fake.host().signals
    monkeypatch.setattr("serverpilot.service.utcnow", lambda: deadline + timedelta(seconds=1))
    assert status(queue)["state"] == "expired"
    assert queue.submit(job("later"))["error"]["code"] == "project_expired"
    with pytest.raises(BrokerError) as error:
        claim(queue)
    assert error.value.code == "project_expired"


def test_two_real_rest_sessions_and_resize_cannot_grow_past_revocation(queue):
    queue.cards(4)
    delegate(queue)
    first = {**HEADERS, "X-ServerPilot-Session": "window-first"}
    second = {**HEADERS, "X-ServerPilot-Session": "window-second"}
    for headers in (first, second):
        opened = queue.rest.post("/api/v2/sessions", headers=headers, json={
            "session_id": headers["X-ServerPilot-Session"], "client": "agent", "project": "project-a",
        })
        assert opened.status_code == 200
    request = {"project": "project-a", "server_group_id": "pool-a", "task": "interactive"}
    applied = queue.rest.post("/api/v2/leases", headers=first, json=request)
    assert applied.status_code == 200, applied.text
    lease = applied.json()["lease"]
    path = f"/api/v2/leases/{lease['id']}"
    change = {"project": "project-a", "expected_epoch": lease["resource_epoch"]}
    over = queue.rest.post(path + "/resize", headers=second, json={**change, "gpu_count": 3})
    assert over.json()["error"]["code"] == "project_quota"
    other = queue.rest.post("/api/v2/leases", headers=second, json={**request, "task": "other"})
    assert other.status_code == 200
    assert status(queue)["used_gpus"] == 2
    clear(queue)
    blocked = queue.rest.post("/api/v2/leases", headers=second, json={**request, "task": "new"})
    assert blocked.json()["error"]["code"] == "project_cleared"
    allowed = queue.rest.post("/api/v2/leases", headers=second, json={
        **request, "task": "new", "authorized_once": True,
    })
    assert allowed.status_code == 200, allowed.text
    assert status(queue)["used_gpus"] == 3
    release = queue.rest.post(path + "/release", headers=first, json=change)
    assert release.status_code == 200, release.text
    assert status(queue)["used_gpus"] == 2


def test_partial_cards_do_not_use_budget_before_an_offline_job_fits(queue):
    queue.cards(4)
    queue.cards(4, "endpoint-b")
    # Other work occupies two cards on the target server.
    other = request("outside", count=2)
    other.project_id = "project-b"
    other.constraints.endpoint_ids = ["endpoint-a"]
    queue.service.create_request(queue.service.local_actor("other"), other, idempotency_key="outside")
    delegate(queue, limit=4)
    assert queue.submit(job("all", 4))["jobs"]
    queue.dispatch()
    assert not queue.fake.started() and status(queue)["used_gpus"] == 0
    assert claim(queue, count=4)["lease"]["project_id"] == "project-a"
    queue.dispatch()
    assert status(queue)["used_gpus"] == 4
    assert queue.jobs()["all"]["blocked_by"] == "project_quota"


def test_queued_work_is_not_handed_off_after_revocation(queue):
    queue.cards(2)
    delegate(queue)
    queue.submit(job("not-sent"))
    clear(queue)
    queue.dispatch(2)
    assert not queue.fake.started()
    assert not queue.queue_holds()
    assert status(queue)["queued"][0]["blocked_by"] == "project_cleared"
    assert queue.service.queue_payload("endpoint-a")["payload"]["put"] == []
    delegate(queue, revision=2)
    queue.dispatch()
    assert [row["command"] for row in queue.fake.started()] == ["run not-sent"]


def test_waiting_pinned_job_does_not_block_a_ready_sibling_server(queue):
    queue.cards(2)
    queue.cards(2, "endpoint-b")
    other = request("outside", count=2)
    other.project_id = "project-b"
    other.constraints.endpoint_ids = ["endpoint-a"]
    queue.service.create_request(queue.service.local_actor("other"), other, idempotency_key="outside")
    delegate(queue)
    assert queue.submit(job("busy", 2), job("ready", 2, server="endpoint-b"))["jobs"]
    queue.dispatch()
    assert [row["command"] for row in queue.fake.started()] == ["run ready"]
    assert status(queue)["used_gpus"] == 2


def test_rest_writers_use_the_same_canonical_project_as_mcp(queue):
    queue.cards(2)
    delegate(queue, limit=1, allow_queue=False)
    response = queue.rest.post("/api/v2/jobs", json={
        "project": "Project-A", "jobs": [job("cannot-run")],
    }, headers=HEADERS)
    assert response.json()["error"]["code"] == "project_queue_disabled"
    response = queue.rest.post("/api/v2/leases", json={
        "project": "Project-A", "task": "too-many", "server_group_id": "pool-a", "gpu_count": 2,
    }, headers=HEADERS)
    assert response.json()["error"]["code"] == "project_quota"


def test_reduction_has_no_effect_on_an_old_receipt_and_never_reuses_unconfirmed_budget(queue):
    queue.cards(3)
    delegate(queue, limit=2)
    assert queue.submit(job("single"), job("next", 2, after=["single"]))["jobs"]
    queue.dispatch()
    assert status(queue)["used_gpus"] == 2 and queue.jobs()["next"]["offline_ready"]
    old = queue.service.queue_payload("endpoint-a")
    delegate(queue, revision=1, limit=1)
    assert queue.jobs()["next"]["wait_reason"] == "project_quota"
    assert not queue.jobs()["next"]["offline_ready"]
    reduced = queue.service.queue_payload("endpoint-a")
    assert reduced["payload"]["limits"]["project-a"]["max_gpus"] == 1
    assert old["payload"]["limits_version"] != reduced["payload"]["limits_version"]
    queue.service.apply_queue_reply("endpoint-a", old, {
        "limits_ack": old["payload"]["limits_version"],
        "cards": [card["uuid"] for card in old["payload"]["cards"]],
    })
    assert status(queue)["used_gpus"] == 2
    queue.dispatch()
    assert status(queue)["used_gpus"] == 1
    assert queue.fake.host().signals == []


def test_two_stdio_clients_revoke_offline_then_grant_one_only(sandbox):
    async def run():
        _, _, app, fake = sandbox
        async with agent(sandbox) as producer, agent(sandbox) as reviewer:
            server = await register(producer)
            grant = await producer(
                "project", action="set", project="lab", groups=["百舸"], revision=0,
                max_gpus=2, allow_queue=True,
            )
            jobs = [
                {"task": name, "command": f"run {name}", "group": "百舸", "gpu_count": 2}
                for name in ["first", "paused", "explicit"]
            ]
            batch = await producer("queue", jobs=jobs[:2])
            second = batch["jobs"][1]["run"]
            await app.state.dispatch_jobs()
            assert (await reviewer("status"))["delegation"]["used_gpus"] == 2
            denied = await reviewer("allocate", task="extra", group="百舸", refused=True)
            assert denied["error"]["code"] == "project_quota"
            fake.away.add(server)
            cleared = await reviewer(
                "project", action="clear", project="lab", revision=grant["delegation"]["revision"],
            )
            assert all(item["pending"] for item in cleared["delegation"]["queued"])
            await app.state.dispatch_jobs()
            paused = (await producer("status", run=second))["job"]
            assert paused["wait_reason"] == "project_cleared" and not paused["offline_ready"]
            fake.away.clear()
            await app.state.dispatch_jobs()
            assert not any(item["pending"] for item in (await producer("status"))["delegation"]["queued"])
            assert not fake.host(server).signals
            await producer("queue", jobs=jobs[2:], refused=True)
            await producer("queue", jobs=jobs[2:], authorized_once=True)
            await app.state.dispatch_jobs()
            assert [row["command"] for row in fake.started()] == ["run first", "run explicit"]

    asyncio.run(run())
