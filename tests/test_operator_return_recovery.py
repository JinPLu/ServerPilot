"""Fault injection around the only irreversible part of an operator return."""

from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from serverpilot.models import AuditEvent, Lease
from serverpilot.schemas import RequestCreate
from serverpilot.service import BrokerError
from serverpilot.timeutil import utcnow
from tests.helpers import age_out_processes, observation, process_for_gpu


def _task(service, task="work", *, count=1):
    owner = service.local_actor("lease-owner")
    request = RequestCreate.model_validate({
        "project_id": "project-a", "task_ref": task, "purpose": task,
        "duration_seconds": 3600, "constraints": {"gpu_count": count, "placement": "pack"},
    })
    return service.create_request(owner, request, idempotency_key=task)["lease"]


def _return(client, lease_id, key="return-task", actor="human"):
    return client.post(
        f"/api/v2/operator/leases/{lease_id}/release",
        headers={"X-ServerPilot-Actor": actor, "X-ServerPilot-Client": "desktop-app", "Idempotency-Key": key},
        json={"reason": "desktop release", "expected_epoch": 0},
    )


def _events(service, lease_id):
    return service._read(lambda session: session.scalars(select(AuditEvent.action).where(
        AuditEvent.resource_id == lease_id, AuditEvent.action.in_(["lease.released", "lease.processes_stopped"]),
    )).all())


def _pending(service, lease_id):
    return service._read(lambda session: session.get(Lease, lease_id).pending_return)


def test_lost_commit_never_replays_a_container_stop_even_after_restart(build_app, monkeypatch):
    app = build_app()
    service = app.state.service
    service.ingest_observation(observation(count=2))
    lease = _task(service)
    other = _task(service, "other")
    lease_id = lease["id"]
    uuid = lease["resources"][0]["gpus"][0]["gpu_uuid"]

    def driver_process(pid):
        return process_for_gpu(uuid, pid=pid).model_copy(update={"username": None, "executable": "[Not Found]"})

    service.ingest_observation(observation(count=2, processes=[driver_process(3111)]))
    calls = []

    async def stop(endpoint, plan, *, run):
        assert _pending(service, lease_id).recover_after is None
        calls.append(plan.unseen)
        return [{"pid": 32, "result": "stopped", "executable": "worker", "detail": None}]

    def fail_commit(*args, **kwargs):
        raise RuntimeError("lost write after stop")

    monkeypatch.setattr("serverpilot.api.stop_processes", stop)
    monkeypatch.setattr(service, "_remember_idempotency", fail_commit)
    with TestClient(app) as client:
        with pytest.raises(RuntimeError, match="lost write after stop"):
            _return(client, lease_id)
        assert _pending(service, lease_id).recover_after is not None
        assert _events(service, lease_id) == []

    restarted = build_app()
    recovered = restarted.state.service
    with TestClient(restarted) as client:
        age_out_processes(recovered)
        recovered.ingest_observation(observation(count=2, processes=[driver_process(5222)]))
        for key, actor in [("return-task", "human"), ("new-key", "human"), ("new-key", "operator")]:
            retry = _return(client, lease_id, key, actor)
            assert retry.status_code == 409 and retry.json()["error"]["code"] == "lease_return_pending"
        conflict = _return(client, other["id"])
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"
        owner = recovered.local_actor("lease-owner")
        current = next(item for item in recovered.snapshot(owner)["data"]["leases"] if item["id"] == lease_id)
        assert current["return_pending"] and not current["resources"] and current["gpu_ids"] == lease["gpu_ids"]
        assert current["manual_release"]["blocked_reason"] == "lease_return_pending"

        # A partial probe interrupts the usual absence grace. A single empty probe is insufficient.
        age_out_processes(recovered)
        recovered.ingest_observation(observation(count=2, observation_complete=False))
        recovered.ingest_observation(observation(count=2))
        assert _pending(recovered, lease_id) and _events(recovered, lease_id) == []
        age_out_processes(recovered)
        recovered.ingest_observation(observation(count=2))
        result = _return(client, lease_id).json()
        assert result["lease"]["state"] == "RELEASED" and not result["lease"]["return_pending"]
        assert result["recovered_after_interruption"] and "stopped_processes" not in result
        assert _return(client, lease_id).json() == result
        assert _events(recovered, lease_id) == ["lease.released"]
        assert calls == [[(3111, "[Not Found]")]]


def test_inflight_return_blocks_mutations_and_ignores_pre_restart_empty_cards(build_app):
    service = build_app().state.service
    service.ingest_observation(observation(count=2))
    lease = _task(service, count=2)
    lease_id = lease["id"]
    owner = service.local_actor("lease-owner")
    human = replace(service.local_actor("human"), role="operator")
    service.ingest_observation(observation(count=2, processes=[process_for_gpu("GPU-endpoint-a-0")]))
    service.prepare_operator_return(human, lease_id, reason="desktop release", idempotency_key="return-task")
    for mutate in (
        lambda: service.release_lease(owner, lease_id, reason="agent done", idempotency_key=None),
        lambda: service.resize_lease(owner, lease_id, add_request=None, remove_gpu_ids=lease["gpu_ids"],
                                     expected_epoch=None),
        lambda: service.task_holding(owner, "project-a", "work"),
        lambda: service.take_over_lease(replace(owner, session_id="new"), lease_id=lease_id, task=None,
                                        project_id="project-a", reason="restart"),
    ):
        with pytest.raises(BrokerError) as exc:
            mutate()
        assert exc.value.code == "lease_return_pending"

    # Expiry and a concurrent observation cannot release cards while a stop might still run.
    def expire(session):
        session.get(Lease, lease_id).expires_at = utcnow() - timedelta(seconds=1)

    service._write(expire)
    age_out_processes(service)
    service.ingest_observation(observation(count=2))
    assert _pending(service, lease_id).recover_after is None
    before_restart = utcnow()
    service.shutdown()
    restarted = build_app()
    recovered = restarted.state.service
    with TestClient(restarted) as client:
        # A hard exit left an in-flight marker. No error handler ran.
        assert _pending(recovered, lease_id).recover_after is not None
        recovered.ingest_observation(observation("endpoint-b", count=1))
        recovered.ingest_observation(observation(count=2, observed_at=before_restart))
        recovered.ingest_observation(observation(count=2, observation_complete=False))
        recovered.ingest_observation(observation(count=1))
        assert _pending(recovered, lease_id) and _events(recovered, lease_id) == []
        recovered.ingest_observation(observation(count=2))
        assert _return(client, lease_id).json()["recovered_after_interruption"]
        assert _events(recovered, lease_id) == ["lease.released"]
