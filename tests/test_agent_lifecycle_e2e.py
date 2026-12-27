"""End-to-end agent lifecycle over the real REST surface the MCP tools call.

These exercise the interactive lease lifecycle against a live ASGI app and a real
database rather than a fake client, so a break in the wiring between the MCP
projection, the REST route and the domain service fails here.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from serverpilot.models import (
    AuditEvent,
    Endpoint,
    GPUDevice,
    Lease,
    LeaseResource,
    TelemetryCurrent,
)
from serverpilot.schemas import RequestCreate
from serverpilot.service import ActorContext, BrokerError
from serverpilot.timeutil import utcnow
from tests.helpers import observation, process_for_gpu, tools


@pytest.fixture()
def routine(mcp_agent):  # type: ignore[no-untyped-def]
    return mcp_agent


ACTOR = ActorContext("claude-code", "operator", frozenset(), "session-under-test")


def _active_gpu_ids(service, lease_id: str) -> set[str]:  # type: ignore[no-untyped-def]
    def read(session):  # type: ignore[no-untyped-def]
        return {
            resource.gpu_id
            for resource in session.scalars(
                select(LeaseResource).where(
                    LeaseResource.lease_id == lease_id, LeaseResource.active.is_(True)
                )
            ).all()
        }

    return service._read(read)


def _age_idle(service, lease_id: str, seconds: int, *, gpu_ids=None) -> None:  # type: ignore[no-untyped-def]
    """Age the per-GPU idle streak and the holder's last sign of life.

    Settling a whole claim needs both: its cards ran nothing, and its holder
    stopped sending heartbeats. Ageing only the streak would describe a
    claim whose agent is still there.
    """

    def write(session):  # type: ignore[no-untyped-def]
        stamp = utcnow() - timedelta(seconds=seconds)
        lease = session.get(Lease, lease_id)
        assert lease is not None
        lease.last_heartbeat_at = stamp
        for resource in session.scalars(
            select(LeaseResource).where(
                LeaseResource.lease_id == lease_id, LeaseResource.active.is_(True)
            )
        ).all():
            if gpu_ids is None or resource.gpu_id in gpu_ids:
                resource.idle_since = stamp

    service._write(write)


def _free(status) -> int:  # type: ignore[no-untyped-def]
    return sum(group["free"] for group in status["groups"])


def test_apply_use_release_round_trip(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation(count=2))

    assert _free(tools.status()) == 2
    claimed = tools.allocate(task="端到端训练", duration_seconds=3600, gpu_count=2)
    env = claimed["servers"][0]["env"]
    assert env["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
    assert env["CUDA_VISIBLE_DEVICES"] == "0,1"

    after = tools.status()
    assert _free(after) == 0
    assert [item["task"] for item in after["mine"]] == ["端到端训练"]
    assert tools.release(run=claimed["run"], version=claimed["version"])["ended"] is True
    assert _free(tools.status()) == 2


def test_second_agent_sees_no_capacity_then_reclaims_the_idle_card(routine) -> None:  # type: ignore[no-untyped-def]
    """The whole point of reclaim: a forgotten claim stops blocking others."""

    routine.ingest_observation(observation(count=1))
    claimed = tools.allocate(task="忘记释放的任务", duration_seconds=3600)
    assert tools.allocate(task="被挡住的任务", duration_seconds=3600)["error"]["code"] == "no_capacity"

    _age_idle(routine, claimed["run"], routine.inventory.idle_lease_reclaim_seconds + 5)
    routine.ingest_observation(observation(count=1))

    assert _free(tools.status()) == 1
    second = tools.allocate(task="被挡住的任务", duration_seconds=3600)
    assert second["run"] != claimed["run"]


def test_partly_used_claim_keeps_its_working_card_and_returns_the_rest(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation(count=2))
    claimed = tools.allocate(task="只用一张卡", duration_seconds=3600, gpu_count=2)
    lease_id = claimed["run"]
    busy_uuid = "GPU-endpoint-a-0"
    busy_id, idle_id = f"endpoint-a:{busy_uuid}", "endpoint-a:GPU-endpoint-a-1"

    routine.ingest_observation(observation(count=2, processes=[process_for_gpu(busy_uuid)]))
    _age_idle(routine, lease_id, routine.inventory.idle_lease_reclaim_seconds + 5, gpu_ids={idle_id})
    routine.ingest_observation(observation(count=2, processes=[process_for_gpu(busy_uuid)]))

    assert _active_gpu_ids(routine, lease_id) == {busy_id}
    assert _free(tools.status()) == 1
    # The returned card is immediately usable by another claim.
    other = tools.allocate(task="接手空闲卡", duration_seconds=3600)
    assert other["servers"][0]["env"]["CUDA_VISIBLE_DEVICES"] == "1"

    def lease_state(session):  # type: ignore[no-untyped-def]
        return session.get(Lease, lease_id).state

    assert routine._read(lease_state) not in {"EXPIRED_EMPTY", "RELEASED"}


def test_releasing_one_of_two_leases_does_not_touch_the_other(routine) -> None:  # type: ignore[no-untyped-def]
    """The contract asks agents to confirm each lease; the broker must honour it."""

    routine.ingest_observation(observation(count=2))
    first = tools.allocate(task="任务甲", duration_seconds=3600)
    assert _free(tools.status()) == 1
    second = tools.allocate(task="任务乙", duration_seconds=3600)
    assert first["run"] != second["run"]

    assert tools.release(run=first["run"], version=first["version"])["ended"] is True
    status = tools.status()
    assert _free(status) == 1
    assert [item["task"] for item in status["mine"]] == ["任务乙"]
    assert tools.release(run=second["run"], version=second["version"])["ended"] is True
    assert _free(tools.status()) == 2


def test_an_unknown_server_is_named_rather_than_waited_for(routine) -> None:  # type: ignore[no-untyped-def]
    """A misspelt server id used to read as a busy fleet, retried every minute."""

    routine.ingest_observation(observation(count=2))

    looked = tools.status(server="no-such-server")["error"]
    applied = tools.allocate(task="拼错的服务器", server="no-such-server")["error"]

    for error in (looked, applied):
        assert error["code"] == "endpoint_not_found"
        assert error["retryable"] is False
        assert error["next"] == {"tool": "status", "args": {}}
    assert _free(tools.status()) == 2


def test_more_cards_than_any_server_holds_is_refused_for_good(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation("endpoint-a", count=2))
    routine.ingest_observation(observation("endpoint-b", count=2))

    refused = tools.allocate(task="三张卡", gpu_count=3)["error"]

    assert refused["code"] == "gpu_count_too_large"
    assert refused["retryable"] is False
    assert "retry_after_seconds" not in refused
    assert refused["details"] == {"gpu_count": 3, "largest_server": 2}
    assert "human" in refused["next"]


def test_growing_past_the_tasks_own_server_is_refused_for_good(routine) -> None:  # type: ignore[no-untyped-def]
    """Added cards stay on the task's server, so the other server's free cards do not count."""

    routine.ingest_observation(observation("endpoint-a", count=2))
    routine.ingest_observation(observation("endpoint-b", count=2))
    applied = tools.allocate(task="满机任务", gpu_count=2)

    refused = tools.allocate(action="resize", run=applied["run"], version=applied["version"], gpu_count=3)["error"]

    assert refused["code"] == "gpu_count_too_large"
    assert refused["details"]["largest_server"] == 0
    assert refused["retryable"] is False
    assert _free(tools.status()) == 2


def test_cards_held_by_others_still_mean_wait(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation("endpoint-a", count=2))
    routine.ingest_observation(observation("endpoint-b", count=2))
    tools.allocate(task="占满 a", gpu_count=2)
    tools.allocate(task="占满 b", gpu_count=2)

    refused = tools.allocate(task="等一等", gpu_count=2)["error"]

    assert refused["code"] == "no_capacity"
    assert refused["retryable"] is True


def test_only_added_cards_ask_for_a_restart(routine) -> None:  # type: ignore[no-untyped-def]
    """A running process keeps the cards it has; it only misses cards added after it started."""

    routine.ingest_observation(observation(count=2))
    applied = tools.allocate(task="伸缩", gpu_count=2)

    shrunk = tools.allocate(action="resize", run=applied["run"], version=applied["version"], gpu_count=1)
    grown = tools.allocate(action="resize", run=shrunk["run"], version=shrunk["version"], gpu_count=2)

    assert "restart_required" not in shrunk
    assert grown["restart_required"] is True


def test_returning_a_card_by_index_names_the_cards_the_task_holds(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation(count=2))
    applied = tools.allocate(task="按序号归还", gpu_count=2)

    refused = tools.release(run=applied["run"], version=applied["version"], gpu_ids=["0"])["error"]

    assert refused["code"] == "card_not_held"
    assert refused["details"]["held"] == ["GPU-endpoint-a-0", "GPU-endpoint-a-1"]
    assert tools.status(run=applied["run"])["gpu_count"] == 2


def test_only_an_explicit_heartbeat_keeps_an_idle_lease_from_being_reclaimed(routine) -> None:  # type: ignore[no-untyped-def]
    """A staged job's quiet phase looks exactly like an abandoned claim.

    What separates them is that the holder is still sending heartbeats,
    and this proves that answer travels the whole way: MCP tool, REST route,
    domain service, reclaim.
    """

    routine.ingest_observation(observation(count=2))
    lease_id = tools.allocate(task="分阶段的任务", duration_seconds=3600)["run"]

    _age_idle(routine, lease_id, routine.inventory.idle_lease_reclaim_seconds + 5)
    assert tools.allocate(action="heartbeat", run=lease_id)["ok"]
    routine.ingest_observation(observation(count=2))
    assert len(_active_gpu_ids(routine, lease_id)) == 1

    # A read, even by the holder, does not postpone reclaim.
    _age_idle(routine, lease_id, routine.inventory.idle_lease_reclaim_seconds + 5)
    assert tools.status(task="分阶段的任务")["run"] == lease_id
    routine.ingest_observation(observation(count=2))
    assert _active_gpu_ids(routine, lease_id) == set()
    assert _free(tools.status()) == 2


def _hold_cards_on_second_server(service, lease_id: str) -> str:  # type: ignore[no-untyped-def]
    """Put endpoint-b's first card on the lease, as a resize would."""

    service.ingest_observation(observation("endpoint-b", count=1))

    def write(session):  # type: ignore[no-untyped-def]
        gpu = session.scalar(select(GPUDevice).where(GPUDevice.endpoint_id == "endpoint-b"))
        session.add(LeaseResource(lease_id=lease_id, gpu_id=gpu.id, active=True))
        return gpu.id

    return service._write(write)


def _running_on_first_card(service, lease_id: str, count: int = 1):  # type: ignore[no-untyped-def]
    first = min(_active_gpu_ids(service, lease_id) - _gpus_on(service, "endpoint-b"))

    def read(session):  # type: ignore[no-untyped-def]
        return session.get(GPUDevice, first)

    gpu = service._read(read)
    return observation(count=count, processes=[process_for_gpu(gpu.gpu_uuid)])


def _gpus_on(service, endpoint_id: str) -> set[str]:  # type: ignore[no-untyped-def]
    return service._read(lambda session: set(session.scalars(
        select(GPUDevice.id).where(GPUDevice.endpoint_id == endpoint_id)
    ).all()))


def _card(service, lease_id: str, gpu_id: str):  # type: ignore[no-untyped-def]
    return service._read(lambda session: session.scalar(select(LeaseResource).where(
        LeaseResource.lease_id == lease_id, LeaseResource.gpu_id == gpu_id
    )))


def test_a_process_on_one_server_does_not_cost_another_its_cards(routine) -> None:  # type: ignore[no-untyped-def]
    """A second server still being prepared is held by its holder, not its sibling."""

    routine.ingest_observation(observation(count=1))
    lease_id = tools.allocate(task="两台机器", duration_seconds=3600)["run"]
    second = _hold_cards_on_second_server(routine, lease_id)
    routine.ingest_observation(observation("endpoint-b", count=1))
    running = _running_on_first_card(routine, lease_id)
    routine.ingest_observation(running)

    reclaim_after = routine.inventory.idle_lease_reclaim_seconds
    _age_idle(routine, lease_id, reclaim_after + 5, gpu_ids={second})
    routine.lease_view(ACTOR, lease_id=lease_id, task=None, project_id=None)
    routine.ingest_observation(_running_on_first_card(routine, lease_id))
    assert second in _active_gpu_ids(routine, lease_id)

    # Heard from no longer, and the working sibling is no evidence for it.
    _age_idle(routine, lease_id, reclaim_after + 5, gpu_ids={second})
    routine.ingest_observation(_running_on_first_card(routine, lease_id))
    assert second not in _active_gpu_ids(routine, lease_id)
    card = _card(routine, lease_id, second)
    assert card.release_reason == "idle without observed process"
    assert card.released_by
    lease = routine._read(lambda session: session.get(Lease, lease_id))
    assert lease.resource_epoch == 1
    assert lease.state in {"HELD", "ACTIVE"}


def test_keep_idle_postpones_reclaim_for_three_windows_and_no_more(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation(count=2))
    lease_id = tools.allocate(task="留空卡", duration_seconds=3600, gpu_count=2)["run"]
    routine.ingest_observation(_running_on_first_card(routine, lease_id, count=2))
    idle = max(_active_gpu_ids(routine, lease_id))
    actor = ACTOR
    reclaim_after = routine.inventory.idle_card_reclaim_seconds

    def age_card(seconds: int) -> None:
        def write(session):  # type: ignore[no-untyped-def]
            session.scalar(select(LeaseResource).where(
                LeaseResource.lease_id == lease_id, LeaseResource.gpu_id == idle
            )).idle_since = utcnow() - timedelta(seconds=seconds)
        routine._write(write)

    age_card(reclaim_after - 5)
    kept = routine.lease_view(actor, lease_id=lease_id, task=None, project_id=None, keep_idle=True)["kept_idle"]
    assert [item["windows_left"] for item in kept if idle.endswith(item["gpu_id"])] == [1]
    age_card(reclaim_after + 5)
    routine.ingest_observation(_running_on_first_card(routine, lease_id, count=2))
    assert idle in _active_gpu_ids(routine, lease_id)

    routine.lease_view(actor, lease_id=lease_id, task=None, project_id=None, keep_idle=True)
    age_card(reclaim_after * 3 - 5)
    routine.ingest_observation(_running_on_first_card(routine, lease_id, count=2))
    assert idle in _active_gpu_ids(routine, lease_id)

    # The limit holds however often the holder asks.
    routine.lease_view(actor, lease_id=lease_id, task=None, project_id=None, keep_idle=True)
    age_card(reclaim_after * 3 + 5)
    routine.ingest_observation(_running_on_first_card(routine, lease_id, count=2))
    assert idle not in _active_gpu_ids(routine, lease_id)
    assert len(_active_gpu_ids(routine, lease_id)) == 1


def test_clearing_one_server_leaves_the_rest_of_a_lease_working(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation(count=1))
    lease_id = tools.allocate(task="两台机器", duration_seconds=3600)["run"]
    second = _hold_cards_on_second_server(routine, lease_id)
    routine.ingest_observation(observation("endpoint-b", count=1))
    first = (_active_gpu_ids(routine, lease_id) - {second}).pop()
    _age_idle(routine, lease_id, routine.inventory.idle_lease_reclaim_seconds - 60, gpu_ids={first})
    observed_after = utcnow() - timedelta(seconds=5)
    routine.ingest_observation(observation(count=1))

    admin = ActorContext("claude-code", "admin", frozenset())
    routine.release_empty_conflicted_lease(
        admin, "endpoint-a", lease_id, observation_not_before=observed_after, idempotency_key="clear-a"
    )

    assert _active_gpu_ids(routine, lease_id) == {second}
    assert first not in _active_gpu_ids(routine, lease_id)
    lease = routine._read(lambda session: session.get(Lease, lease_id))
    assert lease.state in {"HELD", "ACTIVE"}
    assert lease.resource_epoch == 1


OTHER_AGENT = ActorContext("codex", "allocator", frozenset(), "other-session", session_project="other-project")


def test_another_projects_quiet_empty_task_is_listed_for_any_agent(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation(count=1))
    lease_id = tools.allocate(task="遗留任务", duration_seconds=3600)["run"]

    # Its holder was heard from a moment ago: nobody else's to clear.
    routine.ingest_observation(observation(count=1))
    assert routine.agent_leases(OTHER_AGENT, "other-project")["abandoned"] == []

    _age_idle(routine, lease_id, routine.inventory.idle_lease_alert_seconds + 5)
    routine.ingest_observation(observation(count=1))
    listed = routine.agent_leases(OTHER_AGENT, "other-project")["abandoned"]
    assert [row["lease_id"] for row in listed] == [lease_id]
    assert listed[0]["servers"] == ["endpoint-a"]
    assert listed[0]["quiet_minutes"] >= routine.inventory.idle_lease_alert_seconds // 60

    # A process on its card means somebody is still there.
    routine.ingest_observation(_running_on_first_card(routine, lease_id))
    assert routine.agent_leases(OTHER_AGENT, "other-project")["abandoned"] == []


def test_only_a_person_settles_a_task_on_a_server_that_does_not_answer(routine, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation(count=1))
    lease_id = tools.allocate(task="连不上", duration_seconds=3600)["run"]
    _age_idle(routine, lease_id, routine.inventory.idle_lease_alert_seconds + 5)
    monkeypatch.setattr(routine, "_endpoint_is_unreachable", lambda *args: True)

    with pytest.raises(BrokerError) as refused:
        routine.release_empty_conflicted_lease(
            OTHER_AGENT, "endpoint-a", lease_id, observation_not_before=utcnow(), idempotency_key="agent-clear"
        )
    assert refused.value.code == "conflict_observation_stale"
    assert refused.value.details == {"endpoint_unreachable": True}
    assert routine.agent_leases(OTHER_AGENT, "other-project")["abandoned"] == []

    # The App: the same local actor, with no agent session behind it.
    person = ActorContext("claude-code", "operator", frozenset())
    released = routine.release_empty_conflicted_lease(
        person, "endpoint-a", lease_id, observation_not_before=utcnow(), idempotency_key="person-clear"
    )
    assert released["released"] is True


def test_a_task_that_runs_out_its_time_ends(routine) -> None:  # type: ignore[no-untyped-def]
    routine.ingest_observation(observation(count=1))
    lease_id = tools.allocate(task="到点了", duration_seconds=3600)["run"]

    def expire(session) -> None:  # type: ignore[no-untyped-def]
        session.get(Lease, lease_id).expires_at = utcnow() - timedelta(seconds=1)

    routine._write(expire)
    routine.ingest_observation(observation(count=1))

    assert routine._read(lambda session: session.get(Lease, lease_id).state) == "EXPIRED_EMPTY"


def test_resume_never_claims_fresh_cards_for_another_projects_task(routine) -> None:  # type: ignore[no-untyped-def]
    """Taking over means continuing work that holds cards, not starting it again elsewhere."""

    routine.ingest_observation(observation(count=1))
    routine.ingest_observation(observation("endpoint-b", count=1))
    routine.local_actor("codex")
    routine.register_agent_session(
        OTHER_AGENT, session_id="other-session", client="codex", client_version=None,
        project_id="other-project",
    )
    theirs = routine.create_request(
        OTHER_AGENT,
        RequestCreate(project_id="other-project", task_ref="同名任务", purpose="同名任务",
                      duration_seconds=3600, constraints={"gpu_count": 1, "same_host": True}),
        idempotency_key=None, persistent_lease=True,
    )["lease"]["id"]

    refused = tools.allocate(action="resume", run=theirs)["error"]

    assert refused["code"] == "lease_forbidden"
    assert "human" in refused["next"]
    assert _free(tools.status()) == 1
    # The name is still available in this project.
    assert tools.allocate(task="同名任务")["ok"] is True


def _enable_keepalive_policy(service, endpoint_id: str = "endpoint-a") -> None:  # type: ignore[no-untyped-def]
    def write(session) -> None:  # type: ignore[no-untyped-def]
        endpoint = session.get(Endpoint, endpoint_id)
        assert endpoint is not None
        endpoint.keepalive_adapter_id = "server-script-v1"
        endpoint.keepalive_policy = "idle_keepalive"

    service._write(write)


def test_keepalive_server_reclaims_wholly_idle_lease_despite_heartbeats(routine) -> None:  # type: ignore[no-untyped-def]
    """On a keepalive-enabled server, heartbeats must not hold idle cards at 0% load."""

    _enable_keepalive_policy(routine)
    routine.ingest_observation(observation(count=2))
    applied = tools.allocate(task="保活服空转")
    lease_id = applied["run"]
    limit = routine.inventory.keepalive_idle_reclaim_seconds
    assert applied["idle_reclaim_seconds"] == limit
    assert "even with heartbeats" in applied["next"]

    # Even with a fresh heartbeat, crossing the keepalive
    # idle window reclaims the lease on the next fresh empty observation.
    _age_idle(routine, lease_id, limit + 5)
    assert tools.allocate(action="heartbeat", run=lease_id)["ok"]
    view = tools.status(task="保活服空转")
    assert len(view["at_risk"]) == 1
    assert view["at_risk"][0]["windows_left"] == 0

    routine.ingest_observation(observation(count=2))
    assert _active_gpu_ids(routine, lease_id) == set()
    assert _free(tools.status()) == 2
    ended = tools.status(task="保活服空转")
    assert "ended" in ended
    assert ended["changes"][0]["action"] == "idle_reclaimed"


def test_keepalive_server_disallows_keep_idle_on_partial_idle_cards(routine) -> None:  # type: ignore[no-untyped-def]
    """Repeating allocate or keep_idle cannot postpone reclaim on a keepalive server."""

    _enable_keepalive_policy(routine)
    routine.ingest_observation(observation(count=2))
    lease_id = tools.allocate(task="保活服半空", gpu_count=2)["run"]
    routine.ingest_observation(_running_on_first_card(routine, lease_id, count=2))
    idle = max(_active_gpu_ids(routine, lease_id))
    limit = routine.inventory.keepalive_idle_reclaim_seconds

    def age_card(seconds: int) -> None:
        def write(session) -> None:  # type: ignore[no-untyped-def]
            session.scalar(select(LeaseResource).where(
                LeaseResource.lease_id == lease_id, LeaseResource.gpu_id == idle
            )).idle_since = utcnow() - timedelta(seconds=seconds)

        routine._write(write)

    age_card(limit - 5)
    # Repeat allocate (sets keep_idle=True) and explicit keep_idle heartbeat.
    repeated = tools.allocate(task="保活服半空", gpu_count=2)
    assert repeated["existing"] is True
    assert repeated["idle_reclaim_seconds"] == limit
    kept = routine.lease_view(ACTOR, lease_id=lease_id, task=None, project_id=None, keep_idle=True)["kept_idle"]
    assert [item["windows_left"] for item in kept if idle.endswith(item["gpu_id"])] == [0]
    assert _card(routine, lease_id, idle).keep_idle_windows == 0
    keep_idle_audits = routine._read(lambda session: session.scalars(
        select(AuditEvent).where(
            AuditEvent.resource_id == lease_id, AuditEvent.action == "lease.keep_idle"
        )
    ).all())
    assert keep_idle_audits == []

    # Crossing the keepalive idle window reclaims the idle card while keeping the busy one.
    age_card(limit + 5)
    routine.ingest_observation(_running_on_first_card(routine, lease_id, count=2))
    assert idle not in _active_gpu_ids(routine, lease_id)
    assert len(_active_gpu_ids(routine, lease_id)) == 1


def test_keepalive_idle_reclaim_honors_window_shorter_than_alert_threshold(routine, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """A 5-minute keepalive idle limit must not be blocked by the 10-minute alert window."""

    _enable_keepalive_policy(routine)
    monkeypatch.setattr(routine.inventory, "keepalive_idle_reclaim_seconds", 300)
    routine.ingest_observation(observation(count=1))
    applied = tools.allocate(task="五分钟回收")
    lease_id = applied["run"]
    assert applied["idle_reclaim_seconds"] == 300

    _age_idle(routine, lease_id, 305)
    assert tools.allocate(action="heartbeat", run=lease_id)["ok"]
    routine.ingest_observation(observation(count=1))
    assert _active_gpu_ids(routine, lease_id) == set()


def test_keepalive_server_never_reclaims_running_or_stale_cards(routine) -> None:  # type: ignore[no-untyped-def]
    """Fail-closed safety still holds: running cards and stale telemetry are never reclaimed."""

    _enable_keepalive_policy(routine)
    routine.ingest_observation(observation(count=2))
    running_id = tools.allocate(task="运行中不回收")["run"]
    idle_id = tools.allocate(task="过期不回收")["run"]
    routine.ingest_observation(_running_on_first_card(routine, running_id, count=2))

    # Running card has no idle streak and stays active even when aged on lease heartbeat.
    _age_idle(routine, running_id, routine.inventory.keepalive_idle_reclaim_seconds + 5)
    routine.ingest_observation(_running_on_first_card(routine, running_id, count=2))
    assert len(_active_gpu_ids(routine, running_id)) == 1
    assert _card(routine, running_id, next(iter(_active_gpu_ids(routine, running_id)))).idle_since is None

    # Stale telemetry on the idle card prevents reclaim even past the keepalive window.
    idle_gpu_id = next(iter(_active_gpu_ids(routine, idle_id)))
    _age_idle(routine, idle_id, routine.inventory.keepalive_idle_reclaim_seconds + 5)

    def make_stale(session) -> None:  # type: ignore[no-untyped-def]
        telemetry = session.get(TelemetryCurrent, idle_gpu_id)
        assert telemetry is not None
        telemetry.observed_at = utcnow() - timedelta(seconds=routine.collector.stale_after_seconds + 60)

    routine._write(make_stale)
    # Ingesting another endpoint triggers global lease reconciliation while
    # endpoint-a's telemetry remains stale.
    routine.ingest_observation(observation("endpoint-b", count=1))
    assert idle_gpu_id in _active_gpu_ids(routine, idle_id)


def test_mixed_lease_enforces_strict_reclaim_only_on_keepalive_server(routine) -> None:  # type: ignore[no-untyped-def]
    """On a multi-server lease, only cards on the keepalive-enabled server lose heartbeat protection."""

    _enable_keepalive_policy(routine, "endpoint-a")
    routine.ingest_observation(observation(count=1))
    lease_id = tools.allocate(task="混合两机")["run"]
    second = _hold_cards_on_second_server(routine, lease_id)
    routine.ingest_observation(observation("endpoint-b", count=1))
    first = (_active_gpu_ids(routine, lease_id) - {second}).pop()

    limit = routine.inventory.keepalive_idle_reclaim_seconds
    _age_idle(routine, lease_id, limit + 5)
    routine.lease_view(ACTOR, lease_id=lease_id, task=None, project_id=None)
    routine.ingest_observation(observation(count=1))
    routine.ingest_observation(observation("endpoint-b", count=1))

    assert first not in _active_gpu_ids(routine, lease_id)
    assert second in _active_gpu_ids(routine, lease_id)
