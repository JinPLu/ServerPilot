from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from serverpilot import __version__
from serverpilot.adapters import HOST_RESOURCES_QUERY, RAW_SSH_OBSERVATION_ADAPTER, RawSSHResult
from serverpilot.collector import (
    GPU_CPU_ONLY,
    GPU_UNAVAILABLE,
    MAX_SERVER_SCRIPT_SNAPSHOT_BYTES,
    RAW_SSH_COMBINED_QUERY,
    CollectionError,
    HostResourceSnapshot,
    SSHCollector,
    parse_gpu_csv,
    parse_host_resource_snapshot,
    parse_process_csv,
    parse_raw_node_probe,
    parse_server_script_snapshot,
)
from serverpilot.collector_protocol import (
    SERVER_SCRIPT_SCHEMA_VERSION,
    take_collector_implementation_version,
)
from serverpilot.config import EndpointConfig, InventoryConfig, ProjectConfig
from tests.helpers import probe_bundle


def test_gpu_and_process_csv_parser() -> None:
    samples = parse_gpu_csv(
        "0, GPU-late, Test GPU, 100000, 0, 100000, 0, 0, 35, 100.0, P0, "
        "00000000:AF:00.0\n"
        "7, GPU-early, Test GPU, 100000, 0, 100000, 0, 0, 35, 100.0, P0, "
        "00000000:01:00.0\n"
    )
    assert [
        (sample.gpu_uuid, sample.gpu_index, sample.cuda_ordinal) for sample in samples
    ] == [
        ("GPU-early", 7, 0),
        ("GPU-late", 0, 1),
    ]
    assert samples[0].memory_free_mib == 100000
    assert parse_host_resource_snapshot("64\n262144 196608\n4.25\n1000 750\n") == HostResourceSnapshot(
        64,
        4.25,
        1000,
        750,
        262144,
        196608,
        None,
        None,
        None,
        None,
        None,
    )
    processes = parse_process_csv("GPU-0, 123, 1024, python\n")
    assert processes[0].pid == 123
    assert parse_process_csv("No running processes found\n") == []


def test_host_resource_probe_keeps_64bit_ticks_and_optional_cgroup() -> None:
    assert 'printf "%.0f %.0f\\n"' in HOST_RESOURCES_QUERY
    assert "/sys/fs/cgroup/cpu.max" in HOST_RESOURCES_QUERY
    assert "usage_usec" in HOST_RESOURCES_QUERY
    assert parse_host_resource_snapshot(
        "64\n262144 196608\n4.25\n20695902555 10347951278\n"
    ) == HostResourceSnapshot(
        64,
        4.25,
        20_695_902_555,
        10_347_951_278,
        262144,
        196608,
        None,
        None,
        None,
        None,
        None,
    )
    assert parse_host_resource_snapshot(
        "64\n262144 196608\n4.25\n20695902555 10347951278\n3000000 100000 1600000\n"
    ) == HostResourceSnapshot(
        64,
        4.25,
        20_695_902_555,
        10_347_951_278,
        262144,
        196608,
        1_600_000,
        3_000_000,
        100_000,
        None,
        None,
    )
    assert parse_host_resource_snapshot(
        "64\n262144 196608\n4.25\n20695902555 10347951278\nmax 100000 1600000\n"
    ) == HostResourceSnapshot(
        64,
        4.25,
        20_695_902_555,
        10_347_951_278,
        262144,
        196608,
        1_600_000,
        None,
        100_000,
        None,
        None,
    )


def test_host_resource_probe_rejects_invalid_cgroup_line() -> None:
    with pytest.raises(CollectionError, match="unrecognized optional line"):
        parse_host_resource_snapshot(
            "64\n262144 196608\n4.25\n20695902555 10347951278\n3000000 100000\n"
        )


def test_host_resource_probe_parses_cgroup_memory_by_marker() -> None:
    assert "mem %s %s" in HOST_RESOURCES_QUERY
    assert "/sys/fs/cgroup/memory.max" in HOST_RESOURCES_QUERY
    limited = parse_host_resource_snapshot(
        "64\n1029120 921600\n4.25\n20695902555 10347951278\n"
        "3000000 100000 1600000\nmem 261993005056 53687091200\n"
    )
    assert limited.memory_total_mib == 1_029_120
    assert limited.memory_limit_mib == 249_856
    assert limited.memory_current_mib == 51_200
    assert limited.cpu_usage_usec == 1_600_000

    unlimited = parse_host_resource_snapshot(
        "64\n1029120 921600\n4.25\n20695902555 10347951278\n"
        "mem max 53687091200\n3000000 100000 1600000\n"
    )
    assert unlimited.memory_limit_mib is None
    assert unlimited.memory_current_mib == 51_200

    unread = parse_host_resource_snapshot(
        "64\n1029120 921600\n4.25\n20695902555 10347951278\n"
    )
    assert unread.memory_limit_mib is None
    assert unread.memory_current_mib is None





def test_fake_collector_never_needs_a_shell(service, inventory) -> None:
    async def fake_runner(endpoint, probe):  # type: ignore[no-untyped-def]
        assert endpoint.id == "endpoint-a"
        assert probe == "endpoint-telemetry"
        return (
            "__SERVERPILOT_GPU__\n"
            "0, GPU-endpoint-a-0, Test GPU, 100000, 0, 100000, 0, 0, 35, 100.0, P0, 00000000:01:00.0\n"
            "__SERVERPILOT_PROCESSES__\n"
            "__SERVERPILOT_PROCESS_DETAILS__\n"
            "__SERVERPILOT_IDENTITY__\n"
            "host-a\nboot-a\n"
            "__SERVERPILOT_HOST_RESOURCES__\n"
            "64\n262144 196608\n4.25\n1000 750\n"
        )

    collector = SSHCollector(inventory, runner=fake_runner)
    result = asyncio.run(collector.collect_selected(service, service.collector_endpoints()))
    assert result["endpoint-a"]["gpu_count"] == 1
    snapshot = service.snapshot(service.local_actor("human"))["data"]
    assert snapshot["endpoints"][0]["host_telemetry"]["memory_available_mib"] == 196608
    assert snapshot["endpoints"][0]["host_telemetry"]["cpu_total_ticks"] == 1000
    assert snapshot["endpoints"][0]["host_telemetry"]["cpu_idle_ticks"] == 750
    # endpoint-b is intentionally a fake failure; no network access happened.
    assert result["endpoint-b"]["error"] == "local_error"


def test_collector_imports_process_details_with_one_combined_ssh(
    inventory: InventoryConfig,
) -> None:
    calls: list[str] = []

    async def fake_runner(endpoint, probe):  # type: ignore[no-untyped-def]
        assert endpoint.id == "endpoint-a"
        calls.append(probe)
        return (
            "__SERVERPILOT_GPU__\n"
            "0, GPU-endpoint-a-0, Test GPU, 100000, 1024, 98976, 10, 2, 35, 100.0, P0, 00000000:01:00.0\n"
            "__SERVERPILOT_PROCESSES__\n"
            "GPU-endpoint-a-0, 123, 1024, python-from-smi\n"
            "__SERVERPILOT_PROCESS_DETAILS__\n"
            "123 alice Fri Oct 30 18:29:39 2026 python3\n"
            "__SERVERPILOT_IDENTITY__\n"
            "host-a\nboot-a\n"
            "__SERVERPILOT_HOST_RESOURCES__\n"
            "64\n262144 196608\n4.25\n1000 750\n"
        )

    observation = asyncio.run(
        SSHCollector(inventory, runner=fake_runner).observe_endpoint(inventory.endpoints[0])
    )

    assert calls == ["endpoint-telemetry"]
    assert len(observation.processes) == 1
    process = observation.processes[0]
    assert process.pid == 123
    assert process.username == "alice"
    assert process.executable == "python3"
    assert process.process_started_at == datetime(2026, 10, 30, 18, 29, 39, tzinfo=UTC)


def _probe_with_process_details(details: str) -> str:
    return (
        "__SERVERPILOT_GPU__\n"
        "0, GPU-endpoint-a-0, Test GPU, 100000, 1024, 98976, 10, 2, 35, 100.0, P0, 00000000:01:00.0\n"
        "__SERVERPILOT_PROCESSES__\n"
        "GPU-endpoint-a-0, 123, 1024, python-from-smi\n"
        "__SERVERPILOT_PROCESS_DETAILS__\n"
        f"{details}\n"
        "__SERVERPILOT_IDENTITY__\n"
        "host-a\nboot-a\n"
        "__SERVERPILOT_HOST_RESOURCES__\n"
        "64\n262144 196608\n4.25\n1000 750\n"
    )


def test_a_slow_probe_does_not_move_a_process_start_time() -> None:
    """A probe's latency once read as a new process, flashing cards to conflict."""

    probe = _probe_with_process_details("123 alice Fri Oct 30 18:29:39 2026 python3")
    now = datetime(2026, 11, 2, tzinfo=UTC)

    fast = parse_raw_node_probe(probe, node_id="self", observed_at=now)
    slow = parse_raw_node_probe(probe, node_id="self", observed_at=now + timedelta(seconds=30))

    assert fast.processes[0].process_started_at == slow.processes[0].process_started_at
    assert "TZ=UTC LC_ALL=C ps -o pid=,user=,lstart=,comm=" in RAW_SSH_COMBINED_QUERY


def test_ps_details_tolerate_a_padded_day_and_a_spaced_command() -> None:
    probe = _probe_with_process_details("123 alice Mon Nov  2 01:02:03 2026 my worker")

    process = parse_raw_node_probe(
        probe, node_id="self", observed_at=datetime(2026, 11, 2, 12, tzinfo=UTC)
    ).processes[0]

    assert process.process_started_at == datetime(2026, 11, 2, 1, 2, 3, tzinfo=UTC)
    assert process.executable == "my worker"


def test_an_unreadable_ps_line_leaves_the_process_without_known_identity() -> None:
    observed_at = datetime(2026, 11, 2, tzinfo=UTC)
    probe = _probe_with_process_details("123 alice 42 python3")

    process = parse_raw_node_probe(probe, node_id="self", observed_at=observed_at).processes[0]

    assert process.username is None
    assert process.process_started_at == observed_at
    assert process.executable == "python-from-smi"


def test_collector_without_processes_uses_one_combined_ssh(
    inventory: InventoryConfig,
) -> None:
    calls: list[str] = []

    async def fake_runner(_endpoint, probe):  # type: ignore[no-untyped-def]
        calls.append(probe)
        return (
            "__SERVERPILOT_GPU__\n"
            "0, GPU-endpoint-a-0, Test GPU, 100000, 0, 100000, 0, 0, 35, 100.0, P0, 00000000:01:00.0\n"
            "__SERVERPILOT_PROCESSES__\n"
            "__SERVERPILOT_PROCESS_DETAILS__\n"
            "__SERVERPILOT_IDENTITY__\n"
            "host-a\nboot-a\n"
            "__SERVERPILOT_HOST_RESOURCES__\n"
            "64\n262144 196608\n4.25\n1000 750\n"
        )

    observation = asyncio.run(
        SSHCollector(inventory, runner=fake_runner).observe_endpoint(inventory.endpoints[0])
    )

    assert calls == ["endpoint-telemetry"]
    assert observation.processes == []


def test_hung_probe_timeout_is_recorded_as_endpoint_failure(
    monkeypatch: pytest.MonkeyPatch,
    service,
    inventory: InventoryConfig,
) -> None:
    async def fake_run_probe(*_args, **_kwargs) -> RawSSHResult:  # type: ignore[no-untyped-def]
        raise TimeoutError("SSH observation timed out after 8 seconds for endpoint-a")

    monkeypatch.setattr(RAW_SSH_OBSERVATION_ADAPTER, "run_probe", fake_run_probe)
    collector = SSHCollector(inventory)

    result = asyncio.run(
        collector.collect_selected(service, [inventory.endpoints[0]])
    )
    endpoint = service.snapshot(service.local_actor("human"))["data"]["endpoints"][0]

    assert result == {"endpoint-a": {"error": "command_timeout"}}
    assert endpoint["monitor"]["status"] == "ERROR"
    assert endpoint["monitor"]["last_attempt_at"] is not None
    assert endpoint["monitor"]["last_success_at"] is None
    assert endpoint["monitor"]["last_error"] == (
        "TimeoutError: SSH observation timed out after 8 seconds for endpoint-a"
    )


def test_collector_keeps_unconfirmed_gpu_probe_online_for_host_telemetry(
    service, inventory
) -> None:
    async def fake_runner(endpoint, probe):  # type: ignore[no-untyped-def]
        assert endpoint.id == "endpoint-a"
        assert probe == "endpoint-telemetry"
        return (
            "__SERVERPILOT_GPU__\n"
            f"{GPU_UNAVAILABLE}\n"
            "__SERVERPILOT_PROCESSES__\n"
            "__SERVERPILOT_PROCESS_DETAILS__\n"
            "__SERVERPILOT_IDENTITY__\n"
            "cpu-host\ncpu-boot\n"
            "__SERVERPILOT_HOST_RESOURCES__\n"
            "32\n131072 98304\n2.5\n"
        )

    collector = SSHCollector(inventory, runner=fake_runner)
    observation = asyncio.run(collector.observe_endpoint(inventory.endpoints[0]))

    assert observation.gpus == []
    assert observation.processes == []
    assert observation.observation_complete is False
    assert observation.nodes[0].gpu_probe_status == "unknown"
    assert observation.nodes[0].host.cpu_count == 32
    assert observation.nodes[0].host.memory_available_mib == 98304

    result = service.ingest_observation(observation)
    assert result["gpu_count"] == 0
    snapshot = service.snapshot(service.local_actor("human"))["data"]
    endpoint = next(value for value in snapshot["endpoints"] if value["id"] == "endpoint-a")
    assert endpoint["monitor"]["status"] == "ONLINE"
    assert endpoint["resource_kind"] == "unknown"
    assert endpoint["host_telemetry"]["cpu_count"] == 32
    assert endpoint["host_telemetry"]["memory_available_mib"] == 98304


def test_collector_keeps_cpu_only_endpoint_online_when_nvidia_smi_returns_no_rows(
    service, inventory
) -> None:
    async def fake_runner(endpoint, probe):  # type: ignore[no-untyped-def]
        assert endpoint.id == "endpoint-a"
        assert probe == "endpoint-telemetry"
        return (
            "__SERVERPILOT_GPU__\n"
            f"{GPU_CPU_ONLY}\n"
            "__SERVERPILOT_PROCESSES__\n"
            "__SERVERPILOT_PROCESS_DETAILS__\n"
            "__SERVERPILOT_IDENTITY__\n"
            "cpu-host\ncpu-boot\n"
            "__SERVERPILOT_HOST_RESOURCES__\n"
            "16\n65536 49152\n1.25\n"
        )

    collector = SSHCollector(inventory, runner=fake_runner)
    observation = asyncio.run(collector.observe_endpoint(inventory.endpoints[0]))

    assert observation.gpus == []
    assert observation.processes == []
    assert observation.observation_complete is True
    assert observation.nodes[0].gpu_probe_status == "cpu_only"
    assert observation.nodes[0].host.cpu_count == 16
    assert observation.nodes[0].host.memory_available_mib == 49152

    service.ingest_observation(observation)
    snapshot = service.snapshot(service.local_actor("human"))["data"]
    endpoint = next(value for value in snapshot["endpoints"] if value["id"] == "endpoint-a")
    assert endpoint["monitor"]["status"] == "ONLINE"
    assert endpoint["resource_kind"] == "cpu_only"
    assert endpoint["monitor"]["last_error"] is None
    assert endpoint["host_telemetry"]["memory_available_mib"] == 49152


def _server_script_snapshot(*, gpu_probe_available: bool = True) -> dict[str, object]:
    gpus: list[dict[str, object]] = []
    processes: list[dict[str, object]] = []
    if gpu_probe_available:
        gpus = [
            {
                "gpu_index": 0,
                "cuda_ordinal": 0,
                "gpu_uuid": "GPU-script-0",
                "name": "Script GPU",
                "total_vram_mib": 80_000,
                "memory_used_mib": 1_024,
                "memory_free_mib": 78_976,
                "gpu_utilization_pct": 10,
                "memory_utilization_pct": 2,
                "temperature_c": 40,
                "power_watts": 125.5,
                "pstate": "P0",
                "health": "OK",
            }
        ]
        processes = [
            {
                "gpu_uuid": "GPU-script-0",
                "pid": 123,
                "used_memory_mib": 1_024,
                "executable": "python",
                "username": "gpu",
                "process_started_at": "2026-08-10T00:00:00+00:00",
            }
        ]
    return {
        "schema_version": SERVER_SCRIPT_SCHEMA_VERSION,
        "identity": {"hostname": "script-host", "boot_id": "script-boot"},
        "host": {
            "cpu_count": 64,
            "load_1m": 1.25,
            "cpu_total_ticks": 1000,
            "cpu_idle_ticks": 750,
            "memory_total_mib": 262_144,
            "memory_available_mib": 196_608,
        },
        "gpu_probe_available": gpu_probe_available,
        "gpus": gpus,
        "processes": processes,
    }


def test_raw_ssh_host_snapshot_forwards_cgroup_line(inventory: InventoryConfig) -> None:
    async def fake_runner(endpoint, probe):  # type: ignore[no-untyped-def]
        assert endpoint.id == "endpoint-a"
        assert probe == "endpoint-telemetry"
        return (
            "__SERVERPILOT_GPU__\n"
            f"{GPU_CPU_ONLY}\n"
            "__SERVERPILOT_PROCESSES__\n"
            "__SERVERPILOT_PROCESS_DETAILS__\n"
            "__SERVERPILOT_IDENTITY__\n"
            "host-a\nboot-a\n"
            "__SERVERPILOT_HOST_RESOURCES__\n"
            "64\n262144 196608\n4.25\n20695902555 10347951278\n"
            "3000000 100000 1600000\nmem 261993005056 53687091200\n"
        )

    observation = asyncio.run(
        SSHCollector(inventory, runner=fake_runner).observe_endpoint(inventory.endpoints[0])
    )

    assert observation.nodes[0].host.cpu_total_ticks == 20_695_902_555
    assert observation.nodes[0].host.cpu_idle_ticks == 10_347_951_278
    assert observation.nodes[0].host.cpu_usage_usec == 1_600_000
    assert observation.nodes[0].host.cpu_quota_usec == 3_000_000
    assert observation.nodes[0].host.cpu_period_usec == 100_000
    assert observation.nodes[0].host.memory_limit_mib == 249_856
    assert observation.nodes[0].host.memory_current_mib == 51_200


def test_server_script_parser_accepts_optional_cgroup_fields() -> None:
    snapshot = _server_script_snapshot()
    snapshot["host"]["cpu_usage_usec"] = 1_600_000
    snapshot["host"]["cpu_quota_usec"] = 3_000_000
    snapshot["host"]["cpu_period_usec"] = 100_000
    observed_at = datetime(2026, 8, 10, tzinfo=UTC)
    observation = parse_server_script_snapshot(
        json.dumps(probe_bundle(snapshot)),
        endpoint_id="endpoint-a",
        observed_at=observed_at,
    )
    assert observation.nodes[0].host.cpu_usage_usec == 1_600_000
    assert observation.nodes[0].host.cpu_quota_usec == 3_000_000
    assert observation.nodes[0].host.cpu_period_usec == 100_000

    snapshot["host"]["cpu_quota_usec"] = None
    snapshot["host"]["memory_limit_mib"] = 249_856
    snapshot["host"]["memory_current_mib"] = 51_200
    observation = parse_server_script_snapshot(
        json.dumps(probe_bundle(snapshot)),
        endpoint_id="endpoint-a",
        observed_at=observed_at,
    )
    assert observation.nodes[0].host.cpu_quota_usec is None
    assert observation.nodes[0].host.memory_limit_mib == 249_856
    assert observation.nodes[0].host.memory_current_mib == 51_200


def test_server_script_parser_accepts_optional_scheduler_capacity() -> None:
    snapshot = _server_script_snapshot(gpu_probe_available=False)
    snapshot["gpu_probe_status"] = "cpu_only"
    snapshot["scheduler"] = {
        "free_gpu_count": 30,
        "gpu_name": "NVIDIA A100-SXM4-80GB",
        "note": "request on demand; nothing is queued",
    }
    observation = parse_server_script_snapshot(
        json.dumps(probe_bundle(snapshot)),
        endpoint_id="slurm-login-p22",
        observed_at=datetime(2026, 8, 10, tzinfo=UTC),
    )
    assert observation.gpus == []
    assert observation.nodes[0].gpu_probe_status == "cpu_only"
    assert observation.scheduler == {
        "free_gpu_count": 30,
        "gpu_name": "NVIDIA A100-SXM4-80GB",
        "note": "request on demand; nothing is queued",
    }


def test_server_script_parser_accepts_optional_scheduler_block_fields() -> None:
    snapshot = _server_script_snapshot(gpu_probe_available=False)
    snapshot["gpu_probe_status"] = "cpu_only"
    snapshot["scheduler"] = {
        "free_gpu_count": 27,
        "gpu_name": "NVIDIA A100-SXM4-80GB",
        "largest_free_block": 8,
        "vram_mib": 81920,
        "max_gpus_per_lease": 8,
        "cpu_cores_per_gpu": 8,
        "memory_mib_per_gpu": 16384,
        "note": "allocated on demand; requests never queue",
    }
    observation = parse_server_script_snapshot(
        json.dumps(probe_bundle(snapshot)),
        endpoint_id="slurm-login-p22",
        observed_at=datetime(2026, 8, 10, tzinfo=UTC),
    )
    assert observation.scheduler == snapshot["scheduler"]


def test_server_script_parser_rejects_largest_free_block_above_free_count() -> None:
    snapshot = _server_script_snapshot(gpu_probe_available=False)
    snapshot["gpu_probe_status"] = "cpu_only"
    snapshot["scheduler"] = {
        "free_gpu_count": 3,
        "gpu_name": "A100",
        "largest_free_block": 8,
    }
    with pytest.raises(CollectionError):
        parse_server_script_snapshot(
            json.dumps(probe_bundle(snapshot)),
            endpoint_id="slurm-login-p22",
            observed_at=datetime(2026, 8, 10, tzinfo=UTC),
        )


def test_server_script_parser_accepts_optional_implementation_version() -> None:
    snapshot = _server_script_snapshot()
    observed_at = datetime(2026, 8, 10, tzinfo=UTC)
    observation = parse_server_script_snapshot(
        json.dumps(probe_bundle(snapshot)),
        endpoint_id="endpoint-a",
        observed_at=observed_at,
    )
    assert take_collector_implementation_version(observation) is None

    snapshot["implementation_version"] = __version__
    observation = parse_server_script_snapshot(
        json.dumps(probe_bundle(snapshot)),
        endpoint_id="endpoint-a",
        observed_at=observed_at,
    )
    assert take_collector_implementation_version(observation) == __version__
    assert take_collector_implementation_version(observation) is None


def test_server_script_parser_rejects_non_string_implementation_version() -> None:
    snapshot = _server_script_snapshot()
    snapshot["implementation_version"] = 2
    with pytest.raises(CollectionError, match="implementation_version"):
        parse_server_script_snapshot(
            json.dumps(probe_bundle(snapshot)),
            endpoint_id="endpoint-a",
            observed_at=datetime(2026, 8, 10, tzinfo=UTC),
        )


def test_server_script_parser_rejects_unknown_scheduler_fields() -> None:
    snapshot = _server_script_snapshot(gpu_probe_available=False)
    snapshot["gpu_probe_status"] = "cpu_only"
    snapshot["scheduler"] = {
        "free_gpu_count": 1,
        "gpu_name": "A100",
        "queue": True,
    }
    with pytest.raises(CollectionError):
        parse_server_script_snapshot(
            json.dumps(probe_bundle(snapshot)),
            endpoint_id="slurm-login-p22",
            observed_at=datetime(2026, 8, 10, tzinfo=UTC),
        )


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        json.dumps({"schema_version": 1}),
        '{"schema_version":1,"schema_version":1}',
        json.dumps({**_server_script_snapshot(), "unexpected": True}),
    ],
)
def test_server_script_parser_rejects_malformed_or_unsafe_snapshot(raw: str) -> None:
    with pytest.raises(CollectionError):
        parse_server_script_snapshot(
            raw,
            endpoint_id="endpoint-a",
            observed_at=datetime.now(UTC),
        )


def test_server_script_parser_rejects_oversized_or_duplicate_gpu_identities() -> None:
    oversized = "x" * (MAX_SERVER_SCRIPT_SNAPSHOT_BYTES + 1)
    with pytest.raises(CollectionError, match="stdout limit"):
        parse_server_script_snapshot(
            oversized,
            endpoint_id="endpoint-a",
            observed_at=datetime.now(UTC),
        )

    duplicate = _server_script_snapshot()
    gpus = duplicate["gpus"]
    assert isinstance(gpus, list)
    gpus.append(dict(gpus[0]))
    parsed = parse_server_script_snapshot(json.dumps(probe_bundle(duplicate)), endpoint_id="endpoint-a", observed_at=datetime.now(UTC))
    assert not parsed.nodes
    assert parsed.failures[0].error_code == "parse_error"


def test_inventory_allows_no_initial_endpoints() -> None:
    inventory = InventoryConfig(
        schema_version=1,
        projects=[ProjectConfig(id="project-a", display_name="Project A")],
        endpoints=[],
    )
    assert inventory.endpoints == []


def test_inventory_allows_no_projects_or_endpoint_project_scope() -> None:
    inventory = InventoryConfig(
        schema_version=1,
        endpoints=[
            EndpointConfig(
                id="endpoint-a",
                host="127.0.0.1",
                port=2201,
                ssh_user="gpu",
                workspace_path="/srv/project-a",
            )
        ],
    )
    assert inventory.projects == []
    assert inventory.endpoints[0].project_ids == []


def test_host_resource_probe_parses_arch_shm_disks_and_gpu_metadata() -> None:
    raw = (
        "__SERVERPILOT_GPU__\n"
        "0, GPU-0, NVIDIA H100 80GB HBM3, 81559, 0, 81559, 0, 0, 32, 70.0, P0, 00000000:01:00.0\n"
        "1, GPU-1, NVIDIA H100 80GB HBM3, 81559, 0, 81559, 0, 0, 33, 72.0, P0, 00000000:02:00.0\n"
        "__SERVERPILOT_PROCESSES__\n"
        "__SERVERPILOT_PROCESS_DETAILS__\n"
        "__SERVERPILOT_IDENTITY__\n"
        "gpu-node-01\nboot-h100\n"
        "__SERVERPILOT_HOST_RESOURCES__\n"
        "128\n1048576 900000\n3.5\n10000 8000\n"
        "arch x86_64\n"
        "shm 67108864 66060288\n"
        "disk 104857600 52428800 /\n"
        "disk 2147483648 1610612736 /mnt/shared data\n"
        "disk 10485760 8388608 /tmp\n"
        "gcap GPU-0 9.0 550.54.15\n"
        "gcap GPU-1 9.0 550.54.15\n"
        "topo nvlink\n"
    )
    node = parse_raw_node_probe(raw, node_id="self", observed_at=datetime(2026, 12, 12, tzinfo=UTC))
    assert node.host.cpu_arch == "x86_64"
    assert node.host.shm_total_mib == 65_536
    assert node.host.shm_available_mib == 64_512
    assert [(d.mount, d.total_mib, d.available_mib) for d in node.host.disks] == [
        ("/", 102_400, 51_200),
        ("/mnt/shared data", 2_097_152, 1_572_864),
        ("/tmp", 10_240, 8_192),
    ]
    assert node.host.gpu_driver_version == "550.54.15"
    assert node.host.gpu_interconnect == "nvlink"
    assert [gpu.compute_capability for gpu in node.gpus] == ["9.0", "9.0"]

    # Older drivers without compute_cap still supply driver_version via N/A placeholder.
    fallback = parse_host_resource_snapshot(
        "32\n65536 32768\n1.0\n1000 500\ngcap GPU-0 N/A 470.182.03\ntopo pcie\n"
    )
    assert fallback.gpu_compute_caps == ()
    assert fallback.gpu_driver_version == "470.182.03"
    assert fallback.gpu_interconnect == "pcie"


@pytest.mark.parametrize(
    "bad_line",
    [
        "arch x86_64 extra",
        "shm 0 0",
        "disk 1024 512 relative/path",
        "gcap GPU-0 invalid 550.54",
        "topo infiniband",
    ],
)
def test_host_resource_probe_rejects_malformed_extended_lines(bad_line: str) -> None:
    with pytest.raises(CollectionError):
        parse_host_resource_snapshot(f"16\n32768 16384\n1.0\n100 50\n{bad_line}\n")
