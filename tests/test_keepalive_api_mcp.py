from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from serverpilot import API_CAPABILITIES, mcp_server
from serverpilot.adapters import AdapterCommandError
from serverpilot.api import (
    _keepalive_adapter_failure_code,
    _public_error_message,
    _public_keepalive_result,
    claim_candidate_endpoint_ids,
)
from serverpilot.client import BrokerClientError, parse_broker_response
from serverpilot.config import SSH_BUDGETS, InventoryConfig, ServerGroupConfig
from serverpilot.keepalive_protocol import (
    KEEPALIVE_WORKER_MARKER,
    KeepaliveAttestationResponse,
    KeepaliveGPUResult,
    KeepaliveResponse,
    KeepaliveTargets,
    KeepaliveWorkerAttestation,
)
from serverpilot.mcp_server import _refusal, mcp
from serverpilot.models import AuditEvent, KeepaliveCurrent, Lease
from serverpilot.schemas import RequestCreate
from serverpilot.service import BrokerError
from tests.helpers import age_out_processes, observation, process_for_gpu, tools

GPU_UUIDS = (
    "GPU-00000000-0000-0000-0000-000000000001",
    "GPU-00000000-0000-0000-0000-000000000002",
)
EIGHT_GPU_UUIDS = tuple(f"GPU-00000000-0000-0000-0000-{index:012d}" for index in range(1, 9))


def _keepalive(enabled: bool, **targets: int) -> dict[str, object]:
    """A keepalive request body: the server's targets, the defaults unless given."""

    return {"enabled": enabled, **{**KeepaliveTargets().as_dict(), **targets}}


class FakeKeepaliveAdapter:
    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.calls: list[tuple[str, bool, tuple[str, ...]]] = []
        self.targets: list[KeepaliveTargets] = []
        self.attest_calls: list[tuple[str, tuple[str, ...]]] = []
        self.active_pids: dict[str, int] = {}
        self.attested_pids: dict[str, int] = {}
        self.driver_pids: dict[str, int] = {}
        self._next_driver_pid = 4_000

    async def set_enabled(self, endpoint, enabled: bool, gpu_uuids: list[str]) -> KeepaliveResponse:  # type: ignore[no-untyped-def]
        requested = tuple(gpu_uuids)
        self.calls.append((endpoint.id, enabled, requested))
        self.targets.append(endpoint.keepalive_targets)
        if self.failure is not None:
            raise self.failure
        results: list[KeepaliveGPUResult] = []
        for gpu_uuid in requested:
            if enabled:
                if gpu_uuid not in self.active_pids:
                    # One helper worker has two relevant identities: a PID in
                    # the helper namespace and the NVIDIA-driver PID which
                    # the collector sees.  A new worker gets fresh values for
                    # both; retaining an old driver PID after a stop would
                    # incorrectly model a valid post-release restore as an
                    # attestation mismatch.
                    self._next_driver_pid += 1
                    driver_pid = self._next_driver_pid
                    self.active_pids[gpu_uuid] = driver_pid
                    self.driver_pids[gpu_uuid] = driver_pid
                    self.attested_pids[gpu_uuid] = 100_000 + driver_pid
                results.append(
                    KeepaliveGPUResult(
                        gpu_uuid=gpu_uuid,
                        status="running",
                        outcome="started",
                    )
                )
            else:
                existed = gpu_uuid in self.active_pids
                self.active_pids.pop(gpu_uuid, None)
                self.attested_pids.pop(gpu_uuid, None)
                self.driver_pids.pop(gpu_uuid, None)
                results.append(
                    KeepaliveGPUResult(
                        gpu_uuid=gpu_uuid,
                        status="stopped",
                        outcome="stopped" if existed else "unchanged",
                    )
                )
        return KeepaliveResponse(enabled=enabled, results=tuple(results))

    async def attest_workers(self, endpoint, gpu_uuids: list[str]) -> KeepaliveAttestationResponse:  # type: ignore[no-untyped-def]
        requested = tuple(gpu_uuids)
        self.attest_calls.append((endpoint.id, requested))
        workers: list[KeepaliveWorkerAttestation] = []
        for gpu_uuid in requested:
            pid = self.attested_pids.get(gpu_uuid, self.active_pids.get(gpu_uuid))
            if pid is None:
                raise AdapterCommandError("missing fake keepalive worker")
            driver_pid = self.driver_pids.get(gpu_uuid, self.active_pids.get(gpu_uuid))
            if driver_pid is None:
                raise AdapterCommandError("missing fake keepalive driver worker")
            workers.append(
                KeepaliveWorkerAttestation(
                    gpu_uuid=gpu_uuid,
                    pid=pid,
                    driver_pid=driver_pid,
                    boot_id=f"boot-{endpoint.id}",
                    start_time_ticks=100_000 + pid,
                    worker_marker=KEEPALIVE_WORKER_MARKER,
                )
            )
        return KeepaliveAttestationResponse(workers=tuple(workers))


class PartiallyFailingStopAdapter(FakeKeepaliveAdapter):
    def __init__(self, fail_gpu_uuid: str) -> None:
        super().__init__()
        self.fail_gpu_uuid = fail_gpu_uuid

    async def set_enabled(self, endpoint, enabled: bool, gpu_uuids: list[str]) -> KeepaliveResponse:  # type: ignore[no-untyped-def]
        if not enabled and self.fail_gpu_uuid in gpu_uuids:
            self.calls.append((endpoint.id, enabled, tuple(gpu_uuids)))
            raise AdapterCommandError("one GPU stop failed", uncertain=True)
        return await super().set_enabled(endpoint, enabled, gpu_uuids)



class UnreachableStopAdapter(FakeKeepaliveAdapter):
    """The stop preflight never reaches the helper, so nothing is stopped."""

    async def set_enabled(self, endpoint, enabled: bool, gpu_uuids: list[str]) -> KeepaliveResponse:  # type: ignore[no-untyped-def]
        if not enabled:
            self.calls.append((endpoint.id, enabled, tuple(gpu_uuids)))
            raise AdapterCommandError(
                "keepalive_helper_unreachable: protocol-info probe timed out",
                uncertain=False,
            )
        return await super().set_enabled(endpoint, enabled, gpu_uuids)



class OrphaningStartAdapter(FakeKeepaliveAdapter):
    """The start lands, then the helper becomes unreachable for the attestation
    and for the cleanup, which leaves a worker no lease points at."""

    def __init__(self) -> None:
        super().__init__()
        self.reachable = True

    def _unreachable(self) -> AdapterCommandError:
        return AdapterCommandError(
            "keepalive_helper_unreachable: protocol-info probe timed out", uncertain=False
        )

    async def set_enabled(self, endpoint, enabled: bool, gpu_uuids: list[str]) -> KeepaliveResponse:  # type: ignore[no-untyped-def]
        if not self.reachable:
            self.calls.append((endpoint.id, enabled, tuple(gpu_uuids)))
            raise self._unreachable()
        result = await super().set_enabled(endpoint, enabled, gpu_uuids)
        if enabled:
            self.reachable = False
        return result

    async def attest_workers(self, endpoint, gpu_uuids: list[str]) -> KeepaliveAttestationResponse:  # type: ignore[no-untyped-def]
        if not self.reachable:
            raise self._unreachable()
        return await super().attest_workers(endpoint, gpu_uuids)

class StopSucceedsThenReportsFailureAdapter(FakeKeepaliveAdapter):
    async def set_enabled(self, endpoint, enabled: bool, gpu_uuids: list[str]) -> KeepaliveResponse:  # type: ignore[no-untyped-def]
        result = await super().set_enabled(endpoint, enabled, gpu_uuids)
        if not enabled:
            raise AdapterCommandError("stop reported failure after disable", uncertain=True)
        return result


class PartiallyStartingBatchAdapter(FakeKeepaliveAdapter):
    async def set_enabled(self, endpoint, enabled: bool, gpu_uuids: list[str]) -> KeepaliveResponse:  # type: ignore[no-untyped-def]
        requested = tuple(gpu_uuids)
        self.calls.append((endpoint.id, enabled, requested))
        if enabled:
            self.active_pids[requested[0]] = 9_001
            raise AdapterCommandError("batch start failed after first GPU", uncertain=True)
        for gpu_uuid in requested:
            self.active_pids.pop(gpu_uuid, None)
        return KeepaliveResponse(
            enabled=False,
            results=tuple(
                KeepaliveGPUResult(
                    gpu_uuid=gpu_uuid,
                    status="stopped",
                    outcome="stopped" if index == 0 else "unchanged",
                )
                for index, gpu_uuid in enumerate(requested)
            ),
        )


class FakeTargetedCollector:
    def __init__(
        self,
        adapter: FakeKeepaliveAdapter,
        *,
        fail: bool = False,
        unmanaged_gpu_uuids: tuple[str, ...] = (),
        gpu_uuids: tuple[str, ...] = GPU_UUIDS,
    ) -> None:
        self.adapter = adapter
        self.fail = fail
        self.unmanaged_gpu_uuids = unmanaged_gpu_uuids
        self.gpu_uuids = gpu_uuids
        self.calls: list[tuple[list[str], int]] = []

    def processes(self) -> list:  # type: ignore[type-arg]
        keepers = [
            process_for_gpu(gpu_uuid, pid=pid)
            for gpu_uuid, pid in sorted(self.adapter.active_pids.items())
        ]
        foreign = [
            process_for_gpu(gpu_uuid, pid=8_000 + index)
            for index, gpu_uuid in enumerate(self.unmanaged_gpu_uuids, start=1)
        ]
        return [*keepers, *foreign]

    async def collect_selected(self, service, endpoints):  # type: ignore[no-untyped-def]
        assert endpoints is not None
        endpoint_ids = [endpoint.id for endpoint in endpoints]
        self.calls.append(endpoint_ids)
        if self.fail:
            return {endpoint_ids[0]: {"error": "FakeFailure"}}
        value = service.ingest_observation(
            observation(
                endpoint_ids[0],
                count=len(self.gpu_uuids),
                gpu_uuids=list(self.gpu_uuids),
                processes=self.processes(),
                observed_at=datetime.now(UTC),
            )
        )
        return {endpoint_ids[0]: value}


class ResidualProcessCollector(FakeTargetedCollector):
    def __init__(
        self,
        adapter: FakeKeepaliveAdapter,
        residual_gpu_uuid: str,
        *,
        fail: bool = False,
        unmanaged_gpu_uuids: tuple[str, ...] = (),
        gpu_uuids: tuple[str, ...] = GPU_UUIDS,
    ) -> None:
        super().__init__(
            adapter,
            fail=fail,
            unmanaged_gpu_uuids=unmanaged_gpu_uuids,
            gpu_uuids=gpu_uuids,
        )
        self.residual_gpu_uuid = residual_gpu_uuid

    def processes(self) -> list:  # type: ignore[type-arg]
        procs = super().processes()
        stopped = any(
            not enabled and self.residual_gpu_uuid in uuids
            for _endpoint_id, enabled, uuids in self.adapter.calls
        )
        if not stopped or self.residual_gpu_uuid in self.adapter.active_pids:
            return procs
        return [*procs, process_for_gpu(self.residual_gpu_uuid, pid=8_888)]


class BlockingKeepaliveAdapter(FakeKeepaliveAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.cleaned = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._release: asyncio.Future[None] | None = None

    async def set_enabled(self, endpoint, enabled: bool, gpu_uuids: list[str]) -> KeepaliveResponse:  # type: ignore[no-untyped-def]
        requested = tuple(gpu_uuids)
        self.calls.append((endpoint.id, enabled, requested))
        if enabled:
            for index, gpu_uuid in enumerate(requested, start=1):
                self.active_pids[gpu_uuid] = 7_000 + index
            self._loop = asyncio.get_running_loop()
            self._release = self._loop.create_future()
            self.started.set()
            await self._release
            raise AdapterCommandError("blocked start failed", uncertain=True)
        for gpu_uuid in requested:
            self.active_pids.pop(gpu_uuid, None)
        self.cleaned.set()
        return KeepaliveResponse(
            enabled=False,
            results=tuple(
                KeepaliveGPUResult(
                    gpu_uuid=gpu_uuid,
                    status="stopped",
                    outcome="unchanged",
                )
                for gpu_uuid in requested
            ),
        )

    def release(self) -> None:
        assert self._loop is not None
        assert self._release is not None
        self._loop.call_soon_threadsafe(
            lambda: (
                self._release is not None
                and not self._release.done()
                and self._release.set_result(None)
            )
        )


class PeriodicFakeCollector:
    def __init__(self) -> None:
        self.calls = 0
        self.second_collection = threading.Event()
        self.control_dir = Path("/tmp/serverpilot-test-periodic-collector")

    async def observe_and_ingest(self, service, endpoint):  # type: ignore[no-untyped-def]
        self.calls += 1
        result = service.ingest_observation(
            observation(
                endpoint.id,
                count=1,
                gpu_uuids=[GPU_UUIDS[0]],
                observed_at=datetime.now(UTC),
            )
        )
        if self.calls >= 2:
            self.second_collection.set()
        return result


class WorkloadConflictCollector(FakeTargetedCollector):
    def __init__(self, adapter: FakeKeepaliveAdapter) -> None:
        super().__init__(adapter)
        self.conflict_created = False

    async def collect_selected(self, service, endpoints):  # type: ignore[no-untyped-def]
        if self.adapter.active_pids and not self.conflict_created:
            second_gpu_id = f"endpoint-a:{GPU_UUIDS[1]}"
            service.create_request(
                service.local_actor("agent-a"),
                RequestCreate.model_validate(
                    {
                        "project_id": "project-a",
                        "task_ref": "keepalive-batch-second-gpu-conflict",
                        "purpose": "create a legal conflict after the transition plan",
                        "duration_seconds": 600,
                        "constraints": {
                            "gpu_count": 1,
                            "placement": "exact",
                            "gpu_ids": [second_gpu_id],
                        },
                    }
                ),
                idempotency_key="keepalive-batch-second-gpu-conflict",
            )
            self.conflict_created = True
        return await super().collect_selected(service, endpoints)


def _keepalive_app(
    build_app,
    inventory: InventoryConfig,
    *,
    adapter: FakeKeepaliveAdapter,
    collector: FakeTargetedCollector,
):
    configured = inventory.model_copy(deep=True)
    configured.collector.enabled = False
    configured.endpoints[0].keepalive_adapter_id = "server-script-v1"
    configured.endpoints[0].expected_gpu_count = len(collector.gpu_uuids)
    # These tests are about the reclaim/restart mechanics themselves, and they
    # run on the real clock with no way to travel forward. The start cooldown
    # after a workload release would make several of them wait ten minutes for
    # a keeper they are trying to observe, so it is turned off here; the
    # cooldown's own behaviour is covered by
    # test_keepalive_service.py::test_keepalive_start_is_blocked_during_workload_release_cooldown.
    configured.keepalive_start_cooldown_seconds = 0
    resolved: list[str] = []

    def resolve(adapter_id: str):  # type: ignore[no-untyped-def]
        resolved.append(adapter_id)
        return adapter

    app = build_app(
        "keepalive-api",
        inventory_config=configured,
        collector=collector,
        keepalive_adapter_resolver=resolve,
    )
    app.state.service.ingest_observation(
        observation(
            count=len(collector.gpu_uuids),
            gpu_uuids=list(collector.gpu_uuids),
            processes=collector.processes(),
            observed_at=datetime.now(UTC),
        )
    )
    return app, resolved


def _headers(key: str) -> dict[str, str]:
    return {"X-ServerPilot-Actor": "agent-a", "Idempotency-Key": key}


def test_keepalive_api_sets_desired_policy_and_reconciles_each_eligible_gpu(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter, unmanaged_gpu_uuids=(GPU_UUIDS[1],))
    app, resolved = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("keep-on"),
    )

    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["keepalive"] == {
        "endpoint_id": "endpoint-a",
        "enabled": True,
        "policy": "idle_keepalive",
        "desired": "ON",
        "actual": "ON",
        "state": "ON",
        "configured": True,
        "active_gpu_count": 1,
        "error_gpu_count": 0,
        "eligible_idle_gpu_count": 0,
    }
    serialized = enabled.text.lower()
    assert "lease_id" not in serialized
    assert "pid" not in serialized
    assert "gpu_uuid" not in serialized
    assert adapter.calls == [("endpoint-a", True, (GPU_UUIDS[0],))]
    assert collector.calls == [["endpoint-a"]]
    assert resolved == ["server-script-v1"]

    disabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(False),
        headers=_headers("keep-off"),
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["keepalive"] == {
        "endpoint_id": "endpoint-a",
        "enabled": False,
        "policy": "disabled",
        "desired": "OFF",
        "actual": "OFF",
        "state": "OFF",
        "configured": True,
        "active_gpu_count": 0,
        "error_gpu_count": 0,
        "eligible_idle_gpu_count": 0,
    }
    assert adapter.calls[-1] == ("endpoint-a", False, (GPU_UUIDS[0],))
    assert collector.calls[-1] == ["endpoint-a"]


def test_periodic_collection_reconciles_then_resumes_without_a_duplicate_reconcile(
    build_app, inventory: InventoryConfig
) -> None:
    """A collection that lands while a reconcile is in flight does not queue a second.

    Collection must not wait for the reconcile it triggered, and must not stack
    up another one for the same endpoint behind it. The assertions below are in
    this order on purpose: the second collection has to be observed *while* the
    first reconcile is still blocked, because that is the only moment at which
    a duplicate could be created.
    """

    configured = inventory.model_copy(deep=True)
    configured.collector.enabled = True
    configured.collector.interval_seconds = 1
    configured.endpoints = [configured.endpoints[0]]
    configured.endpoints[0].keepalive_adapter_id = "server-script-v1"
    configured.endpoints[0].keepalive_policy = "idle_keepalive"
    configured.endpoints[0].expected_gpu_count = 1
    adapter = BlockingKeepaliveAdapter()
    collector = PeriodicFakeCollector()
    app = build_app(
        "periodic-collector",
        inventory_config=configured,
        project_root=Path(__file__).resolve().parents[1],
        collector=collector,
        keepalive_adapter_resolver=lambda _adapter_id: adapter,
    )

    with TestClient(app):
        assert adapter.started.wait(timeout=2)
        # Still blocked in the first reconcile, and collection has moved on.
        assert collector.second_collection.wait(timeout=2)
        assert adapter.calls == [("endpoint-a", True, (GPU_UUIDS[0],))]
        adapter.release()
        assert adapter.cleaned.wait(timeout=2)

    assert adapter.calls == [
        ("endpoint-a", True, (GPU_UUIDS[0],)),
        ("endpoint-a", False, (GPU_UUIDS[0],)),
    ]


def test_routine_claim_waits_for_inflight_keeper_start_on_same_endpoint(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = BlockingKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            toggle_task = asyncio.create_task(
                client.post(
                    "/api/v2/endpoints/endpoint-a/keepalive",
                    json=_keepalive(True),
                    headers=_headers("blocked-start-race"),
                )
            )
            assert await asyncio.to_thread(adapter.started.wait, 2)
            claim_task = asyncio.create_task(
                client.post(
                    "/api/v2/leases",
                    json={
                        "project": "project-a",
                        "task": "claim-during-keeper-start",
                        "gpu_count": 1,
                        "server_id": "endpoint-a",
                    },
                    headers={"X-ServerPilot-Actor": "agent-a"},
                )
            )
            await asyncio.sleep(0.2)
            assert not claim_task.done()
            adapter.release()
            return await toggle_task, await claim_task

    toggle, claim = asyncio.run(scenario())
    assert toggle.status_code == 503
    assert claim.status_code == 200
    assert claim.json()["lease"]["gpu_ids"] == [
        "endpoint-a:GPU-00000000-0000-0000-0000-000000000001"
    ]


def _endpoint_b_observation() -> object:
    return observation(
        "endpoint-b",
        count=2,
        gpu_uuids=[
            "GPU-00000000-0000-0000-0000-0000000000b1",
            "GPU-00000000-0000-0000-0000-0000000000b2",
        ],
    )


def test_claim_candidate_endpoint_ids_pins_groups_or_all_hosts() -> None:
    endpoints = [
        SimpleNamespace(
            id="endpoint-a", server_group_id="group-a", keepalive_adapter_id="server-script-v1"
        ),
        SimpleNamespace(
            id="endpoint-b", server_group_id="group-a", keepalive_adapter_id="server-script-v1"
        ),
        SimpleNamespace(
            id="endpoint-c", server_group_id="group-b", keepalive_adapter_id="server-script-v1"
        ),
        # No keeper to race with, so nothing to lock: a claim can never reclaim
        # from this host, and locking it would only stall its reconcile pass.
        SimpleNamespace(id="endpoint-d", server_group_id="group-b", keepalive_adapter_id=None),
    ]

    def request(**constraints: object) -> RequestCreate:
        payload = {"gpu_count": 1, **constraints}
        return RequestCreate.model_validate(
            {
                "project_id": "project-a",
                "task_ref": "lock-set",
                "purpose": "lock set",
                "constraints": payload,
            }
        )

    assert claim_candidate_endpoint_ids(
        request(endpoint_ids=["endpoint-a"]), endpoints
    ) == {"endpoint-a"}
    assert claim_candidate_endpoint_ids(
        request(server_group_ids=["group-b"]), endpoints
    ) == {"endpoint-c"}
    assert claim_candidate_endpoint_ids(
        request(server_group_ids=["group-a"]), endpoints
    ) == {"endpoint-a", "endpoint-b"}
    assert claim_candidate_endpoint_ids(request(), endpoints) == {
        "endpoint-a",
        "endpoint-b",
        "endpoint-c",
    }
    assert claim_candidate_endpoint_ids(request(endpoint_ids=["endpoint-d"]), endpoints) == set()
    assert claim_candidate_endpoint_ids(
        request(endpoint_ids=["endpoint-a"], server_group_ids=["group-b"]),
        endpoints,
    ) == {"endpoint-a"}


def test_pinned_claims_on_different_endpoints_do_not_block_each_other(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = BlockingKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    app.state.service.ingest_observation(_endpoint_b_observation())

    async def scenario() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            toggle_task = asyncio.create_task(
                client.post(
                    "/api/v2/endpoints/endpoint-a/keepalive",
                    json=_keepalive(True),
                    headers=_headers("blocked-a-other-b"),
                )
            )
            assert await asyncio.to_thread(adapter.started.wait, 2)
            other = asyncio.create_task(
                client.post(
                    "/api/v2/leases",
                    json={
                        "project": "project-a",
                        "task": "claim-b-while-a-blocked",
                        "gpu_count": 1,
                        "server_id": "endpoint-b",
                    },
                    headers={"X-ServerPilot-Actor": "agent-a"},
                )
            )
            done, _pending = await asyncio.wait({other}, timeout=1)
            assert other in done
            other_response = other.result()
            unscoped = asyncio.create_task(
                client.post(
                    "/api/v2/leases",
                    json={
                        "project": "project-a",
                        "task": "claim-unscoped-while-a-blocked",
                        "gpu_count": 1,
                    },
                    headers={"X-ServerPilot-Actor": "agent-a"},
                )
            )
            await asyncio.sleep(0.2)
            assert not unscoped.done()
            adapter.release()
            await toggle_task
            await unscoped
            return other_response

    claimed = asyncio.run(scenario())
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["lease"]["gpu_ids"] == [
        "endpoint-b:GPU-00000000-0000-0000-0000-0000000000b1"
    ]


def test_claims_on_different_server_groups_do_not_block_each_other(
    build_app, inventory: InventoryConfig
) -> None:
    configured = inventory.model_copy(deep=True)
    configured.collector.enabled = False
    configured.server_groups = [
        ServerGroupConfig(id="group-a", display_name="A", workspace_path="/srv/a"),
        ServerGroupConfig(id="group-b", display_name="B", workspace_path="/srv/b"),
    ]
    configured.endpoints[0].server_group_id = "group-a"
    configured.endpoints[0].keepalive_adapter_id = "server-script-v1"
    configured.endpoints[0].expected_gpu_count = 2
    configured.endpoints[0].workspace_path = None
    configured.endpoints[1].server_group_id = "group-b"
    configured.endpoints[1].workspace_path = None
    adapter = BlockingKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app = build_app(
        "grouped-claim-locks",
        inventory_config=configured,
        collector=collector,
        keepalive_adapter_resolver=lambda _adapter_id: adapter,
    )
    app.state.service.ingest_observation(
        observation(
            "endpoint-a",
            count=2,
            gpu_uuids=list(GPU_UUIDS),
            processes=[],
            observed_at=datetime.now(UTC),
        )
    )
    app.state.service.ingest_observation(_endpoint_b_observation())

    async def scenario() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            toggle_task = asyncio.create_task(
                client.post(
                    "/api/v2/endpoints/endpoint-a/keepalive",
                    json=_keepalive(True),
                    headers=_headers("blocked-group-a"),
                )
            )
            assert await asyncio.to_thread(adapter.started.wait, 2)
            other = asyncio.create_task(
                client.post(
                    "/api/v2/leases",
                    json={
                        "project": "project-a",
                        "task": "claim-group-b-while-a-blocked",
                        "gpu_count": 1,
                        "server_group_id": "group-b",
                    },
                    headers={"X-ServerPilot-Actor": "agent-a"},
                )
            )
            done, _pending = await asyncio.wait({other}, timeout=1)
            assert other in done
            other_response = other.result()
            adapter.release()
            await toggle_task
            return other_response

    claimed = asyncio.run(scenario())
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["lease"]["gpu_ids"] == [
        "endpoint-b:GPU-00000000-0000-0000-0000-0000000000b1"
    ]


def test_shutdown_waits_for_inflight_start_cleanup_without_leaving_ownership(
    build_app, inventory: InventoryConfig
) -> None:
    configured = inventory.model_copy(deep=True)
    configured.collector.enabled = True
    configured.collector.interval_seconds = 1
    configured.endpoints = [configured.endpoints[0]]
    configured.endpoints[0].keepalive_adapter_id = "server-script-v1"
    configured.endpoints[0].keepalive_policy = "idle_keepalive"
    configured.endpoints[0].expected_gpu_count = 1
    adapter = BlockingKeepaliveAdapter()
    collector = PeriodicFakeCollector()
    app = build_app(
        "shutdown-inflight",
        inventory_config=configured,
        project_root=Path(__file__).resolve().parents[1],
        collector=collector,
        keepalive_adapter_resolver=lambda _adapter_id: adapter,
    )
    client = TestClient(app)
    client.__enter__()
    shutdown_thread: threading.Thread | None = None
    try:
        assert adapter.started.wait(timeout=2)
        assert adapter.active_pids == {GPU_UUIDS[0]: 7_001}
        collector_stopped = threading.Event()
        assert adapter._loop is not None
        adapter._loop.call_soon_threadsafe(
            app.state.collector_task.add_done_callback,
            lambda _task: collector_stopped.set(),
        )
        shutdown_thread = threading.Thread(
            target=lambda: client.__exit__(None, None, None),
            daemon=True,
        )
        shutdown_thread.start()
        assert collector_stopped.wait(timeout=2)
        assert shutdown_thread.is_alive()
        assert adapter.active_pids == {GPU_UUIDS[0]: 7_001}

        adapter.release()
        shutdown_thread.join(timeout=2)
        assert not shutdown_thread.is_alive()
    finally:
        if shutdown_thread is None or shutdown_thread.is_alive():
            adapter.release()
            if shutdown_thread is None:
                client.__exit__(None, None, None)
            else:
                shutdown_thread.join(timeout=2)

    assert adapter.cleaned.is_set()
    assert adapter.active_pids == {}
    with app.state.service.database.session() as session:
        assert session.scalars(select(Lease).where(Lease.kind == "keepalive")).all() == []


def test_keepalive_api_starts_sibling_when_one_gpu_has_workload_conflict(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    service = app.state.service
    actor = service.local_actor("agent-a")
    service.create_request(
        actor,
        RequestCreate.model_validate(
            {
                "project_id": "project-a",
                "task_ref": "conflict-before-keepalive",
                "purpose": "test one-GPU isolation",
                "duration_seconds": 600,
                "constraints": {"gpu_count": 1, "placement": "pack"},
            }
        ),
        idempotency_key="conflict-before-keepalive-claim",
    )
    started_at = datetime.now(UTC)
    initial = process_for_gpu(GPU_UUIDS[0]).model_copy(update={"process_started_at": started_at})
    service.ingest_observation(
        observation(
            count=len(GPU_UUIDS),
            gpu_uuids=list(GPU_UUIDS),
            processes=[initial],
            observed_at=datetime.now(UTC),
        )
    )
    replacement = initial.model_copy(
        update={"process_started_at": started_at + timedelta(seconds=10)}
    )
    # A materially changed process identity on the same GPU is observed twice,
    # which is the service's conflict threshold.
    service.ingest_observation(
        observation(
            count=len(GPU_UUIDS),
            gpu_uuids=list(GPU_UUIDS),
            processes=[replacement],
            observed_at=datetime.now(UTC),
        )
    )
    service.ingest_observation(
        observation(
            count=len(GPU_UUIDS),
            gpu_uuids=list(GPU_UUIDS),
            processes=[replacement],
            observed_at=datetime.now(UTC),
        )
    )

    enabled = TestClient(app).post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("conflict-sibling-keepalive"),
    )

    assert enabled.status_code == 200, enabled.text
    assert adapter.calls == [("endpoint-a", True, (GPU_UUIDS[1],))]
    assert enabled.json()["keepalive"]["active_gpu_count"] == 1


def test_keepalive_api_disable_without_managed_coverage_never_targets_foreign_gpu(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter, unmanaged_gpu_uuids=(GPU_UUIDS[0],))
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    response = TestClient(app).post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(False),
        headers=_headers("stop-foreign"),
    )

    assert response.status_code == 200, response.text
    assert response.json()["keepalive"]["policy"] == "disabled"
    assert adapter.calls == []
    assert collector.calls == []


def test_endpoint_operator_can_clear_empty_internal_keepalive_lease(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    service = app.state.service
    actor = service.local_actor("agent-a")
    service.configure_keepalive_policy(
        actor, "endpoint-a", "idle_keepalive", idempotency_key="cleanup-policy-on"
    )
    observation_not_before = datetime.now(UTC)
    adapter.active_pids[GPU_UUIDS[0]] = 4_001
    service.ingest_observation(
        observation(
            count=len(GPU_UUIDS),
            gpu_uuids=list(GPU_UUIDS),
            processes=collector.processes(),
            observed_at=datetime.now(UTC),
        )
    )
    begun = service.activate_keepalives(
        actor,
        "endpoint-a",
        ["endpoint-a:GPU-00000000-0000-0000-0000-000000000001"],
        observation_not_before=observation_not_before,
        idempotency_key="cleanup-activate",
    )
    lease_id = str(begun["keepalives"][0]["lease_id"])
    adapter.active_pids.clear()
    # The worker is gone, and this recovery path still wants the card to show
    # no process: one listing without it is not that proof, its last sighting
    # having aged out is.
    age_out_processes(service)
    service.configure_keepalive_policy(
        actor, "endpoint-a", "disabled", idempotency_key="cleanup-policy-off"
    )

    response = TestClient(app).post(
        f"/api/v2/endpoints/endpoint-a/leases/{lease_id}/release-empty",
        headers=_headers("cleanup-empty-keepalive"),
    )

    assert response.status_code == 200, response.text
    assert response.json()["released"] is True
    assert response.json()["lease"]["kind"] == "keepalive"
    assert collector.calls[-1] == ["endpoint-a"]


def test_keepalive_stop_releases_empty_sibling_when_another_gpu_stop_is_uncertain(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = PartiallyFailingStopAdapter(GPU_UUIDS[1])
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("partial-stop-on"),
    )
    assert enabled.status_code == 200, enabled.text

    disabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(False),
        headers=_headers("partial-stop-off"),
    )
    assert disabled.status_code == 409, disabled.text
    assert disabled.json()["error"]["code"] == "keepalive_partial_stop"
    assert adapter.calls[-2:] == [
        ("endpoint-a", False, (GPU_UUIDS[0],)),
        ("endpoint-a", False, (GPU_UUIDS[1],)),
    ]
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    states_by_uuid = {gpu["gpu_uuid"]: gpu["state"] for gpu in snapshot["gpus"]}
    assert states_by_uuid[GPU_UUIDS[0]] == "AVAILABLE"
    assert states_by_uuid[GPU_UUIDS[1]] in {"KEEPALIVE", "CONFLICT"}


def test_keepalive_api_missing_endpoint_does_not_resolve_adapter_or_collect(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    response = TestClient(app).post(
        "/api/v2/endpoints/missing/keepalive",
        json=_keepalive(False),
        headers=_headers("missing-stop"),
    )

    assert response.status_code == 404
    assert adapter.calls == []
    assert collector.calls == []


def test_keepalive_api_strict_body_and_mutation_headers(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)
    path = "/api/v2/endpoints/endpoint-a/keepalive"
    assert client.post(path, json=_keepalive(True)).status_code == 422
    assert client.post(path, json={"enabled": True}, headers=_headers("bare")).status_code == 422
    invalid = client.post(
        path,
        json={**_keepalive(True), "gpu_uuids": [GPU_UUIDS[0]]},
        headers=_headers("strict"),
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "validation_error"
    policy = client.post(path, json={"policy": "idle_keepalive"}, headers=_headers("strict-policy"))
    assert policy.status_code == 422
    assert policy.json()["error"]["code"] == "validation_error"
    generic_patch = client.patch(
        "/api/v2/endpoints/endpoint-a",
        json={"keepalive_policy": "idle_keepalive"},
        headers=_headers("strict-generic-patch"),
    )
    assert generic_patch.status_code == 422
    assert generic_patch.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize("failure_kind", ["adapter", "collector"])
def test_keepalive_api_failures_are_reported_as_errors(
    build_app, inventory: InventoryConfig, failure_kind: str
) -> None:
    adapter = FakeKeepaliveAdapter(
        failure=AdapterCommandError("remote secret", uncertain=True)
        if failure_kind == "adapter"
        else None
    )
    collector = FakeTargetedCollector(adapter, fail=failure_kind == "collector")
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    response = TestClient(app).post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers(failure_kind),
    )

    assert response.status_code == 503
    assert "remote secret" not in response.text
    summary = app.state.service.get_endpoint_keepalive_summary("endpoint-a")["keepalive"]
    assert summary["policy"] == "idle_keepalive"
    assert summary["desired"] == "ON"
    assert summary["actual"] == "ERROR"
    assert summary["active_gpu_count"] == 0
    assert summary["error_gpu_count"] == len(GPU_UUIDS)
    assert len({reason["reason"] for reason in summary["reasons"]}) == 1
    snapshot = app.state.service.snapshot(app.state.service.local_actor("agent-a"))["data"]
    assert snapshot["summary"]["available_gpus"] == len(GPU_UUIDS)
    assert app.state.service.list_leases(app.state.service.local_actor("agent-a"))["data"] == []


def test_incompatible_helper_is_reported_without_cleanup_mutation(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter(
        failure=AdapterCommandError(
            "keepalive_helper_incompatible: expected schema 3",
            uncertain=False,
        )
    )
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    response = TestClient(app).post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("incompatible-helper"),
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "keepalive_helper_incompatible"
    assert adapter.calls == [("endpoint-a", True, GPU_UUIDS)]
    summary = app.state.service.get_endpoint_keepalive_summary("endpoint-a")["keepalive"]
    assert summary["actual"] == "ERROR"
    assert summary["reasons"][0]["reason"] == (
        "远端占卡 helper 版本或能力不匹配；请先完成该服务器的 helper 升级。"
    )


def test_incompatible_helper_on_stop_is_not_collapsed_to_partial_stop(
    build_app, inventory: InventoryConfig
) -> None:
    class StopIncompatibleAdapter(FakeKeepaliveAdapter):
        async def set_enabled(  # type: ignore[no-untyped-def]
            self, endpoint, enabled: bool, gpu_uuids: list[str]
        ) -> KeepaliveResponse:
            if not enabled:
                self.calls.append((endpoint.id, enabled, tuple(gpu_uuids)))
                raise AdapterCommandError(
                    "keepalive_helper_incompatible: expected schema 3",
                    uncertain=False,
                )
            return await super().set_enabled(endpoint, enabled, gpu_uuids)

    adapter = StopIncompatibleAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("incompatible-stop-on"),
    )
    assert enabled.status_code == 200, enabled.text

    disabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(False),
        headers=_headers("incompatible-stop-off"),
    )
    assert disabled.status_code == 503, disabled.text
    assert disabled.json()["error"]["code"] == "keepalive_helper_incompatible"
    assert adapter.calls == [
        ("endpoint-a", True, GPU_UUIDS),
        ("endpoint-a", False, (GPU_UUIDS[0],)),
        ("endpoint-a", False, (GPU_UUIDS[1],)),
    ]


def test_keepalive_api_reports_known_cuda_worker_failure_without_remote_stderr(
    build_app, inventory: InventoryConfig
) -> None:
    class CudaStartFailingAdapter(FakeKeepaliveAdapter):
        async def set_enabled(  # type: ignore[no-untyped-def]
            self, endpoint, enabled: bool, gpu_uuids: list[str]
        ) -> KeepaliveResponse:
            if enabled:
                self.calls.append((endpoint.id, enabled, tuple(gpu_uuids)))
                raise AdapterCommandError(
                    "serverpilot-keepalive failed: RuntimeError: "
                    "CUDA keepalive worker could not start: RuntimeError: "
                    "exactly one CUDA GPU must be visible",
                    uncertain=True,
                )
            return await super().set_enabled(endpoint, enabled, gpu_uuids)

    adapter = CudaStartFailingAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    response = TestClient(app).post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("known-cuda-worker-failure"),
    )

    assert response.status_code == 503
    assert response.json()["error"] == {
        "code": "keepalive_cuda_target_unavailable",
        "message": (
            "the keepalive worker started, but PyTorch/CUDA did not find exactly one target GPU; "
            "check this server's CUDA runtime"
        ),
        "details": {
            "failed_gpu_ids": [
                f"endpoint-a:{GPU_UUIDS[0]}",
                f"endpoint-a:{GPU_UUIDS[1]}",
            ]
        },
    }
    assert "serverpilot-keepalive failed" not in response.text
    assert adapter.calls == [
        ("endpoint-a", True, GPU_UUIDS),
        ("endpoint-a", False, GPU_UUIDS),
    ]


@pytest.mark.parametrize(
    ("remote_failure", "expected_code"),
    [
        ("keepalive_helper_incompatible: expected schema 3", "keepalive_helper_incompatible"),
        (
            "keepalive_helper_unreachable: protocol-info probe timed out",
            "keepalive_helper_unreachable",
        ),
        ("PyTorch with CUDA support is required", "keepalive_pytorch_cuda_required"),
        (
            "PyTorch CUDA runtime could not initialize the selected GPU",
            "keepalive_cuda_runtime_unavailable",
        ),
        (
            "CUDA error: no kernel image is available for execution on the device",
            "keepalive_cuda_architecture_unsupported",
        ),
        ("keepalive CUDA PCI ordinal mapping is invalid", "keepalive_cuda_index_mapping_failed"),
        (
            "keepalive CUDA PCI ordinal mapping does not contain requested GPU UUID",
            "keepalive_cuda_uuid_not_found",
        ),
        (
            "CUDA visible device count is 8; expected exactly one",
            "keepalive_cuda_target_unavailable",
        ),
    ],
)
def test_keepalive_adapter_failure_preserves_known_cuda_category(
    remote_failure: str, expected_code: str
) -> None:
    assert (
        _keepalive_adapter_failure_code(AdapterCommandError(remote_failure, uncertain=True))
        == expected_code
    )


def test_keepalive_unknown_uuid_has_specific_public_message() -> None:
    failure = BrokerError(
        "keepalive_cuda_uuid_not_found",
        "remote detail is not public",
        status_code=503,
    )

    assert _public_error_message(failure) == "the target GPU UUID is not in the server's current PCI GPU list"


def test_keepalive_helper_incompatibility_has_specific_public_message() -> None:
    failure = BrokerError(
        "keepalive_helper_incompatible",
        "remote detail is not public",
        status_code=503,
    )

    assert _public_error_message(failure) == "the server's keepalive helper is out of date; upgrade it first"


@pytest.mark.parametrize(
    ("field", "value"),
    [("policy", "unknown-policy"), ("state", "UNKNOWN")],
)
def test_keepalive_public_protocol_rejects_unknown_values(field: str, value: str) -> None:
    keepalive = {
        "policy": "disabled",
        "state": "OFF",
        "configured": True,
    }
    keepalive[field] = value

    with pytest.raises(BrokerError, match="unknown keepalive") as failure:
        _public_keepalive_result("endpoint-a", keepalive)

    assert failure.value.code == "invalid_keepalive_protocol"


def test_keepalive_api_exposes_public_reconcile_hook(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    service = app.state.service
    actor = service.local_actor("agent-a")
    service.configure_keepalive_policy(
        actor, "endpoint-a", "idle_keepalive", idempotency_key="hook-policy"
    )

    asyncio.run(
        app.state.reconcile_endpoint_keepalive(actor, "endpoint-a", idempotency_key="hook")
    )
    result = service.get_endpoint_keepalive_summary("endpoint-a")

    assert result["keepalive"]["active_gpu_count"] == len(GPU_UUIDS)
    assert adapter.calls == [("endpoint-a", True, GPU_UUIDS)]
    assert collector.calls == [["endpoint-a"]]


def test_keepalive_reconcile_starts_eight_gpus_with_one_helper_call_and_collection(
    build_app, inventory: InventoryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter, gpu_uuids=EIGHT_GPU_UUIDS)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    service = app.state.service
    actor = service.local_actor("agent-a")
    service.configure_keepalive_policy(
        actor, "endpoint-a", "idle_keepalive", idempotency_key="eight-policy"
    )
    activation_transactions = 0
    original_activate = service.activate_keepalives

    def counted_activate(*args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal activation_transactions
        original_write = service._write

        def counted_write(operation):  # type: ignore[no-untyped-def]
            nonlocal activation_transactions
            activation_transactions += 1
            return original_write(operation)

        monkeypatch.setattr(service, "_write", counted_write)
        try:
            return original_activate(*args, **kwargs)
        finally:
            monkeypatch.setattr(service, "_write", original_write)

    monkeypatch.setattr(service, "activate_keepalives", counted_activate)

    asyncio.run(
        app.state.reconcile_endpoint_keepalive(actor, "endpoint-a", idempotency_key="eight")
    )
    result = service.get_endpoint_keepalive_summary("endpoint-a")

    assert result["keepalive"]["active_gpu_count"] == 8
    assert activation_transactions == 1
    assert adapter.calls == [("endpoint-a", True, EIGHT_GPU_UUIDS)]
    assert collector.calls == [["endpoint-a"]]
    with service.database.session() as session:
        assert len(session.scalars(select(Lease).where(Lease.kind == "keepalive")).all()) == 8


def test_batch_activation_conflict_on_second_gpu_cleans_all_helpers_and_adds_no_keepalive(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = WorkloadConflictCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    service = app.state.service
    actor = service.local_actor("agent-a")
    service.configure_keepalive_policy(
        actor,
        "endpoint-a",
        "idle_keepalive",
        idempotency_key="atomic-conflict-policy",
    )

    with pytest.raises(BrokerError) as failure:
        asyncio.run(
            app.state.reconcile_endpoint_keepalive(
                actor,
                "endpoint-a",
                idempotency_key="atomic-conflict",
            )
        )

    assert failure.value.code == "keepalive_gpu_ineligible"
    assert adapter.calls == [
        ("endpoint-a", True, GPU_UUIDS),
        ("endpoint-a", False, GPU_UUIDS),
    ]
    assert adapter.active_pids == {}
    with service.database.session() as session:
        assert session.scalars(select(Lease).where(Lease.kind == "keepalive")).all() == []


def test_unexpected_mid_transaction_activation_failure_cleans_batch_and_rolls_back(
    build_app, inventory: InventoryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    service = app.state.service
    actor = service.local_actor("agent-a")
    service.configure_keepalive_policy(
        actor,
        "endpoint-a",
        "idle_keepalive",
        idempotency_key="unexpected-activation-policy",
    )
    original_audit = service._audit
    activation_audits = 0

    def fail_second_activation_audit(*args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal activation_audits
        if kwargs.get("action") == "keepalive.gpu_activated":
            activation_audits += 1
            if activation_audits == 2:
                raise RuntimeError("mid-transaction activation failure")
        return original_audit(*args, **kwargs)

    monkeypatch.setattr(service, "_audit", fail_second_activation_audit)

    with pytest.raises(BrokerError) as failure:
        asyncio.run(
            app.state.reconcile_endpoint_keepalive(
                actor,
                "endpoint-a",
                idempotency_key="unexpected-activation",
            )
        )

    assert failure.value.code == "keepalive_activation_failed"
    assert adapter.calls == [
        ("endpoint-a", True, GPU_UUIDS),
        ("endpoint-a", False, GPU_UUIDS),
    ]
    assert collector.calls == [["endpoint-a"], ["endpoint-a"]]
    assert adapter.active_pids == {}
    with service.database.session() as session:
        assert session.scalars(select(Lease).where(Lease.kind == "keepalive")).all() == []


def test_partial_batch_start_cleans_all_eight_gpus_with_no_keepalive_lease(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = PartiallyStartingBatchAdapter()
    collector = FakeTargetedCollector(adapter, gpu_uuids=EIGHT_GPU_UUIDS)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    service = app.state.service
    actor = service.local_actor("agent-a")
    service.configure_keepalive_policy(
        actor, "endpoint-a", "idle_keepalive", idempotency_key="partial-batch-policy"
    )

    with pytest.raises(BrokerError, match="keepalive did not start"):
        asyncio.run(
            app.state.reconcile_endpoint_keepalive(
                actor,
                "endpoint-a",
                idempotency_key="partial-batch",
            )
        )

    assert adapter.calls == [
        ("endpoint-a", True, EIGHT_GPU_UUIDS),
        ("endpoint-a", False, EIGHT_GPU_UUIDS),
    ]
    assert collector.calls == [["endpoint-a"]]
    assert adapter.active_pids == {}
    with service.database.session() as session:
        assert session.scalars(select(Lease).where(Lease.kind == "keepalive")).all() == []


def test_immediate_claim_reclaims_only_the_selected_verified_keeper_gpu(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter, unmanaged_gpu_uuids=(GPU_UUIDS[1],))
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("claim-keepers-on"),
    )
    assert enabled.status_code == 200, enabled.text
    assert adapter.calls == [("endpoint-a", True, (GPU_UUIDS[0],))]

    claim_payload = {
        "project_id": "project-a",
        "task_ref": "claim-one-keeper",
        "purpose": "claim one keeper GPU",
        "constraints": {"gpu_count": 1},
    }
    service = app.state.service
    with pytest.raises(BrokerError) as bypassed:
        service.create_request(
            service.local_actor("agent-a"),
            RequestCreate.model_validate(claim_payload),
            idempotency_key="claim-one-keeper-direct-bypass",
        )
    assert bypassed.value.code == "no_capacity"
    assert adapter.calls == [("endpoint-a", True, (GPU_UUIDS[0],))]

    original_create_request = service.create_request
    original_plan_keepalive_reclaim = service.plan_keepalive_reclaim
    create_snapshots: list[list[tuple[str, bool, tuple[str, ...]]]] = []
    reclaim_plans: list[RequestCreate] = []

    def observed_create_request(*args, **kwargs):  # type: ignore[no-untyped-def]
        create_snapshots.append(list(adapter.calls))
        return original_create_request(*args, **kwargs)

    def observed_plan_keepalive_reclaim(request_data):  # type: ignore[no-untyped-def]
        reclaim_plans.append(request_data)
        return original_plan_keepalive_reclaim(request_data)

    service.create_request = observed_create_request  # type: ignore[method-assign]
    service.plan_keepalive_reclaim = observed_plan_keepalive_reclaim  # type: ignore[method-assign]
    lease_payload = {
        "project": "project-a",
        "task": "claim-one-keeper",
        "gpu_count": 1,
    }
    claimed = client.post(
        "/api/v2/leases",
        json=lease_payload,
        headers=_headers("claim-one-keeper"),
    )

    assert claimed.status_code == 200, claimed.text
    claimed_gpu_ids = claimed.json()["lease"]["gpu_ids"]
    assert len(claimed_gpu_ids) == 1
    assert len(reclaim_plans) == 1
    # The reclaim plan chose exactly one currently verified keeper, and the
    # helper never received the sibling GPU as a stop target.
    assert adapter.calls[-1] == ("endpoint-a", False, (GPU_UUIDS[0],))
    # The ordinary claim happens while the endpoint reconcile lock is still held. Its
    # observation sees only the targeted stop; no policy-driven start can fit
    # between that stop/fresh-finalization path and ordinary admission.
    assert create_snapshots == [
        [("endpoint-a", True, (GPU_UUIDS[0],))],
        [
            ("endpoint-a", True, (GPU_UUIDS[0],)),
            ("endpoint-a", False, (GPU_UUIDS[0],)),
        ],
    ]
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    states_by_uuid = {gpu["gpu_uuid"]: gpu["state"] for gpu in snapshot["gpus"]}
    assert states_by_uuid[GPU_UUIDS[0]] == "HELD"
    assert states_by_uuid[GPU_UUIDS[1]] == "BUSY_UNMANAGED"

    repeated = client.post(
        "/api/v2/leases",
        json=lease_payload,
        headers=_headers("claim-one-keeper"),
    )
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["lease"]["id"] == claimed.json()["lease"]["id"]
    assert repeated.json()["existing"] is True
    assert adapter.calls == [
        ("endpoint-a", True, (GPU_UUIDS[0],)),
        ("endpoint-a", False, (GPU_UUIDS[0],)),
    ]


def test_immediate_claim_stop_failure_does_not_create_workload_lease(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = PartiallyFailingStopAdapter(GPU_UUIDS[0])
    collector = FakeTargetedCollector(adapter, unmanaged_gpu_uuids=(GPU_UUIDS[1],))
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("failed-claim-keeper-on"),
    )
    assert enabled.status_code == 200, enabled.text

    failed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "failed-claim-one-keeper",
            "gpu_count": 1,
        },
        headers=_headers("failed-claim-one-keeper"),
    )

    assert failed.status_code == 503, failed.text
    error = failed.json()["error"]
    assert error["code"] == "keepalive_outcome_uncertain"
    assert error["details"] == {
        "gpu_id": "endpoint-a:GPU-00000000-0000-0000-0000-000000000001"
    }
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    assert snapshot["leases"] == []
    assert adapter.calls == [
        ("endpoint-a", True, (GPU_UUIDS[0],)),
        ("endpoint-a", False, (GPU_UUIDS[0],)),
    ]



def test_claim_with_unreachable_helper_is_retryable_not_an_upgrade_request(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = UnreachableStopAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("unreachable-keeper-on"),
    )
    assert enabled.status_code == 200, enabled.text

    failed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "unreachable-helper-claim",
            "gpu_count": 1,
        },
        headers=_headers("unreachable-helper-claim"),
    )

    assert failed.status_code == 503, failed.text
    error = failed.json()["error"]
    assert error["code"] == "keepalive_helper_unreachable"
    assert error["details"]["retry_after_seconds"] == SSH_BUDGETS.probe_deadline_seconds
    assert "升级" not in error["message"]
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    assert snapshot["leases"] == []


def test_unreachable_helper_is_a_retryable_mcp_refusal() -> None:
    refusal = _refusal(
        BrokerClientError(
            "broker HTTP 503: keepalive_helper_unreachable: 暂时连不上",
            code="keepalive_helper_unreachable",
            status_code=503,
            details={"failed_gpu_ids": ["endpoint-a:GPU-1"], "retry_after_seconds": 30},
        )
    )

    assert refusal["ok"] is False
    assert refusal["error"]["code"] == "keepalive_helper_unreachable"
    assert refusal["error"]["retryable"] is True
    assert refusal["error"]["retry_after_seconds"] == 30



def test_a_worker_left_by_a_failed_cleanup_is_stopped_on_a_later_reconcile(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = OrphaningStartAdapter()
    collector = FakeTargetedCollector(adapter, gpu_uuids=(GPU_UUIDS[0],))
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)
    gpu_id = f"endpoint-a:{GPU_UUIDS[0]}"

    started = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("orphan-start"),
    )

    # The worker is running, the ledger holds no lease for it, and the mark
    # that it must still be stopped survives the failed request.
    assert started.status_code == 503, started.text
    assert started.json()["error"]["code"] == "keepalive_cleanup_failed"
    assert GPU_UUIDS[0] in adapter.active_pids
    service = app.state.service
    with service.database.session() as session:
        assert session.scalars(select(Lease).where(Lease.kind == "keepalive")).all() == []
        current = session.get(KeepaliveCurrent, gpu_id)
        assert current is not None and current.cleanup_pending is True
    plan = service.list_keepalive_transitions("endpoint-a")["transitions"]
    assert [item["action"] for item in plan if item["gpu_id"] == gpu_id] == ["cleanup"]

    # A later reconcile, even with the policy now off, stops only that worker.
    adapter.reachable = True
    stopped = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(False),
        headers=_headers("orphan-cleanup"),
    )

    assert stopped.status_code == 200, stopped.text
    assert adapter.active_pids == {}
    assert adapter.calls[-1] == ("endpoint-a", False, (GPU_UUIDS[0],))
    with service.database.session() as session:
        current = session.get(KeepaliveCurrent, gpu_id)
        assert current is not None
        assert current.cleanup_pending is False
        assert current.actual == "OFF"
        events = session.scalars(
            select(AuditEvent).where(AuditEvent.action == "keepalive.orphan_cleaned")
        ).all()
        assert [event.resource_id for event in events] == [gpu_id]
    assert service.list_keepalive_transitions("endpoint-a")["transitions"] == []


def test_a_start_that_never_mutated_does_not_leave_a_cleanup_mark(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter(
        failure=AdapterCommandError(
            "keepalive_helper_unreachable: protocol-info probe timed out", uncertain=False
        )
    )
    collector = FakeTargetedCollector(adapter, gpu_uuids=(GPU_UUIDS[0],))
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    response = TestClient(app).post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("preflight-only-failure"),
    )

    assert response.status_code == 503, response.text
    with app.state.service.database.session() as session:
        current = session.get(KeepaliveCurrent, f"endpoint-a:{GPU_UUIDS[0]}")
        assert current is not None and current.cleanup_pending is False

def test_eight_gpu_reclaim_stops_once_and_collects_the_host_once(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter, gpu_uuids=EIGHT_GPU_UUIDS)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("eight-keepers-on"),
    )
    assert enabled.status_code == 200, enabled.text
    assert adapter.calls[0][0] == "endpoint-a"
    assert adapter.calls[0][1] is True
    assert set(adapter.calls[0][2]) == set(EIGHT_GPU_UUIDS)
    collects_after_enable = len(collector.calls)

    claimed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "claim-eight-keepers",
            "gpu_count": 8,
        },
        headers=_headers("claim-eight-keepers"),
    )

    assert claimed.status_code == 200, claimed.text
    assert len(claimed.json()["lease"]["gpu_ids"]) == 8
    stop_calls = [call for call in adapter.calls if call[1] is False]
    assert len(stop_calls) == 1
    assert stop_calls[0][0] == "endpoint-a"
    assert set(stop_calls[0][2]) == set(EIGHT_GPU_UUIDS)
    assert len(collector.calls) == collects_after_enable + 1
    assert collector.calls[-1] == ["endpoint-a"]


def test_eight_gpu_reclaim_stop_failure_does_not_allocate(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = PartiallyFailingStopAdapter(EIGHT_GPU_UUIDS[3])
    collector = FakeTargetedCollector(adapter, gpu_uuids=EIGHT_GPU_UUIDS)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("eight-fail-stop-on"),
    )
    assert enabled.status_code == 200, enabled.text

    failed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "claim-eight-fail-stop",
            "gpu_count": 8,
        },
        headers=_headers("claim-eight-fail-stop"),
    )

    assert failed.status_code == 503, failed.text
    error = failed.json()["error"]
    assert error["code"] == "keepalive_outcome_uncertain"
    # The batched stop cannot say which card it failed on, but the per-card
    # confirmation that follows can: this names the first GPU still occupied.
    assert isinstance(error["details"]["gpu_id"], str)
    assert error["details"]["gpu_id"].startswith("endpoint-a:")
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    assert snapshot["leases"] == []
    stop_calls = [call for call in adapter.calls if call[1] is False]
    assert len(stop_calls) == 1
    assert set(stop_calls[0][2]) == set(EIGHT_GPU_UUIDS)


def test_reclaim_stop_reports_failure_after_empty_observation(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = StopSucceedsThenReportsFailureAdapter()
    collector = FakeTargetedCollector(adapter, unmanaged_gpu_uuids=(GPU_UUIDS[1],))
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("empty-then-fail-on"),
    )
    assert enabled.status_code == 200, enabled.text

    failed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "claim-empty-then-fail",
            "gpu_count": 1,
        },
        headers=_headers("claim-empty-then-fail"),
    )

    assert failed.status_code == 503, failed.text
    error = failed.json()["error"]
    assert error["code"] == "keepalive_outcome_uncertain"
    # The stop reported failure while the observation found every target empty,
    # so the report names the set it stopped rather than a card it cannot single
    # out.  With one target that set has one member.
    assert error["details"] == {
        "failed_gpu_ids": ["endpoint-a:GPU-00000000-0000-0000-0000-000000000001"]
    }
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    assert snapshot["leases"] == []


def test_reclaim_residual_process_does_not_allocate(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = ResidualProcessCollector(
        adapter, GPU_UUIDS[0], unmanaged_gpu_uuids=(GPU_UUIDS[1],)
    )
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("residual-on"),
    )
    assert enabled.status_code == 200, enabled.text

    failed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "claim-residual",
            "gpu_count": 1,
        },
        headers=_headers("claim-residual"),
    )

    assert failed.status_code == 503, failed.text
    error = failed.json()["error"]
    assert error["code"] == "keepalive_process_still_running"
    assert error["details"] == {
        "gpu_id": "endpoint-a:GPU-00000000-0000-0000-0000-000000000001"
    }
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    assert snapshot["leases"] == []


def test_missing_keeper_is_still_publicly_available_and_claimable(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter, unmanaged_gpu_uuids=(GPU_UUIDS[1],))
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("missing-keeper-on"),
    )
    assert enabled.status_code == 200, enabled.text
    adapter.active_pids.clear()
    # The keeper is gone, not merely absent from one listing: a sighting is
    # retired by age now, so the fixture has to age it.
    age_out_processes(app.state.service)
    app.state.service.ingest_observation(
        observation(
            count=len(GPU_UUIDS),
            gpu_uuids=list(GPU_UUIDS),
            processes=collector.processes(),
        )
    )

    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    missing = next(gpu for gpu in snapshot["gpus"] if gpu["gpu_uuid"] == GPU_UUIDS[0])
    assert missing["keepalive"] == {
        "configured": True,
        "policy": "idle_keepalive",
        "desired": "ON",
        "actual": "OFF",
        "state": "OFF",
        "reason": None,
        "lease_id": missing["keepalive"]["lease_id"],
    }
    assert snapshot["summary"]["available_gpus"] == 1
    assert snapshot["summary"]["claimed_gpus"] == 0
    assert snapshot["resource_projection"]["available"]["gpu_count"] == 1
    assert snapshot["resource_projection"]["claimed"]["gpu_count"] == 0

    claimed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "claim-missing-keeper",
            "gpu_count": 1,
        },
        headers=_headers("claim-missing-keeper"),
    )

    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["lease"]["gpu_ids"] == [
        "endpoint-a:GPU-00000000-0000-0000-0000-000000000001"
    ]
    assert adapter.calls[-1] == ("endpoint-a", False, (GPU_UUIDS[0],))


def test_quick_claim_uses_the_same_selected_keeper_handoff(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter, unmanaged_gpu_uuids=(GPU_UUIDS[1],))
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("quick-claim-keeper-on"),
    )
    assert enabled.status_code == 200, enabled.text
    claimed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "quick-claim-one-keeper",
            "gpu_count": 1,
        },
        headers=_headers("quick-claim-one-keeper"),
    )

    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["lease"]["gpu_ids"] == [
        "endpoint-a:GPU-00000000-0000-0000-0000-000000000001"
    ]
    assert adapter.calls == [
        ("endpoint-a", True, (GPU_UUIDS[0],)),
        ("endpoint-a", False, (GPU_UUIDS[0],)),
    ]
    workloads = app.state.service.list_leases(app.state.service.local_actor("agent-a"))["data"]
    assert len(workloads) == 1
    assert workloads[0]["gpu_ids"] == ["endpoint-a:GPU-00000000-0000-0000-0000-000000000001"]


def test_release_restores_the_selected_keeper_on_the_next_collection(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)

    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("restore-keepers-on"),
    )
    assert enabled.status_code == 200, enabled.text
    claimed = client.post(
        "/api/v2/leases",
        json={
            "project": "project-a",
            "task": "release-then-restore",
            "gpu_count": 1,
        },
        headers=_headers("release-then-restore"),
    )
    assert claimed.status_code == 200, claimed.text
    claimed_gpu_id = claimed.json()["lease"]["gpu_ids"][0]
    claimed_uuid = next(
        gpu["gpu_uuid"]
        for gpu in client.get(
            "/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}
        ).json()["data"]["gpus"]
        if gpu["id"] == claimed_gpu_id
    )
    assert claimed_uuid not in adapter.active_pids

    released = client.post(
        f"/api/v2/leases/{claimed.json()['lease']['id']}/release",
        json={"outcome": "completed", "project": "project-a", "expected_epoch": 0},
        headers=_headers("release-before-restore"),
    )
    assert released.status_code == 200, released.text

    async def next_collection() -> None:
        endpoint = app.state.service.collector_endpoint("endpoint-a")
        await collector.collect_selected(app.state.service, [endpoint])
        await app.state.reconcile_endpoint_keepalive(
            app.state.service.local_actor("agent-a"),
            "endpoint-a",
            idempotency_key="next-collection-restore",
        )

    asyncio.run(next_collection())

    assert set(adapter.active_pids) == set(GPU_UUIDS)
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    assert {gpu["state"] for gpu in snapshot["gpus"]} == {"KEEPALIVE"}


def test_routine_agent_path_handles_keepalive_on_and_off(
    build_app, inventory: InventoryConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    rest = TestClient(app)
    headers = {"X-ServerPilot-Actor": "agent", "X-ServerPilot-Session": "keepalive-routine-session"}

    class RoutineClient:
        def get(self, path, *, params=None):  # type: ignore[no-untyped-def]
            return parse_broker_response(rest.get(path, params=params, headers=headers))

        def snapshot(self, **kwargs):  # type: ignore[no-untyped-def]
            # Mirror BrokerClient.snapshot: an unset endpoint_id is dropped
            # rather than sent as an empty value the broker would filter on.
            params = {key: value for key, value in kwargs.items() if value is not None}
            return parse_broker_response(rest.get("/api/v2/snapshot", params=params, headers=headers))

        def post(self, path, body=None, *, idempotency_key=None):  # type: ignore[no-untyped-def]
            request_headers = dict(headers)
            if idempotency_key is not None:
                request_headers["Idempotency-Key"] = idempotency_key
            return parse_broker_response(rest.post(path, json=body, headers=request_headers))

    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: RoutineClient())

    enabled = rest.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("agent-path-on"),
    )
    assert enabled.status_code == 200, enabled.text
    status_on = tools.status()
    assert status_on["groups"][0]["free"] == len(GPU_UUIDS)
    assert status_on["groups"][0]["largest_block"] == len(GPU_UUIDS)

    # Simulate the exact production failure: the workload has already been
    # released and the helper restarted its own workers, so their PIDs no
    # longer match the persisted keeper identities.  The collector must keep
    # these GPUs fail-closed until the helper attests them; an Agent must not
    # see a foreign workload or reclaim them by bypassing the normal path.
    calls_before_recovery = list(adapter.calls)
    adapter.active_pids = {gpu_uuid: pid + 10_000 for gpu_uuid, pid in adapter.active_pids.items()}
    # The helper may run in a PID namespace: its own sealed PID differs from
    # the NVIDIA driver PID that the normal collector observes.  Recovery is
    # allowed only because the independently attested driver PID still agrees
    # with that collector observation.
    adapter.attested_pids = {gpu_uuid: pid + 20_000 for gpu_uuid, pid in adapter.active_pids.items()}
    adapter.driver_pids = dict(adapter.active_pids)
    # The workers this endpoint used to run really did exit before the restart.
    age_out_processes(app.state.service)

    async def collect_restarted_workers() -> None:
        endpoint = app.state.service.collector_endpoint("endpoint-a")
        await collector.collect_selected(app.state.service, [endpoint])

    asyncio.run(collect_restarted_workers())
    unavailable = tools.status()
    assert unavailable["groups"][0]["free"] == 0
    server_detail = tools.status(server="endpoint-a")
    cards = server_detail["nodes"][0]["cards"]
    assert {card["status"] for card in cards} == {"conflict"}
    assert {card["gpu_id"] for card in cards} == set(GPU_UUIDS)

    async def recover_restarted_workers() -> None:
        await app.state.reconcile_endpoint_keepalive(
            app.state.service.local_actor("agent-a"),
            "endpoint-a",
            idempotency_key="agent-path-worker-recovery",
        )

    asyncio.run(recover_restarted_workers())
    assert adapter.calls == calls_before_recovery
    assert adapter.attest_calls[-1] == ("endpoint-a", GPU_UUIDS)
    recovered_status = tools.status()
    assert recovered_status["groups"][0]["free"] == len(GPU_UUIDS)

    allocation_on = tools.allocate(duration_seconds=3600,
        server="endpoint-a", gpu_count=1, task="Agent 占卡开启申请验收"
    )
    assert len(allocation_on["servers"][0]["cards"]) == 1
    assert allocation_on["servers"][0]["cwd"]
    assert allocation_on["servers"][0]["env"]["CUDA_VISIBLE_DEVICES"]
    selected_uuid = allocation_on["servers"][0]["cards"][0]["gpu_id"]
    assert selected_uuid not in adapter.active_pids
    # Keepalive reclamation is per-card: only the claimed GPU's helper stops,
    # and the sibling stays advertised as allocatable capacity.
    assert len(adapter.active_pids) == len(GPU_UUIDS) - 1
    after_one = tools.status()
    assert after_one["groups"][0]["free"] == 1
    assert [item["task"] for item in after_one["mine"]] == ["Agent 占卡开启申请验收"]
    assert tools.release(run=allocation_on["run"], version=allocation_on["version"])["ended"]

    async def restore_then_disable() -> None:
        endpoint = app.state.service.collector_endpoint("endpoint-a")
        await collector.collect_selected(app.state.service, [endpoint])
        await app.state.reconcile_endpoint_keepalive(
            app.state.service.local_actor("agent-a"),
            "endpoint-a",
            idempotency_key="agent-path-restore",
        )

    asyncio.run(restore_then_disable())
    assert set(adapter.active_pids) == set(GPU_UUIDS)
    # Restoring the selected GPU starts a *new* helper worker.  Its namespace
    # PID is intentionally different, while the attested driver-visible PID
    # tracks the collector's new process identity.
    assert adapter.attested_pids[selected_uuid] != adapter.active_pids[selected_uuid]
    assert adapter.driver_pids[selected_uuid] == adapter.active_pids[selected_uuid]
    disabled = rest.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(False),
        headers=_headers("agent-path-off"),
    )
    assert disabled.status_code == 200, disabled.text
    # The App changed the server after this agent last inspected it.
    # Refuse the stale request without starting a claim or touching any workers.
    stale = tools.allocate(task="Agent 占卡关闭申请验收", server="endpoint-a", duration_seconds=3600)
    assert stale["error"]["code"] == "state_changed"
    assert stale["error"]["next"] == {"tool": "status", "args": {"server": "endpoint-a"}}
    assert adapter.active_pids == {}
    current = tools.status(server="endpoint-a")
    assert current["server"]["version"] != server_detail["server"]["version"]
    status_off = tools.status()
    assert status_off["groups"][0]["free"] == len(GPU_UUIDS)
    assert status_off["mine"] == []

    allocation_off = tools.allocate(duration_seconds=3600,
        server="endpoint-a", gpu_count=1, task="Agent 占卡关闭申请验收"
    )
    assert len(allocation_off["servers"][0]["cards"]) == 1
    assert adapter.active_pids == {}
    assert tools.release(run=allocation_off["run"], version=allocation_off["version"])["ended"]


def test_mcp_keepalive_writes_can_be_repeated_and_reversed_without_a_stale_target(
    build_app, inventory: InventoryConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    async def run() -> None:
        base = "http://127.0.0.1:8787"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
            monkeypatch.setattr(mcp_server, "_http_client", client)
            monkeypatch.setattr(mcp_server, "_broker_url", lambda: base)

            async def configure(enabled: bool, **targets: int) -> dict:
                _, result = await mcp.call_tool("server", {
                    "action": "keepalive", "server": "endpoint-a", "project": "tests",
                    "keepalive": {"enabled": enabled, **targets},
                })
                assert result["ok"], result
                return result

            started = await configure(True, target_utilization_pct=95)
            assert set(adapter.active_pids) == set(GPU_UUIDS)
            calls = list(adapter.calls)
            repeated = await configure(True)
            assert calls == adapter.calls
            stopped = await configure(False)
            assert adapter.active_pids == {}
            assert started["keepalive"]["actual"] == repeated["keepalive"]["actual"] == "ON"
            assert stopped["keepalive"]["actual"] == "OFF"
            response = await client.get("/api/v2/directory", params={"server": "endpoint-a"})
            assert response.json()["endpoint"]["keepalive_target_utilization_pct"] == 95

    asyncio.run(run())


def test_keepalive_recovery_rejects_mismatched_helper_attestation(
    build_app, inventory: InventoryConfig
) -> None:
    """A collector process is not enough to re-adopt a keeper after restart."""

    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)
    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("attestation-mismatch-on"),
    )
    assert enabled.status_code == 200, enabled.text
    calls_before_recovery = list(adapter.calls)
    adapter.active_pids = {gpu_uuid: pid + 10_000 for gpu_uuid, pid in adapter.active_pids.items()}
    adapter.driver_pids = {gpu_uuid: pid + 1 for gpu_uuid, pid in adapter.active_pids.items()}
    # The workers this endpoint used to run really did exit before the restart.
    age_out_processes(app.state.service)

    async def collect_then_recover() -> None:
        endpoint = app.state.service.collector_endpoint("endpoint-a")
        await collector.collect_selected(app.state.service, [endpoint])
        await app.state.reconcile_endpoint_keepalive(
            app.state.service.local_actor("agent-a"),
            "endpoint-a",
            idempotency_key="attestation-mismatch-recover",
        )

    with pytest.raises(BrokerError, match="sealed keepalive worker identity") as failure:
        asyncio.run(collect_then_recover())
    assert failure.value.code == "keepalive_confirmation_mismatch"
    # Recovery is read-only.  A mismatched helper proof never stops an
    # existing worker or turns the GPU into immediately claimable capacity.
    assert adapter.calls == calls_before_recovery
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    assert {gpu["state"] for gpu in snapshot["gpus"]} == {"CONFLICT"}
    assert {gpu["keepalive"]["actual"] for gpu in snapshot["gpus"]} == {"ERROR"}


def test_keepalive_recovery_never_adopts_additional_foreign_processes(
    build_app, inventory: InventoryConfig
) -> None:
    """A verified keeper plus any extra process remains fail-closed."""

    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)
    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("foreign-process-on"),
    )
    assert enabled.status_code == 200, enabled.text
    calls_before_recovery = list(adapter.calls)
    attestations_before_recovery = list(adapter.attest_calls)
    collector.unmanaged_gpu_uuids = GPU_UUIDS

    async def collect_then_reconcile() -> dict:
        endpoint = app.state.service.collector_endpoint("endpoint-a")
        await collector.collect_selected(app.state.service, [endpoint])
        await app.state.reconcile_endpoint_keepalive(
            app.state.service.local_actor("agent-a"),
            "endpoint-a",
            idempotency_key="foreign-process-reconcile",
        )
        return app.state.service.get_endpoint_keepalive_summary("endpoint-a")

    reconciled = asyncio.run(collect_then_reconcile())
    assert reconciled["keepalive"]["actual"] == "ERROR"
    # The planner emits only an ineligible outcome: no helper attestation,
    # stop, or restart is attempted around a potentially real workload.
    assert adapter.calls == calls_before_recovery
    assert adapter.attest_calls == attestations_before_recovery
    snapshot = client.get("/api/v2/snapshot", headers={"X-ServerPilot-Actor": "agent-a"}).json()[
        "data"
    ]
    assert {gpu["state"] for gpu in snapshot["gpus"]} == {"CONFLICT"}
    assert {gpu["public_status"] for gpu in snapshot["gpus"]} == {"占卡校验失败，暂不可申请"}


def test_restart_preserves_keepalive_ownership_without_remote_churn(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    first_app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    first_client = TestClient(first_app)

    enabled = first_client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("restart-recovery-on"),
    )
    assert enabled.status_code == 200, enabled.text
    assert set(adapter.active_pids) == set(GPU_UUIDS)
    calls_before_restart = list(adapter.calls)
    with first_app.state.service.database.session() as session:
        lease_ids_before_restart = set(
            session.scalars(
                select(Lease.id).where(Lease.kind == "keepalive", Lease.state == "ACTIVE")
            ).all()
        )

    restarted_app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)

    asyncio.run(
        restarted_app.state.reconcile_endpoint_keepalive(
            restarted_app.state.service.local_actor("agent-a"),
            "endpoint-a",
            idempotency_key="restart-preserve",
        )
    )
    reconciled = restarted_app.state.service.get_endpoint_keepalive_summary("endpoint-a")

    assert adapter.calls == calls_before_restart
    assert set(adapter.active_pids) == set(GPU_UUIDS)
    assert reconciled["keepalive"]["desired"] == "ON"
    assert reconciled["keepalive"]["actual"] == "ON"
    with restarted_app.state.service.database.session() as session:
        active_keepers = session.scalars(
            select(Lease).where(Lease.kind == "keepalive", Lease.state == "ACTIVE")
        ).all()
        assert len(active_keepers) == len(GPU_UUIDS)
        assert {lease.id for lease in active_keepers} == lease_ids_before_restart
        assert {lease.expires_at for lease in active_keepers} == {None}


def test_keepalive_capability_and_mcp_instructions() -> None:
    assert "endpoint_keepalive" in API_CAPABILITIES
    listed = asyncio.run(mcp.list_tools())
    assert all(item.name != "gpu_set_keepalive" for item in listed)
    instructions = mcp_server.MCP_INSTRUCTIONS.lower()
    assert len(listed) == 8
    assert "server" in {item.name for item in listed}
    assert "own keepalive hold" in instructions
    assert "stopped before allocation" in instructions
    assert "cwd is a working directory" in instructions
    # The field name matters: an agent that is not told about code_location
    # reads workspace_path as a checkout and starts looking for source there.
    assert "never a code repository" in instructions


@pytest.mark.parametrize(
    "changed",
    [
        {"target_utilization_pct": 95},
        {"target_gpu_memory_pct": 95},
        {"target_memory_pct": 0},
        {"target_cpu_pct": 50},
    ],
)
def test_a_new_target_restarts_the_running_workers_at_it(
    build_app, inventory: InventoryConfig, changed: dict[str, int]
) -> None:
    """A worker keeps the targets it started with, so a new one means stop, observe, start."""

    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)
    path = "/api/v2/endpoints/endpoint-a/keepalive"
    assert client.post(path, json=_keepalive(True), headers=_headers("on")).status_code == 200
    running = {uuid for _endpoint, enabled, uuids in adapter.calls if enabled for uuid in uuids}
    assert running and set(adapter.targets) == {KeepaliveTargets()}
    adapter.calls.clear()
    adapter.targets.clear()

    retargeted = client.post(path, json=_keepalive(True, **changed), headers=_headers("retarget"))

    assert retargeted.status_code == 200, retargeted.text
    assert retargeted.json()["keepalive"]["actual"] == "ON"
    # Every running worker is stopped before any is started again, and the
    # starts carry the new targets.
    actions = [enabled for _endpoint, enabled, _uuids in adapter.calls]
    assert actions == sorted(actions)
    stopped = {uuid for _e, enabled, uuids in adapter.calls if not enabled for uuid in uuids}
    started = {uuid for _e, enabled, uuids in adapter.calls if enabled for uuid in uuids}
    assert stopped == started == running
    assert {target for (_e, enabled, _u), target in zip(adapter.calls, adapter.targets, strict=True)
            if enabled} == {KeepaliveTargets(**changed)}

    # The same targets again change nothing on the server.
    adapter.calls.clear()
    assert client.post(
        path, json=_keepalive(True, **changed), headers=_headers("again")
    ).status_code == 200
    assert adapter.calls == []


def test_a_target_set_while_off_waits_for_the_next_start(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)
    path = "/api/v2/endpoints/endpoint-a/keepalive"
    chosen = {
        "target_utilization_pct": 60, "target_gpu_memory_pct": 95, "target_cpu_pct": 40,
        "target_memory_pct": 50,
    }

    assert client.post(
        path, json=_keepalive(False, **chosen), headers=_headers("off-chosen")
    ).status_code == 200
    assert adapter.calls == []
    assert client.post(
        path, json=_keepalive(True, **chosen), headers=_headers("on-chosen")
    ).status_code == 200
    assert adapter.targets and set(adapter.targets) == {KeepaliveTargets(**chosen)}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("target_utilization_pct", 5),
        ("target_utilization_pct", 101),
        ("target_gpu_memory_pct", 9),
        ("target_gpu_memory_pct", 101),
        ("target_cpu_pct", -1),
        ("target_cpu_pct", 101),
        ("target_memory_pct", -1),
        ("target_memory_pct", 101),
    ],
)
def test_a_target_out_of_range_is_refused(
    build_app, inventory: InventoryConfig, name: str, value: int
) -> None:
    adapter = FakeKeepaliveAdapter()
    app, _ = _keepalive_app(
        build_app, inventory, adapter=adapter, collector=FakeTargetedCollector(adapter)
    )
    client = TestClient(app)
    refused = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True, **{name: value}),
        headers=_headers(f"bad-{name}-{value}"),
    )
    assert refused.status_code == 422
    assert adapter.calls == []


def test_keepalive_reclaim_reports_reserved_for_queue_even_for_a_timed_claim(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)
    service = app.state.service

    # Enable keepalive so GPU 0 is actively held by a keeper, while GPU 1 holds
    # a 1-hour timed workload lease.
    timed = client.post(
        "/api/v2/leases",
        json={"project": "project-b", "task": "timed-holder", "gpu_count": 1, "duration_seconds": 3600},
        headers=_headers("timed-holder"),
    )
    assert timed.status_code == 200, timed.text
    enabled = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("enable-for-queue-test"),
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["keepalive"]["active_gpu_count"] == 1

    # Queue a 2-GPU job that will need both cards when the 1-hour lease ends.
    queued = client.post(
        "/api/v2/jobs",
        json={
            "project": "project-a",
            "jobs": [
                {
                    "task": "needs-both",
                    "command": "python train.py",
                    "gpu_count": 2,
                    "duration_seconds": 3600,
                }
            ],
        },
        headers=_headers("queue-both"),
    )
    assert queued.status_code == 200, queued.text

    # An open-ended claim on the remaining keepalive card must be refused with
    # reserved_for_queue (not a misleading first-pass keepalive exclusion).
    refused = client.post(
        "/api/v2/leases",
        json={"project": "project-b", "task": "open-ended-claim", "gpu_count": 1},
        headers=_headers("open-ended-claim"),
    )
    assert refused.status_code == 409
    error = refused.json()["error"]
    assert error["code"] == "no_capacity"
    assert error["details"]["reason"] == "reserved_for_queue"
    assert error["details"]["excluded"].get("reserved_for_queue") == 1
    assert "keepalive" not in error["details"]["excluded"]
    assert "queued jobs" in error["message"]

    # A server's queue starts its jobs by itself, even while this Mac is away,
    # so a claim that says it ends in time gets no card the queue waits for.
    short = client.post(
        "/api/v2/leases",
        json={
            "project": "project-b",
            "task": "short-backfill",
            "gpu_count": 1,
            "duration_seconds": 1800,
        },
        headers=_headers("short-backfill"),
    )
    assert short.status_code == 409, short.text
    assert short.json()["error"]["details"]["reason"] == "reserved_for_queue"
    assert service.snapshot(service.local_actor("agent-a"))["data"]["gpus"]


def test_explicit_keepalive_enable_overrides_cooldown_and_state_exposes_it(
    build_app, inventory: InventoryConfig
) -> None:
    adapter = FakeKeepaliveAdapter()
    collector = FakeTargetedCollector(adapter)
    app, _ = _keepalive_app(build_app, inventory, adapter=adapter, collector=collector)
    client = TestClient(app)
    service = app.state.service
    service.inventory.keepalive_start_cooldown_seconds = 600

    # Claim and release a workload lease so its card enters the 10-minute cooldown.
    claimed = client.post(
        "/api/v2/leases",
        json={"project": "project-a", "task": "cooldown-task", "gpu_count": 1},
        headers=_headers("cooldown-claim"),
    )
    assert claimed.status_code == 200, claimed.text
    lease_id = claimed.json()["lease"]["id"]
    released = client.post(
        f"/api/v2/leases/{lease_id}/release",
        json={"outcome": "completed", "project": "project-a", "expected_epoch": 0},
        headers=_headers("cooldown-release"),
    )
    assert released.status_code == 200, released.text

    # Configure idle_keepalive policy without bypassing cooldown; state must
    # expose the remaining cooldown and background reconcile must leave it alone.
    admin = service.local_actor("admin")
    service.configure_keepalive_policy(
        admin, "endpoint-a", "idle_keepalive", idempotency_key="policy-on-in-cooldown"
    )
    state = client.get("/api/v2/state", headers={"X-ServerPilot-Actor": "admin"}).json()["data"][
        "current"
    ]
    endpoint_state = next(ep for ep in state["endpoints"] if ep["id"] == "endpoint-a")
    assert endpoint_state["keepalive"]["cooldown_remaining_seconds"] > 0
    assert endpoint_state["keepalive"]["eligible_idle_gpu_count"] == 1  # only the non-released GPU
    cooled_gpu = next(
        gpu
        for gpu in state["gpus"]
        if gpu["endpoint_id"] == "endpoint-a"
        and gpu["keepalive"].get("cooldown_remaining_seconds", 0) > 0
    )
    assert "占卡冷却中" in cooled_gpu["public_status"]

    # Explicit POST /keepalive with enabled=True overrides cooldown immediately
    # and starts keepalive on both GPUs.
    started = client.post(
        "/api/v2/endpoints/endpoint-a/keepalive",
        json=_keepalive(True),
        headers=_headers("override-cooldown-start"),
    )
    assert started.status_code == 200, started.text
    assert started.json()["keepalive"]["active_gpu_count"] == 2
    assert started.json()["keepalive"].get("cooldown_remaining_seconds", 0) == 0
