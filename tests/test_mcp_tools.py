"""The eight agent tools, end to end, and what each one costs to call."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from serverpilot import mcp_server
from serverpilot.agent_contract import AGENT_TOOLS, CARD_STATUS_BY_STATE, render_mcp_instructions
from serverpilot.client import BrokerClientError
from serverpilot.models import GPUDevice, Lease, LeaseResource
from serverpilot.timeutil import utcnow
from tests.helpers import observation, process_for_gpu, tools


def size(reply: dict) -> int:
    return len(json.dumps(reply, ensure_ascii=False, separators=(",", ":")))


def fleet(service, endpoints=("endpoint-a", "endpoint-b"), count=8) -> None:  # type: ignore[no-untyped-def]
    for endpoint_id in endpoints:
        service.ingest_observation(observation(endpoint_id, count=count))


def test_the_tools_are_the_ones_the_contract_names() -> None:
    assert {tool.name for tool in AGENT_TOOLS} == set(mcp_server.ROUTINE_MCP_TOOL_NAMES)


def test_apply_tells_the_agent_how_to_enter_without_assembling_anything(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    reply = tools.allocate(task="train", gpu_count=2)
    assert reply["ok"] is True
    server = reply["servers"][0]
    assert server["env"] == {"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": "0,1"}
    assert [card["selector"] for card in server["cards"]] == [0, 1]
    assert reply["heartbeat_within_seconds"] == mcp_agent.inventory.idle_lease_reclaim_seconds
    assert server["ssh"]


def test_apply_and_the_task_view_say_which_cards_the_task_got(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    cards = tools.allocate(task="train", gpu_count=2)["servers"][0]["cards"]
    assert [(card["name"], card["vram_mib"]) for card in cards] == [("Test GPU", 100_000)] * 2
    assert tools.status(task="train")["gpus"] == [{"name": "Test GPU", "vram_mib": 100_000, "count": 2}]


def test_a_server_with_two_models_says_which_selector_is_which(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    sample = observation("endpoint-a", count=3)
    sample.nodes[0].gpus[2].name, sample.nodes[0].gpus[2].total_vram_mib = "Other GPU", 24_576
    mcp_agent.ingest_observation(sample)
    reply = tools.allocate(task="train", gpu_count=3)
    assert reply["ok"], reply
    assert [(card["selector"], card["name"]) for card in reply["servers"][0]["cards"]] == [
        (0, "Test GPU"), (1, "Test GPU"), (2, "Other GPU")]
    assert sorted(tools.status(task="train")["gpus"], key=lambda item: item["count"]) == [
        {"name": "Other GPU", "vram_mib": 24_576, "count": 1},
        {"name": "Test GPU", "vram_mib": 100_000, "count": 2},
    ]


def test_a_queue_is_one_call_and_cancellation_targets_a_specific_attempt(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    queued = tools.queue(jobs=[
        mcp_server.QueuedJob(task=f"lr-{index}", command="python train.py", duration_seconds=3600) for index in range(3)
    ])
    assert queued["ok"], queued
    assert [job["state"] for job in queued["jobs"]] == ["queued"] * 3
    assert [job["task"] for job in tools.status()["jobs"]["active"]] == ["lr-0", "lr-1", "lr-2"]
    assert tools.status(task="lr-1")["job"]["position"] == 2
    assert tools.status(task="lr-1")["job"]["command"] == "python train.py"
    target = queued["jobs"][2]
    run = target["run"]
    assert tools.status(run=run)["job"]["task"] == "lr-2"
    assert not tools.release(run=run)["ok"]
    assert tools.status(run=run)["job"]["state"] == "queued"
    result = tools.task_control(
        action="cancel_waiting", run=run, version=target["version"], attempt=target["attempt"],
    )
    assert result["job"]["state"] == "cancelled"
    refused = tools.allocate(task="lr-0")["error"]
    assert refused["code"] == "task_is_job" and refused["next"]["tool"] == "status"


def test_queue_supports_in_place_replace_dedup_command_visibility_and_cancelled_outcome(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    first = tools.queue(jobs=[
        mcp_server.QueuedJob(task="exp-1", command="python train.py --sha old", cwd="/srv/work", duration_seconds=3600),
    ])
    assert first["ok"] is True
    assert "existing_queued" not in first

    # Duplicate tasks must lead back to the original run for inspection.
    held = tools.queue(jobs=[
        mcp_server.QueuedJob(task="exp-1", command="python train.py --sha new", cwd="/srv/work", duration_seconds=3600),
    ])["error"]
    assert held["code"] == "task_already_held"
    assert held["next"] == {"tool": "status", "args": {"task": "exp-1"}}

    # Re-submitting the same command under a different name is blocked with guidance to inspect/update.
    dup = tools.queue(jobs=[
        mcp_server.QueuedJob(task="exp-1-v2", command="python train.py --sha old", cwd="/srv/work", duration_seconds=3600),
    ])["error"]
    assert dup["code"] == "duplicate_command"
    assert dup["next"]["tool"] == "status"
    assert dup["next"]["args"] == {"task": "exp-1"}

    # Both status() and status(task) expose command/cwd so stale jobs are visible.
    listed = tools.status()["jobs"]["active"][0]
    assert listed["command"] == "python train.py --sha old"
    assert listed["cwd"] == "/srv/work"
    single = tools.status(task="exp-1")["job"]
    assert single["command"] == "python train.py --sha old"
    assert single["duration_seconds"] == 3600

    # Replace and cancellation both target one attempt. A stale copy cannot cancel an edit.
    reference = {key: single[key] for key in ("run", "attempt", "version")}
    updated = tools.queue(
        jobs=[mcp_server.QueuedJob(
            task="exp-1", command="python train.py --sha new", cwd="/srv/work",
            duration_seconds=5400, **reference,
        )],
        action="replace",
    )
    assert updated["ok"] is True
    assert updated["replaced"] == ["exp-1"]
    assert tools.task_control(action="cancel_waiting", **reference)["error"]["code"] == "job_changed"
    assert tools.status(task="exp-1")["job"]["command"] == "python train.py --sha new"

    # Queueing another job surfaces existing_queued so the agent remembers earlier waiting work.
    added = tools.queue(jobs=[
        mcp_server.QueuedJob(task="exp-2", command="python eval.py --sha new", cwd="/srv/work", duration_seconds=1800),
    ])
    assert added["ok"] is True
    assert [row["task"] for row in added["existing_queued"]] == ["exp-1"]
    assert added["existing_queued"][0]["command"] == "python train.py --sha new"
    assert "existing_queued" in added["next"]

    current = tools.status(task="exp-1")["job"]
    cancelled = tools.task_control(
        action="cancel_waiting", run=current["run"], attempt=current["attempt"], version=current["version"],
    )
    assert cancelled["ok"] is True
    assert cancelled["job"]["state"] == "cancelled"

    applied = tools.allocate(task="interactive", duration_seconds=600)
    assert applied["ok"] is True
    released = tools.release(run=applied["run"], version=applied["version"], outcome="abandoned")
    assert released["ok"] is True and released["ended"] is True
    assert tools.status(task="interactive")["ended"]["reason"] == "workload_abandoned"


def test_a_direct_lease_can_be_recovered_after_context_loss(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    lease_id = tools.allocate(task="train", gpu_count=2)["run"]
    assert [item["run"] for item in tools.status()["mine"]] == [lease_id]
    again = tools.allocate(action="resume", run=lease_id)
    assert again["existing"] is True
    assert again["servers"][0]["env"]["CUDA_VISIBLE_DEVICES"] == "0,1"


def test_telemetry_reports_the_holders_cards_and_a_tuning_summary(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    applied = tools.allocate(task="train", gpu_count=2)
    uuids = [card["gpu_id"] for card in applied["servers"][0]["cards"]]
    mcp_agent.ingest_observation(observation(count=2, processes=[process_for_gpu(uuid) for uuid in uuids]))
    telemetry = tools.status(task="train", telemetry=True)["telemetry"]
    assert len(telemetry["cards"]) == 2
    assert telemetry["summary"]["recent_average"]["min_memory_free_mib"] is not None


def test_only_explicit_heartbeat_updates_task_liveness(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    lease_id = tools.allocate(task="train")["run"]
    old = utcnow() - timedelta(hours=1)

    def age(session):  # type: ignore[no-untyped-def]
        session.get(Lease, lease_id).last_heartbeat_at = old

    mcp_agent._write(age)
    read = lambda: mcp_agent._read(lambda session: session.get(Lease, lease_id).last_heartbeat_at)  # noqa: E731
    before = read()
    tools.status()
    assert read() == before
    assert tools.status(task="train")["run"] == lease_id
    assert tools.status(run=lease_id)["task"] == "train"
    assert read() == before
    assert tools.allocate(action="heartbeat", run=lease_id)["ok"]
    assert read() > before


def test_a_group_says_which_cards_it_has(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    assert tools.status()["groups"][0]["gpus"] == ["Test GPU"]


def test_no_capacity_is_an_answer_with_a_next_move(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    tools.allocate(task="first")
    reply = tools.allocate(task="second")
    assert reply["ok"] is False
    error = reply["error"]
    assert error["code"] == "no_capacity"
    assert error["retryable"] is True
    assert error["retry_after_seconds"] >= 54
    assert error["details"]["reason"] == "cards_busy"


def test_a_repeated_task_returns_its_lease(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    first = tools.allocate(task="train")
    again = tools.allocate(task="train")
    assert again["run"] == first["run"]
    assert again["existing"] is True


def test_a_task_view_carries_its_current_epoch(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    applied = tools.allocate(task="train")
    assert tools.status(task="train")["version"] == 0
    assert tools.allocate(
        action="resize", run=applied["run"], version=applied["version"], gpu_count=2,
    )["ok"]
    assert tools.status(task="train")["version"] == 1
    stale = tools.release(run=applied["run"], version=applied["version"])
    assert stale["error"]["code"] == "epoch_conflict"
    assert tools.status(task="train")["gpu_count"] == 2


def test_a_different_count_is_refused_unless_it_is_meant(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 3)
    tools.allocate(task="train")
    error = tools.allocate(task="train", gpu_count=2)["error"]
    assert error["code"] == "task_already_held"
    assert error["next"]["tool"] == "status"
    assert tools.status(task="train")["gpu_count"] == 1


def test_a_task_grows_and_returns_cards(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 3)
    applied = tools.allocate(task="train")
    grown = tools.allocate(action="resize", run=applied["run"], version=applied["version"], gpu_count=3)
    assert grown["restart_required"] is True
    assert grown["servers"][0]["env"]["CUDA_VISIBLE_DEVICES"] == "0,1,2"
    third = grown["servers"][0]["cards"][2]["gpu_id"]
    returned = tools.release(run=grown["run"], version=grown["version"], gpu_ids=[third])
    assert returned["removed"] == [third]
    assert returned["servers"][0]["env"]["CUDA_VISIBLE_DEVICES"] == "0,1"
    assert tools.status(task="train")["changes"][-1]["removed"] == [third]


def test_a_smaller_count_gives_up_idle_cards_and_never_a_busy_one(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    mcp_agent.ingest_observation(observation(count=3))
    applied = tools.allocate(task="train", gpu_count=3)
    cards = applied["servers"][0]["cards"]
    busy = [process_for_gpu(card["gpu_id"]) for card in cards[:2]]
    mcp_agent.ingest_observation(observation(count=3, processes=busy))
    reference = {"run": applied["run"], "version": applied["version"]}
    assert tools.allocate(action="resize", gpu_count=1, **reference)["error"]["code"] == "card_in_use"
    assert tools.release(**reference)["error"]["code"] == "card_in_use"
    assert tools.status(run=applied["run"])["gpu_count"] == 3
    shrunk = tools.allocate(action="resize", gpu_count=2, **reference)
    assert {card["gpu_id"] for card in shrunk["servers"][0]["cards"]} == {cards[0]["gpu_id"], cards[1]["gpu_id"]}


def test_a_run_reference_resolves_the_right_task(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    applied = tools.allocate(task="train")
    assert tools.status(run=applied["run"])["task"] == "train"
    assert tools.release(run=applied["run"], version=applied["version"])["ended"] is True


def test_returning_every_card_ends_the_task(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    applied = tools.allocate(task="train")
    card = applied["servers"][0]["cards"][0]["gpu_id"]
    assert tools.release(run=applied["run"], version=applied["version"], gpu_ids=[card])["ended"] is True


def test_a_reclaim_reaches_the_holder_on_its_next_heartbeat(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    mcp_agent.ingest_observation(observation(count=2))
    lease_id = tools.allocate(task="train", gpu_count=2)["run"]
    cards = mcp_agent._read(lambda session: [
        session.get(GPUDevice, card.gpu_id)
        for card in session.scalars(select(LeaseResource).where(LeaseResource.lease_id == lease_id)).all()
    ])
    busy, idle = cards
    mcp_agent.ingest_observation(observation(count=2, processes=[process_for_gpu(busy.gpu_uuid)]))

    def age(session):  # type: ignore[no-untyped-def]
        card = session.scalar(select(LeaseResource).where(LeaseResource.gpu_id == idle.id))
        card.idle_since = utcnow() - timedelta(seconds=mcp_agent.inventory.idle_card_reclaim_seconds + 5)

    mcp_agent._write(age)
    # Checking in does not keep a card beside working ones: that takes asking for it.
    assert tools.allocate(action="heartbeat", run=lease_id)["ok"]
    mcp_agent.ingest_observation(observation(count=2, processes=[process_for_gpu(busy.gpu_uuid)]))

    view = tools.status(task="train")
    assert view["changes"][0]["action"] == "idle_gpu_reclaimed"
    assert view["gpu_count"] == 1
    assert tools.status(task="train")["changes"] == view["changes"]
    assert tools.allocate(action="heartbeat", run=lease_id)["ok"]
    assert tools.status(task="train")["changes"] == []


def test_asking_again_keeps_idle_cards_for_a_while(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    mcp_agent.ingest_observation(observation(count=2))
    cards = tools.allocate(task="train", gpu_count=2)["servers"][0]["cards"]
    busy, idle = cards
    processes = [process_for_gpu(busy["gpu_id"])]
    mcp_agent.ingest_observation(observation(count=2, processes=processes))
    window = mcp_agent.inventory.idle_card_reclaim_seconds

    def age(seconds: int) -> None:
        def write(session):  # type: ignore[no-untyped-def]
            session.scalar(select(LeaseResource).where(
                LeaseResource.gpu_id.like(f"%{idle['gpu_id']}")
            )).idle_since = utcnow() - timedelta(seconds=seconds)

        mcp_agent._write(write)

    age(window - 5)
    tools.allocate(task="train", gpu_count=2)
    age(window + 5)
    mcp_agent.ingest_observation(observation(count=2, processes=processes))
    assert tools.status(task="train")["gpu_count"] == 2


def test_a_finished_task_says_how_it_ended(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    applied = tools.allocate(task="train")
    released = tools.release(run=applied["run"], version=applied["version"], outcome="failed")
    assert released["ok"] and released["ended"] and released["run"] == applied["run"]
    assert tools.status(task="train")["ended"]["reason"] == "workload_failed"


def test_releasing_a_finished_task_confirms_it(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    first = tools.allocate(task="train")
    assert tools.release(run=first["run"], version=first["version"])["ended"] is True
    newer = tools.allocate(task="train")
    assert newer["run"] != first["run"]
    assert tools.release(run=first["run"], version=first["version"])["ended"] is True
    assert tools.status(task="train")["run"] == newer["run"]


def test_an_unclaimed_task_is_refused_until_it_is_resumed(mcp_agent, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # Match the registered session to this fake client's fixed request header.
    monkeypatch.setattr(mcp_server, "_project_session_id", lambda project: "session-under-test")
    fleet(mcp_agent, ("endpoint-a",), 1)
    lease_id = tools.allocate(task="old")["run"]

    legacy = mcp_agent.local_actor("legacy-agent")

    def disown(session):  # type: ignore[no-untyped-def]
        lease = session.get(Lease, lease_id)
        lease.owner_session_id = None
        lease.actor_id = legacy.id

    mcp_agent._write(disown)
    status = tools.status()
    assert status["mine"] == []
    assert [item["run"] for item in status["recoverable"]] == [lease_id]
    error = tools.allocate(task="old")["error"]
    assert error["code"] == "task_already_held"
    taken = tools.allocate(action="resume", run=lease_id)
    assert taken["ok"], taken
    assert taken["servers"][0]["env"]["CUDA_VISIBLE_DEVICES"] == "0"
    assert [item["run"] for item in tools.status()["mine"]] == [lease_id]


def test_one_server_shows_its_cards_and_processes(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    nodes = tools.status(server="endpoint-a")["nodes"]
    assert nodes[0]["cards"][0]["status"] == "free"


def test_every_internal_card_state_has_a_defined_word() -> None:
    from serverpilot.service import BrokerService  # noqa: F401

    for state in ("AVAILABLE", "KEEPALIVE", "RUNNING_MANAGED", "HELD", "LEASED_IDLE", "BUSY_UNMANAGED",
                  "CONFLICT", "ORPHANED_BUSY", "UNKNOWN_STALE", "UNKNOWN_RECOVERING", "UNHEALTHY",
                  "MAINTENANCE", "SCHEDULER_MANAGED", "ERROR"):
        assert state in CARD_STATUS_BY_STATE
    instructions = render_mcp_instructions()
    for token in set(CARD_STATUS_BY_STATE.values()):
        assert token in instructions


# ---- what a reply costs --------------------------------------------------


def test_replies_stay_within_budget_on_a_realistic_fleet(build_app, inventory, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Six servers, 28 cards: the size of the fleet this surface was measured on."""

    from fastapi.testclient import TestClient

    from serverpilot.client import parse_broker_response

    shape = (("a", 8), ("b", 8), ("c", 4), ("d", 4), ("e", 2), ("f", 2))
    template = inventory.endpoints[0]
    config = inventory.model_copy(update={"endpoints": [
        template.model_copy(update={"id": f"endpoint-{name}", "port": 2200 + index})
        for index, (name, _count) in enumerate(shape)
    ]})
    app = build_app("budget", inventory_config=config)
    service = app.state.service
    for name, count in shape:
        service.ingest_observation(observation(f"endpoint-{name}", count=count))
    rest = TestClient(app)

    class Client:
        headers = {"X-ServerPilot-Actor": "claude-code", "X-ServerPilot-Session": "budget-session"}

        def snapshot(self, **params):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.get("/api/v2/snapshot", headers=self.headers))

        def get(self, path, *, params=None):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.get(path, params=params, headers=self.headers))

        def post(self, path, body=None, *, idempotency_key=None, timeout=None):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.post(path, json=body, headers=self.headers))

    client = Client()
    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: client)

    applied = tools.allocate(task="多卡训练", gpu_count=8)
    assert applied["ok"], applied
    tools.allocate(task="第二个任务", gpu_count=2)
    # The task view names its card models once (`gpus`), and telemetry now also
    # carries host CPU/memory alongside the eight cards of GPU readings.
    budgets = (
        ("apply", applied, 1500),
        ("summary", tools.status(), 1500),
        ("server", tools.status(server="endpoint-a"), 12000),
        ("task", tools.status(task="多卡训练"), 600),
        ("telemetry", tools.status(task="多卡训练", telemetry=True), 2800),
        ("release", tools.release(run=applied["run"], version=applied["version"]), 200),
    )
    sizes = {name: size(reply) for name, reply, _limit in budgets}
    assert all(sizes[name] <= limit for name, _reply, limit in budgets), str(sizes)


# ---- transport ------------------------------------------------------------


class Scripted:
    def __init__(self, *outcomes) -> None:  # type: ignore[no-untyped-def]
        self.outcomes = list(outcomes)
        self.posts: list[str] = []

    def post(self, path, body=None, *, idempotency_key=None, timeout=None):  # type: ignore[no-untyped-def]
        if path == "/api/v2/sessions":
            return {"session_id": "s"}
        self.posts.append(path)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


LEASE = {"lease": {"id": "l1", "resources": [], "resource_epoch": 0}}


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    def install(*outcomes):  # type: ignore[no-untyped-def]
        client = Scripted(*outcomes)
        monkeypatch.setattr(mcp_server, "_session_client", lambda actor: client)
        return client

    return install


def test_a_request_that_never_left_is_retried_once(scripted) -> None:  # type: ignore[no-untyped-def]
    client = scripted(BrokerClientError("connect failed", unsent=True), LEASE)
    assert tools.allocate(task="t", duration_seconds=60)["run"] == "l1"
    assert len(client.posts) == 2


def test_no_capacity_after_an_unsent_retry_is_still_an_answer(scripted) -> None:  # type: ignore[no-untyped-def]
    client = scripted(
        BrokerClientError("connect failed", unsent=True),
        BrokerClientError(
            "broker HTTP 409: no_capacity: no cards are available",
            code="no_capacity",
            status_code=409,
            details={"retry_after_seconds": 60, "reason": "cards_busy"},
        ),
    )

    reply = tools.allocate(task="t", duration_seconds=60)

    assert reply == {
        "ok": False,
        "error": {
            "code": "no_capacity",
            "message": "no cards are available",
            "retryable": True,
            "retry_after_seconds": 60,
            "next": {"tool": "status", "args": {}},
            "details": {"reason": "cards_busy"},
        },
    }
    assert client.posts == ["/api/v2/leases", "/api/v2/leases"]


def test_no_capacity_reserved_for_queue_preserves_the_execution_mode(scripted) -> None:  # type: ignore[no-untyped-def]
    scripted(
        BrokerClientError(
            "broker HTTP 409: no_capacity: reserved",
            code="no_capacity",
            status_code=409,
            details={"retry_after_seconds": 600, "reason": "reserved_for_queue"},
        )
    )
    reply = tools.allocate(task="t")
    assert reply["ok"] is False
    assert reply["error"]["retry_after_seconds"] == 600
    assert reply["error"]["details"]["reason"] == "reserved_for_queue"
    assert reply["error"]["next"] == {"tool": "status", "args": {}}


def test_a_read_timeout_is_not_replayed(scripted) -> None:  # type: ignore[no-untyped-def]
    client = scripted(BrokerClientError("read timed out", unsent=False), LEASE)
    reply = tools.allocate(task="t", duration_seconds=60)
    assert reply["ok"] is False
    assert reply["error"]["code"] == "broker_unavailable"
    assert reply["error"]["retryable"] is False
    assert len(client.posts) == 1


def test_an_undocumented_error_stays_a_failure(scripted) -> None:  # type: ignore[no-untyped-def]
    scripted(BrokerClientError("broker HTTP 500: boom: x", code="boom", status_code=500))
    reply = tools.allocate(task="t", duration_seconds=60)
    assert reply["ok"] is False
    assert reply["error"]["code"] == "boom"
    assert reply["error"]["retryable"] is False


def test_group_selection_is_an_answer_with_the_choices(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    from serverpilot.schemas import ServerGroupCreate

    mcp_agent.create_server_group(
        mcp_agent.local_actor("human"),
        ServerGroupCreate(id="internal-g1", display_name="Group A", workspace_path="/srv/a"),
        idempotency_key="create-group",
    )
    error = tools.allocate(task="t", duration_seconds=60)["error"]
    assert error["code"] == "group_selection_required"
    assert error["details"]["server_groups"][0]["name"] == "Group A"
    assert "internal-g1" not in json.dumps(error)
    assert error["next"]["tool"] == "status"


def test_unconfirmed_allocation_means_repeat_the_same_call(scripted) -> None:  # type: ignore[no-untyped-def]
    scripted(BrokerClientError(
        "broker HTTP 503: allocation_unconfirmed: lost", code="allocation_unconfirmed", status_code=503,
    ))
    error = tools.allocate(task="t", duration_seconds=60)["error"]
    assert error["retryable"] is True
    assert "same call" in error["next"]["retry"]


def test_no_project_is_a_refusal_not_a_guess(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("SERVERPILOT_PROJECT")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mcp_server.Path, "home", lambda: tmp_path)

    status_error = tools.status()["error"]
    assert status_error["code"] == "project_required"
    assert status_error["retryable"] is False
    assert "project" in status_error["next"]["human"].lower()
    assert "details" not in status_error

    apply_error = tools.allocate(task="train")["error"]
    assert apply_error["code"] == "project_required"
    assert apply_error["next"] == status_error["next"]

    queue_error = tools.queue(jobs=[mcp_server.QueuedJob(task="q1", command="python train.py")])["error"]
    assert queue_error["code"] == "project_required"
    assert queue_error["next"] == status_error["next"]

    release_error = tools.release(run="unresolved", version=0)["error"]
    assert release_error["code"] == "project_required"
    assert release_error["next"] == status_error["next"]

    invalid_error = tools.status(project="!!!")["error"]
    assert invalid_error["code"] == "project_required"
    assert "valid project name" in invalid_error["message"]


def test_rootless_client_works_with_explicit_project_and_never_caches_it(mcp_agent, monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 2)
    monkeypatch.delenv("SERVERPILOT_PROJECT")
    monkeypatch.chdir(tmp_path.anchor)
    monkeypatch.setattr(mcp_server.Path, "home", lambda: tmp_path)

    assert tools.status()["error"]["code"] == "project_required"

    status = tools.status(project="WorldModel")
    assert status["ok"] is True
    assert status["project"] == "worldmodel"

    applied = tools.allocate(task="train", project="WorldModel")
    assert applied["ok"] is True
    assert tools.status(task="train", project="WorldModel")["task"] == "train"
    assert tools.status(server="endpoint-a", project="WorldModel")["ok"] is True
    assert tools.release(run=applied["run"], version=applied["version"], project="WorldModel")["ended"] is True

    # Another conversation on the same global MCP process without project must
    # still get project_required instead of silently inheriting "worldmodel".
    assert tools.status()["error"]["code"] == "project_required"
    assert tools.release(run="unresolved", version=0)["error"]["code"] == "project_required"


def test_shared_mcp_process_isolates_sessions_across_projects(build_app, monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """One long-lived MCP process serving multiple workspaces keeps leases isolated."""

    import asyncio

    import httpx

    app = build_app("multi-project")
    app.state.service.ingest_observation(observation("endpoint-a", count=2))
    monkeypatch.delenv("SERVERPILOT_PROJECT")
    monkeypatch.chdir(tmp_path.anchor)
    monkeypatch.setattr(mcp_server.Path, "home", lambda: tmp_path)

    session_posts: list[dict] = []
    original_request = mcp_server._AsyncBroker.request

    async def spy_request(self, method, path, **kwargs):  # type: ignore[no-untyped-def]
        if method == "POST" and path == "/api/v2/sessions":
            session_posts.append({"session_id": self.session_id, "body": kwargs.get("json_body")})
        return await original_request(self, method, path, **kwargs)

    monkeypatch.setattr(mcp_server._AsyncBroker, "request", spy_request)

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8787",
        ) as http:
            monkeypatch.setattr(mcp_server, "_http_client", http)
            monkeypatch.setattr(mcp_server, "_broker_url", lambda: "http://127.0.0.1:8787")

            alpha_apply = await mcp_server.allocate(task="train", project="alpha")
            assert alpha_apply["ok"] is True
            alpha_lease = alpha_apply["run"]

            # Beta on the exact same MCP process must not see alpha's lease in
            # mine and must not be allowed to release it.
            beta_status = await mcp_server.status(project="beta")
            assert beta_status["ok"] is True
            assert beta_status["project"] == "beta"
            assert beta_status["mine"] == []
            assert beta_status["other_cards"] == 1

            forbidden = await mcp_server.release(run=alpha_lease, version=alpha_apply["version"], project="beta")
            assert forbidden["ok"] is False
            assert forbidden["error"]["code"] == "lease_forbidden"

            # Beta can hold its own task of the same name independently.
            beta_apply = await mcp_server.allocate(task="train", project="beta")
            assert beta_apply["ok"] is True
            beta_lease = beta_apply["run"]
            assert beta_lease != alpha_lease

            # Alpha still sees only its own lease and releasing it leaves beta intact.
            alpha_status = await mcp_server.status(project="alpha")
            assert [row["run"] for row in alpha_status["mine"]] == [alpha_lease]
            assert (await mcp_server.release(run=alpha_lease, version=alpha_apply["version"], project="alpha"))["ended"] is True

            beta_after = await mcp_server.status(project="beta")
            assert [row["run"] for row in beta_after["mine"]] == [beta_lease]
            assert (await mcp_server.release(run=beta_lease, version=beta_apply["version"], project="beta"))["ended"] is True

            # Omitting project still fails closed with no cross-workspace leakage.
            assert (await mcp_server.status())["error"]["code"] == "project_required"

    asyncio.run(run())

    # Each project registered once with its own distinct session id.
    assert len(session_posts) == 2
    by_project = {item["body"]["project"]: item["session_id"] for item in session_posts}
    assert set(by_project) == {"alpha", "beta"}
    assert by_project["alpha"] != by_project["beta"]


def test_explicit_project_override_does_not_poison_root_derived_calls(mcp_agent, monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    import asyncio
    from types import SimpleNamespace

    fleet(mcp_agent, ("endpoint-a",), 2)
    monkeypatch.delenv("SERVERPILOT_PROJECT")
    monkeypatch.chdir(tmp_path.anchor)
    monkeypatch.setattr(mcp_server.Path, "home", lambda: tmp_path)

    repo = tmp_path / "WorkspaceA"
    (repo / ".git").mkdir(parents=True)
    root_calls = 0

    class FakeSession:
        client_params = SimpleNamespace(clientInfo=SimpleNamespace(name="cursor", version="1.0"))

        async def list_roots(self):  # type: ignore[no-untyped-def]
            nonlocal root_calls
            root_calls += 1
            return SimpleNamespace(roots=[SimpleNamespace(uri=repo.as_uri())])

    ctx = SimpleNamespace(session=FakeSession())

    async def run() -> None:
        # Explicit project skips list_roots() and uses the requested project.
        override = await mcp_server.status(project="other-proj", context=ctx)
        assert override["ok"] is True
        assert override["project"] == "other-proj"
        assert root_calls == 0

        # Omitting project resolves from the client's MCP roots, not the prior override.
        derived = await mcp_server.status(context=ctx)
        assert derived["ok"] is True
        assert derived["project"] == "workspacea"
        assert root_calls == 1

    asyncio.run(run())




def test_an_unknown_group_is_refused_before_claiming(mcp_agent, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sent = []
    post = mcp_agent.mcp_client.post

    def spy(path, body=None, **kwargs):  # type: ignore[no-untyped-def]
        sent.append((path, body))
        return post(path, body, **kwargs)

    monkeypatch.setattr(mcp_agent.mcp_client, "post", spy)
    fleet(mcp_agent, ("endpoint-a",), 1)
    missing = tools.allocate(task="t", duration_seconds=60, group="missing")
    assert missing["error"]["code"] == "server_group_not_found"
    assert not any(path == "/api/v2/leases" for path, _ in sent)
    assert tools.status()["mine"] == []


def test_resolving_a_group_during_a_write_cannot_refresh_a_stale_pin(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    from serverpilot.schemas import EndpointUpdate, ServerGroupCreate

    actor = mcp_agent.local_actor("human")
    mcp_agent.create_server_group(
        actor, ServerGroupCreate(id="lab", display_name="Lab", workspace_path="/srv/lab"),
        idempotency_key="group",
    )
    mcp_agent.update_endpoint(
        actor, "endpoint-a", EndpointUpdate(server_group_id="lab"), idempotency_key="join",
    )
    fleet(mcp_agent, ("endpoint-a",), 2)
    original = tools.status(server="endpoint-a")["server"]
    mcp_agent.update_endpoint(
        actor, "endpoint-a", EndpointUpdate(workspace_path_override="/srv/changed"),
        idempotency_key="edit",
    )
    # The group's own version is unchanged. Looking up its contents during a
    # write cannot make this agent aware of the App's change to the pinned host.
    stale = tools.allocate(task="pinned", group="Lab", server="endpoint-a")
    assert stale["ok"] is False, stale
    assert stale["error"]["code"] == "state_changed", stale
    assert stale["error"]["next"] == {"tool": "status", "args": {"server": "endpoint-a"}}
    assert tools.status()["mine"] == []
    fresh = tools.status(server="endpoint-a")["server"]
    assert fresh["version"] != original["version"]
    assert fresh["cwd"] == "/srv/changed"
    allocated = tools.allocate(task="pinned", group="Lab", server="endpoint-a")
    assert allocated["servers"][0]["cwd"] == fresh["cwd"]


def test_only_a_task_is_required(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    assert tools.allocate(task="train")["ok"] is True


def test_the_schema_rejects_what_an_agent_should_not_send() -> None:
    import asyncio

    listed = {tool.name: tool for tool in asyncio.run(mcp_server.mcp.list_tools())}
    apply_schema = listed["allocate"].inputSchema
    actions = apply_schema["properties"]["action"]
    assert set(actions["enum"]) == {"acquire", "resume", "heartbeat", "resize"}
    count = apply_schema["properties"]["gpu_count"]
    assert any(option.get("minimum") == 1 for option in count.get("anyOf", [count]))
    assert "run" in listed["release"].inputSchema["required"]
    assert "task" not in listed["release"].inputSchema["properties"]


class Listing(Scripted):
    """A control plane that answers status()'s task listing as well."""

    def __init__(self, abandoned, *outcomes) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*outcomes)
        self.abandoned = abandoned

    def get(self, path, *, params=None):  # type: ignore[no-untyped-def]
        if path == "/api/v2/leases/status":
            assert params == {"project": "tests", "run": "l9"}
            raise FORBIDDEN
        assert path == "/api/v2/leases/mine"
        return {"mine": [], "recoverable": [], "other_cards": 2, "abandoned": self.abandoned}


FORBIDDEN = BrokerClientError(
    "broker HTTP 403: lease_forbidden: 这是其他 Agent 的租约", code="lease_forbidden", status_code=403
)


def test_another_projects_abandoned_task_is_cleared_on_each_of_its_servers(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    left = {"lease_id": "l9", "task": "旧任务", "project": "old", "gpu_count": 2,
            "servers": ["server-a", "server-b"], "quiet_minutes": 42}
    client = Listing([left], {"released": True}, {"released": True})
    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: client)

    reply = tools.release(run="l9", outcome="abandoned")

    assert reply == {"ok": True, "run": "l9", "ended": True, "left_by": "old"}
    assert client.posts == [
        "/api/v2/endpoints/server-a/leases/l9/release-empty",
        "/api/v2/endpoints/server-b/leases/l9/release-empty",
    ]


def test_a_task_still_in_use_elsewhere_is_handed_to_a_person(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    client = Listing([])
    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: client)

    reply = tools.release(run="l9")

    assert reply["ok"] is False
    assert reply["error"]["code"] == "lease_forbidden"
    assert reply["error"]["next"]["human"]
    assert client.posts == []


def test_a_holder_seen_recently_says_how_long_to_wait(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    left = {"lease_id": "l9", "task": "旧任务", "project": "old", "gpu_count": 1,
            "servers": ["server-a"], "quiet_minutes": 11}
    alive = BrokerClientError(
        "broker HTTP 409: lease_holder_recently_alive: 持有者刚刚还在",
        code="lease_holder_recently_alive", status_code=409,
        details={"liveness_age_seconds": 30.0, "required_seconds": 600, "retry_after_seconds": 570},
    )
    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: Listing([left], alive))

    error = tools.release(run="l9")["error"]

    assert error["retryable"] is True
    assert error["retry_after_seconds"] == 570
    assert "retry_after_seconds" in error["next"]["retry"]


def test_release_requires_the_observed_version_of_a_live_task(mcp_agent) -> None:  # type: ignore[no-untyped-def]
    fleet(mcp_agent, ("endpoint-a",), 1)
    run = tools.allocate(task="waiting")["run"]
    reply = tools.release(run=run)

    assert reply["ok"] is False
    assert reply["error"]["next"]["tool"] == "status"
    assert tools.status(run=run)["gpu_count"] == 1


def test_a_granted_apply_says_what_to_do_next(scripted) -> None:  # type: ignore[no-untyped-def]
    scripted(LEASE)
    reply = tools.allocate(task="t", duration_seconds=60)
    assert "heartbeat" in reply["next"] and "release" in reply["next"]
    assert "idle_reclaim_seconds" not in reply


def test_a_keepalive_apply_reports_its_hard_idle_reclaim_window(scripted) -> None:  # type: ignore[no-untyped-def]
    scripted({**LEASE, "idle_reclaim_seconds": 600})
    reply = tools.allocate(task="t", duration_seconds=60)
    assert reply["idle_reclaim_seconds"] == 600
    assert "10 min" in reply["next"]
    assert "even with heartbeats" in reply["next"]


def test_direct_cpu_nodes_and_host_cpu_memory_are_surfaced_across_mcp_calls(
    build_app, inventory, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from serverpilot.client import parse_broker_response
    from serverpilot.config import ServerGroupConfig

    template = inventory.endpoints[0]
    config = inventory.model_copy(
        update={
            "server_groups": [
                ServerGroupConfig(
                    id="lab-mix",
                    display_name="Lab Mix",
                    workspace_path="/data/lab",
                    environment_notes="shared NFS",
                ),
                ServerGroupConfig(
                    id="cpu-pool",
                    display_name="CPU Pool",
                    workspace_path="/data/cpu",
                    environment_notes="cpu batch jobs",
                ),
            ],
            "endpoints": [
                template.model_copy(
                    update={"id": "gpu-solo", "port": 2201, "workspace_path": "/srv/gpu-solo"}
                ),
                template.model_copy(
                    update={"id": "cpu-solo", "port": 2202, "workspace_path": "/srv/cpu-solo"}
                ),
                template.model_copy(
                    update={
                        "id": "mix-gpu",
                        "port": 2203,
                        "server_group_id": "lab-mix",
                        "workspace_path": None,
                    }
                ),
                template.model_copy(
                    update={
                        "id": "mix-cpu",
                        "port": 2204,
                        "server_group_id": "lab-mix",
                        "workspace_path": None,
                    }
                ),
                template.model_copy(
                    update={
                        "id": "pool-cpu",
                        "port": 2205,
                        "server_group_id": "cpu-pool",
                        "workspace_path": None,
                    }
                ),
                template.model_copy(
                    update={"id": "pending-host", "port": 2206, "workspace_path": "/srv/pending"}
                ),
            ],
        }
    )
    app = build_app("cpu-nodes", inventory_config=config)
    service = app.state.service
    service.ingest_observation(
        observation(
            "gpu-solo",
            count=2,
            host={"cpu_count": 32, "load_1m": 32.0, "memory_total_mib": 131_072, "memory_available_mib": 0},
        )
    )
    service.ingest_observation(
        observation(
            "cpu-solo",
            count=0,
            gpu_probe_status="cpu_only",
            host={"cpu_count": 128, "load_1m": 8.0, "memory_total_mib": 524_288, "memory_available_mib": 400_000},
        )
    )
    service.ingest_observation(
        observation(
            "mix-gpu",
            count=4,
            host={"cpu_count": 64, "load_1m": 4.0, "memory_total_mib": 262_144, "memory_available_mib": 196_608},
        )
    )
    service.ingest_observation(
        observation(
            "mix-cpu",
            count=0,
            gpu_probe_status="cpu_only",
            host={"cpu_count": 96, "load_1m": 6.0, "memory_total_mib": 393_216, "memory_available_mib": 300_000},
        )
    )
    service.ingest_observation(
        observation(
            "pool-cpu",
            count=0,
            gpu_probe_status="cpu_only",
            host={"cpu_count": 48, "load_1m": 2.0, "memory_total_mib": 196_608, "memory_available_mib": 150_000},
        )
    )
    rest = TestClient(app)

    class Client:
        headers = {"X-ServerPilot-Actor": "claude-code", "X-ServerPilot-Session": "cpu-session"}

        def snapshot(self, **params):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.get("/api/v2/snapshot", params=params, headers=self.headers))

        def get(self, path, *, params=None):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.get(path, params=params, headers=self.headers))

        def post(self, path, body=None, *, idempotency_key=None, timeout=None):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.post(path, json=body, headers=self.headers))

    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: Client())

    status = tools.status()
    assert status["ok"] is True

    # Direct CPU nodes (ungrouped, mixed-group, and pure-CPU group) appear in cpu_nodes with ssh/cwd & CPU/mem.
    cpu_by_id = {row["server_id"]: row for row in status["cpu_nodes"]}
    assert set(cpu_by_id) == {"cpu-solo", "mix-cpu", "pool-cpu"}
    assert "pending-host" not in cpu_by_id
    assert cpu_by_id["cpu-solo"] == {
        "server_id": "cpu-solo",
        "status": "online",
        "ssh": {"host": "127.0.0.1", "port": 2202, "user": "gpu"},
        "cwd": "/srv/cpu-solo",
        "cpu_cores": 128,
        "cpu_available_cores": 120,
        "memory_total_mib": 524_288,
        "memory_available_mib": 400_000,
    }
    assert cpu_by_id["mix-cpu"]["group"] == "Lab Mix"
    assert cpu_by_id["mix-cpu"]["cwd"] == "/data/lab"
    assert cpu_by_id["pool-cpu"]["group"] == "CPU Pool"
    # A human note or old free-form environment note never leaks into the summary.
    assert "shared NFS" not in json.dumps(status)
    assert "cpu batch jobs" not in json.dumps(status)
    assert "server_group_id" not in json.dumps(status)

    # Pure-CPU group is not duplicated as a 0-GPU entry; mixed-group CPU/mem reflects only its GPU server.
    groups_by_key = {
        row.get("name") or row.get("server_id"): row for row in status["groups"]
    }
    assert set(groups_by_key) == {"gpu-solo", "Lab Mix"}
    assert groups_by_key["Lab Mix"]["cpu_cores"] == 64
    assert groups_by_key["Lab Mix"]["cpu_available_cores"] == 60
    assert groups_by_key["Lab Mix"]["memory_total_mib"] == 262_144
    assert groups_by_key["Lab Mix"]["memory_available_mib"] == 196_608
    # Saturated 0-available readings must not be stripped by _clean.
    assert groups_by_key["gpu-solo"]["cpu_cores"] == 32
    assert groups_by_key["gpu-solo"]["cpu_available_cores"] == 0
    assert groups_by_key["gpu-solo"]["memory_total_mib"] == 131_072
    assert groups_by_key["gpu-solo"]["memory_available_mib"] == 0

    # status(server) returns ssh for direct CPU nodes, omits ssh for GPU servers, and includes CPU/mem totals.
    cpu_detail = tools.status(server="cpu-solo")
    version = cpu_detail["server"]["version"]
    assert version
    assert cpu_detail["server"] == {
        "version": version,
        "server_id": "cpu-solo",
        "resource_kind": "cpu_only",
        "status": "online",
        "cwd": "/srv/cpu-solo",
        "ssh": {"host": "127.0.0.1", "port": 2202, "user": "gpu"},
    }
    assert cpu_detail["nodes"][0]["cpu_cores"] == 128
    assert cpu_detail["nodes"][0]["cpu_available_cores"] == 120
    assert cpu_detail["nodes"][0]["memory_total_mib"] == 524_288
    assert cpu_detail["nodes"][0]["memory_used_mib"] == 124_288
    assert cpu_detail["nodes"][0]["memory_available_mib"] == 400_000
    assert cpu_detail["nodes"][0]["cards"] == []

    gpu_detail = tools.status(server="mix-gpu")
    assert gpu_detail["server"]["resource_kind"] == "gpu"
    assert "ssh" not in gpu_detail["server"]
    assert gpu_detail["nodes"][0]["cpu_cores"] == 64
    assert gpu_detail["nodes"][0]["memory_total_mib"] == 262_144

    # allocate carries host CPU/memory on servers[], and status(task, telemetry=True) carries telemetry.hosts.
    applied = tools.allocate(task="train-mix", gpu_count=2, group="Lab Mix")
    assert applied["ok"] is True
    server_entry = applied["servers"][0]
    assert server_entry["server_id"] == "mix-gpu"
    assert server_entry["cpu_cores"] == 64
    assert server_entry["cpu_available_cores"] == 60
    assert server_entry["memory_total_mib"] == 262_144
    assert server_entry["memory_available_mib"] == 196_608

    telemetry = tools.status(task="train-mix", telemetry=True)["telemetry"]
    assert telemetry["hosts"] == [
        {
            "server_id": "mix-gpu",
            "fresh": True,
            "cpu_cores": 64,
            "cpu_available_cores": 60,
            "cpu_utilization_pct": None,
            "memory_total_mib": 262_144,
            "memory_available_mib": 196_608,
            "memory_used_pct": 25.0,
        }
    ]


def test_cpu_nodes_and_host_capacity_respect_container_cgroup_and_fail_closed_when_stale(
    mcp_agent, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    now = utcnow()
    cgroup_host = {
        "cpu_count": 64,
        "load_1m": 4.0,
        "cpu_quota_usec": 1_600_000,
        "cpu_period_usec": 100_000,
        "memory_total_mib": 1_048_576,
        "memory_available_mib": 900_000,
        "memory_limit_mib": 131_072,
        "memory_current_mib": 32_768,
    }
    # Sample 1: container CPU share is not observable yet -> cpu_available_cores fails closed to None.
    mcp_agent.ingest_observation(
        observation(
            "endpoint-a",
            count=0,
            observed_at=now - timedelta(seconds=10),
            gpu_probe_status="cpu_only",
            host={**cgroup_host, "cpu_usage_usec": 1_000_000_000},
        )
    )
    first = tools.status()["cpu_nodes"][0]
    assert first["cpu_cores"] == 16
    assert first["cpu_available_cores"] is None
    assert first["memory_total_mib"] == 131_072
    assert first["memory_available_mib"] == 98_304

    # Sample 2: 25% of the 16-core cgroup budget used -> 12 cores available.
    mcp_agent.ingest_observation(
        observation(
            "endpoint-a",
            count=0,
            observed_at=now,
            gpu_probe_status="cpu_only",
            host={**cgroup_host, "cpu_usage_usec": 1_000_000_000 + 4_000_000 * 10},
        )
    )
    second = tools.status()["cpu_nodes"][0]
    assert second["status"] == "online"
    assert second["cpu_cores"] == 16
    assert second["cpu_available_cores"] == 12
    assert second["memory_total_mib"] == 131_072
    assert second["memory_available_mib"] == 98_304

    detail = tools.status(server="endpoint-a")["nodes"][0]
    assert detail["cpu_scope"] == "container"
    assert detail["memory_scope"] == "container"
    assert detail["cpu_cores"] == 16
    assert detail["cpu_available_cores"] == 12

    # Once the observation ages past stale_after_seconds, availability fails closed to None.
    later = now + timedelta(seconds=mcp_agent.collector.stale_after_seconds + 5)
    monkeypatch.setattr("serverpilot.service.utcnow", lambda: later)
    stale = tools.status()["cpu_nodes"][0]
    assert stale["status"] == "stale"
    assert stale["cpu_cores"] == 16
    assert stale["cpu_available_cores"] is None
    assert stale["memory_total_mib"] == 131_072
    assert stale["memory_available_mib"] is None

    stale_node = tools.status(server="endpoint-a")["nodes"][0]
    assert stale_node["fresh"] is False
    assert stale_node["cpu_cores"] == 16
    assert stale_node["cpu_available_cores"] is None
    assert stale_node["memory_total_mib"] == 131_072
    assert stale_node["memory_used_mib"] is None
    assert stale_node["memory_available_mib"] is None


def test_absent_gpu_server_is_not_classified_as_cpu_node_while_host_only_fallback_is(
    mcp_agent,
) -> None:  # type: ignore[no-untyped-def]
    # endpoint-a had GPUs that later vanished -> resource_kind stays "gpu", must not appear in cpu_nodes.
    mcp_agent.ingest_observation(observation("endpoint-a", count=1))
    mcp_agent.ingest_observation(
        observation("endpoint-a", count=0, observation_complete=True, gpu_probe_status="unknown")
    )
    # endpoint-b has no expected GPUs and returns host-only telemetry -> treated as online CPU node.
    mcp_agent.ingest_observation(
        observation("endpoint-b", count=0, observation_complete=False, gpu_probe_status="unknown")
    )

    status = tools.status()
    assert [row["server_id"] for row in status["cpu_nodes"]] == ["endpoint-b"]
    assert status["cpu_nodes"][0]["status"] == "online"
    assert status["cpu_nodes"][0]["cpu_cores"] == 64


def test_extended_host_resources_multi_host_group_max_and_headroom_filters(
    build_app, inventory, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from serverpilot.client import parse_broker_response
    from serverpilot.config import ServerGroupConfig

    template = inventory.endpoints[0]
    config = inventory.model_copy(
        update={
            "server_groups": [
                ServerGroupConfig(
                    id="cluster-a",
                    display_name="Cluster A",
                    workspace_path="/data/work",
                    environment_notes="shared nvme",
                ),
            ],
            "endpoints": [
                template.model_copy(
                    update={
                        "id": "gpu-tight",
                        "port": 2211,
                        "server_group_id": "cluster-a",
                        "workspace_path": None,
                        "keepalive_adapter_id": "server-script-v1",
                        "keepalive_policy": "idle_keepalive",
                    }
                ),
                template.model_copy(
                    update={
                        "id": "gpu-roomy",
                        "port": 2212,
                        "server_group_id": "cluster-a",
                        "workspace_path": None,
                    }
                ),
                template.model_copy(
                    update={
                        "id": "cpu-prep",
                        "port": 2213,
                        "server_group_id": "cluster-a",
                        "workspace_path": None,
                    }
                ),
            ],
        }
    )
    app = build_app("extended-resources", inventory_config=config)
    service = app.state.service

    now = utcnow()
    tight_obs = observation(
        "gpu-tight",
        count=2,
        observed_at=now,
        host={
            "cpu_count": 32,
            "load_1m": 28.0,
            "memory_total_mib": 131_072,
            "memory_available_mib": 16_384,
            "cpu_arch": "x86_64",
            "shm_total_mib": 16_384,
            "shm_available_mib": 12_000,
            "disks": [
                {"mount": "/", "total_mib": 50_000, "available_mib": 10_000},
                {"mount": "/data", "total_mib": 2_000_000, "available_mib": 500_000},
                {"mount": "/tmp", "total_mib": 32_768, "available_mib": 30_000},
            ],
            "gpu_driver_version": "550.54.15",
            "gpu_interconnect": "nvlink",
        },
    )
    for gpu in tight_obs.nodes[0].gpus:
        gpu.compute_capability = "8.0"
    service.ingest_observation(tight_obs)

    roomy_obs = observation(
        "gpu-roomy",
        count=4,
        observed_at=now,
        host={
            "cpu_count": 64,
            "load_1m": 4.0,
            "memory_total_mib": 524_288,
            "memory_available_mib": 400_000,
            "cpu_arch": "x86_64",
            "shm_total_mib": 65_536,
            "shm_available_mib": 64_000,
            "disks": [
                {"mount": "/", "total_mib": 50_000, "available_mib": 20_000},
                {"mount": "/data", "total_mib": 2_000_000, "available_mib": 1_200_000},
            ],
            "gpu_driver_version": "550.54.15",
            "gpu_interconnect": "nvlink",
        },
    )
    for gpu in roomy_obs.nodes[0].gpus:
        gpu.compute_capability = "8.0"
    service.ingest_observation(roomy_obs)

    service.ingest_observation(
        observation(
            "cpu-prep",
            count=0,
            observed_at=now,
            gpu_probe_status="cpu_only",
            host={
                "cpu_count": 128,
                "load_1m": 8.0,
                "cpu_quota_usec": 3_200_000,
                "cpu_period_usec": 100_000,
                "cpu_usage_usec": 1_000_000,
                "memory_total_mib": 1_048_576,
                "memory_available_mib": 800_000,
                "memory_limit_mib": 262_144,
                "memory_current_mib": 62_144,
                "cpu_arch": "aarch64",
                "shm_total_mib": 32_768,
                "shm_available_mib": 32_000,
                "disks": [
                    {"mount": "/", "total_mib": 100_000, "available_mib": 40_000},
                    {"mount": "/data", "total_mib": 4_000_000, "available_mib": 3_000_000},
                    {"mount": "/tmp", "total_mib": 16_384, "available_mib": 15_000},
                ],
            },
        )
    )
    assert service.endpoint_reachability("cpu-prep")["resource_kind"] == "cpu_only"

    rest = TestClient(app)

    class Client:
        headers = {"X-ServerPilot-Actor": "claude-code", "X-ServerPilot-Session": "ext-session"}

        def snapshot(self, **params):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.get("/api/v2/snapshot", params=params, headers=self.headers))

        def get(self, path, *, params=None):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.get(path, params=params, headers=self.headers))

        def post(self, path, body=None, *, idempotency_key=None, timeout=None):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.post(path, json=body, headers=self.headers))

    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: Client())

    status = tools.status()
    assert status["ok"] is True

    # Multi-host direct group reports single-host maximums (not 32+64=96 sum), uniform VRAM,
    # keepalive hint, interconnect, and workspace disk/shm headroom.
    group = status["groups"][0]
    assert group["name"] == "Cluster A"
    assert group["vram_mib"] == 100_000
    assert group["keepalive"] is True
    assert group["interconnect"] == "nvlink"
    assert group["arch"] == "x86_64"
    assert group["cpu_cores"] == 64
    assert group["cpu_available_cores"] == 60
    assert group["memory_total_mib"] == 524_288
    assert group["memory_available_mib"] == 400_000
    assert group["shm_available_mib"] == 64_000
    assert group["disk_available_mib"] == 1_200_000

    # Direct CPU node exposes container scope, arch, shm, workspace disk (/data), and distinct /tmp.
    cpu = status["cpu_nodes"][0]
    assert cpu["server_id"] == "cpu-prep"
    assert cpu["scope"] == "container"
    assert cpu["arch"] == "aarch64"
    assert cpu["shm_total_mib"] == 32_768
    assert cpu["shm_available_mib"] == 32_000
    assert cpu["disk_mount"] == "/data"
    assert cpu["disk_total_mib"] == 4_000_000
    assert cpu["disk_available_mib"] == 3_000_000
    assert cpu["tmp_available_mib"] == 15_000

    # Single-server inspection exposes card VRAM/compute_capability, driver, interconnect, load_1m, and disks.
    gpu_detail = tools.status(server="gpu-tight")["nodes"][0]
    assert gpu_detail["arch"] == "x86_64"
    assert gpu_detail["driver_version"] == "550.54.15"
    assert gpu_detail["interconnect"] == "nvlink"
    assert gpu_detail["load_1m"] == 28.0
    assert gpu_detail["shm_total_mib"] == 16_384
    assert gpu_detail["shm_available_mib"] == 12_000
    assert gpu_detail["workspace_disk"] == {"mount": "/data", "total_mib": 2_000_000, "available_mib": 500_000}
    assert gpu_detail["tmp_disk"] == {"mount": "/tmp", "total_mib": 32_768, "available_mib": 30_000}
    assert gpu_detail["cards"][0]["vram_mib"] == 100_000
    assert gpu_detail["cards"][0]["compute_capability"] == "8.0"

    # Container-scoped CPU node omits machine-wide load_1m.
    cpu_detail = tools.status(server="cpu-prep")["nodes"][0]
    assert "load_1m" not in cpu_detail
    assert cpu_detail["cpu_scope"] == "container"
    assert cpu_detail["workspace_disk"] == {"mount": "/data", "total_mib": 4_000_000, "available_mib": 3_000_000}

    # Best-fit would normally choose 2-card gpu-tight for a 1-card job, but min_available_memory_mib
    # routes to gpu-roomy and returns extended host/card specs on servers[].
    needs = mcp_server.Needs(gpu_count=1, min_available_cpu_cores=16, min_available_memory_mib=200_000)
    preview = tools.status(group="Cluster A", needs=needs)
    assert preview["preview"]["server_id"] == "gpu-roomy"
    pinned = tools.status(group="Cluster A", server="gpu-tight", needs=needs)
    assert pinned["error"]["details"]["reason"] == "insufficient_host_resources"
    assert tools.status()["mine"] == []
    applied = tools.allocate(
        task="big-ram-load",
        group="Cluster A",
        **needs.model_dump(exclude_none=True),
    )
    assert applied["ok"] is True
    server = applied["servers"][0]
    assert server["server_id"] == "gpu-roomy"
    assert server["arch"] == "x86_64"
    assert server["interconnect"] == "nvlink"
    assert server["shm_available_mib"] == 64_000
    assert server["disk_available_mib"] == 1_200_000
    assert server["cards"][0]["compute_capability"] == "8.0"

    # Telemetry includes shm and workspace disk headroom beside CPU/RAM.
    telemetry = tools.status(task="big-ram-load", telemetry=True)["telemetry"]
    assert telemetry["hosts"][0]["shm_available_mib"] == 64_000
    assert telemetry["hosts"][0]["disk_available_mib"] == 1_200_000

    # Asking for more host RAM than any GPU server has returns insufficient_host_resources.
    refused = tools.allocate(
        task="too-much-ram",
        gpu_count=1,
        group="Cluster A",
        min_available_memory_mib=500_000,
    )
    assert refused["ok"] is False
    assert refused["error"]["code"] == "no_capacity"
    assert refused["error"]["details"]["reason"] == "insufficient_host_resources"
    assert refused["error"]["next"]["tool"] == "status"

    # Stale observations fail closed on disk and shm availability too.
    later = now + timedelta(seconds=service.collector.stale_after_seconds + 5)
    monkeypatch.setattr("serverpilot.service.utcnow", lambda: later)
    stale_cpu = tools.status()["cpu_nodes"][0]
    assert stale_cpu["status"] == "stale"
    assert stale_cpu["shm_available_mib"] is None
    assert stale_cpu["disk_available_mib"] is None
    stale_node = tools.status(server="gpu-tight")["nodes"][0]
    assert stale_node["shm_available_mib"] is None
    assert stale_node["workspace_disk"]["available_mib"] is None
    assert "load_1m" not in stale_node
