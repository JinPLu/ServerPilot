from __future__ import annotations

import asyncio
import threading

import httpx
import pytest

from serverpilot import API_CAPABILITIES, __version__, daemon, mcp_server
from serverpilot.agent_contract import AGENT_TOOLS
from serverpilot.client import (
    CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS,
    CONTROL_PLANE_READ_TIMEOUT_SECONDS,
)
from serverpilot.daemon import DaemonError, ensure_broker_ready_for_mcp
from serverpilot.mcp_server import mcp
from tests.helpers import tools


def test_mcp_rejects_a_control_plane_from_another_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "version": "1.9.0",
            "capabilities": list(API_CAPABILITIES),
        },
    )

    with pytest.raises(DaemonError, match="Restart the ServerPilot control plane") as captured:
        ensure_broker_ready_for_mcp()
    assert "this MCP is ServerPilot" in str(captured.value)
    assert __version__ in str(captured.value)
    assert "1.9.0" in str(captured.value)


def test_mcp_rejects_a_control_plane_missing_declared_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "version": __version__,
            "capabilities": [item for item in API_CAPABILITIES if item != "server_group_crud"],
        },
    )

    with pytest.raises(DaemonError, match="server_group_crud") as captured:
        ensure_broker_ready_for_mcp()
    assert "Restart the ServerPilot control plane" in str(captured.value)


def test_mcp_accepts_a_control_plane_from_this_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daemon.sys, "platform", "win32")
    monkeypatch.setattr(
        daemon,
        "_probe_json",
        lambda *_args, **_kwargs: {
            "status": "live",
            "schema_version": "v1",
            "version": __version__,
            "capabilities": list(API_CAPABILITIES),
        },
    )

    ensure_broker_ready_for_mcp()


def test_lifespan_ensures_the_daemon_off_the_event_loop_and_closes_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure_threads: list[int] = []
    monkeypatch.setattr(
        mcp_server,
        "ensure_broker_ready_for_mcp",
        lambda: ensure_threads.append(threading.get_ident()),
    )

    async def run() -> None:
        loop_thread = threading.get_ident()
        async with mcp_server._mcp_lifespan(mcp):
            client = mcp_server._http_client
            assert client is not None
            assert client.trust_env is False
            first = mcp_server._broker("agent")
            second = mcp_server._broker("other")
            assert first._http is client
            assert second._http is client
        assert mcp_server._http_client is None
        assert client.is_closed
        assert ensure_threads == [ensure_threads[0]]
        assert ensure_threads[0] != loop_thread

    asyncio.run(run())


def test_routine_tools_do_not_ensure_the_daemon_on_the_call_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_server,
        "ensure_broker_ready_for_mcp",
        lambda: (_ for _ in ()).throw(AssertionError("ensure must not run per tool call")),
    )

    posts = []

    class Fake:
        def snapshot(self, **_kwargs: object) -> dict[str, object]:
            return {"data": {"summary": {"total_gpus": 0}, "gpus": [], "endpoints": []}}

        def get(self, path: str, **_kwargs: object) -> dict[str, object]:
            if path == "/api/v2/projects":
                return {"projects": [{"project": "tests", "state": "none", "revision": 0}]}
            if path == "/api/v2/leases/status":
                return {"lease_id": "lease-a", "resource_epoch": 0, "ended": {"reason": "workload_completed"}}
            return {"groups": []} if path == "/api/v2/capacity" else {"mine": [], "recoverable": [], "other_cards": 0}

        def post(self, path: str, *_args: object, **_kwargs: object) -> dict[str, object]:
            posts.append(path)
            if path == "/api/v2/sessions":
                return {}
            raise AssertionError(f"unexpected mutation {path}")

    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: Fake())

    assert tools.status()["groups"] == []
    assert tools.status(run="lease-a")["ended"] == {"reason": "workload_completed"}
    assert posts == []
    assert tools.release(run="lease-a")["ended"] is True


def test_in_flight_tool_calls_overlap_on_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = 0
    gate = asyncio.Event()
    overlapped = asyncio.Event()

    class Slow:
        async def post(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            return {}

        async def get(self, path: str, **_kwargs: object) -> dict[str, object]:
            nonlocal started
            if path == "/api/v2/projects":
                return {"projects": [{"project": "tests", "state": "none", "revision": 0}]}
            if path != "/api/v2/capacity":
                return {"mine": [], "recoverable": [], "other_cards": 0}
            started += 1
            if started >= 2:
                overlapped.set()
            await gate.wait()
            return {"groups": []}

    monkeypatch.setattr(mcp_server, "_session_client", lambda actor: Slow())

    async def run() -> None:
        first = asyncio.create_task(mcp.call_tool("status", {}))
        second = asyncio.create_task(mcp.call_tool("status", {}))
        await asyncio.wait_for(overlapped.wait(), timeout=2)
        assert started == 2
        gate.set()
        for result in await asyncio.gather(first, second):
            assert result[1]["ok"] is True

    asyncio.run(run())


def test_tool_parameter_names_match_the_contract() -> None:
    listed = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert set(listed) == {tool.name for tool in AGENT_TOOLS}
    for tool in AGENT_TOOLS:
        if "..." not in tool.parameters:
            assert set(listed[tool.name].inputSchema["properties"]) == set(tool.parameter_names)
    assert set(listed["allocate"].inputSchema["properties"]) == {
        "task", "gpu_count", "group", "server", "duration_seconds",
        "min_available_cpu_cores", "min_available_memory_mib",
        "action", "run", "version", "authorized_once", "project",
    }


def test_async_broker_claim_waits_out_the_server_budget() -> None:
    recorded: list[float | None] = []

    class FakeHttp:
        async def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
            del method, url
            timeout = kwargs.get("timeout")
            recorded.append(timeout if isinstance(timeout, int | float) else None)
            return httpx.Response(200, json={"schema_version": "v1", "data": {}})

    async def run() -> None:
        broker = mcp_server._AsyncBroker(
            FakeHttp(),  # type: ignore[arg-type]
            url="http://127.0.0.1:8787",
            actor="agent",
        )
        await broker.get("/api/v2/snapshot")
        await broker.post(
            "/api/v2/leases",
            {"gpu_count": 8},
        )

    asyncio.run(run())
    assert recorded == [
        CONTROL_PLANE_READ_TIMEOUT_SECONDS,
        CONTROL_PLANE_CLAIM_TIMEOUT_SECONDS,
    ]


def test_object_parameters_publish_nested_schemas() -> None:
    tools = asyncio.run(mcp.list_tools())
    names = {tool.name for tool in tools}
    assert "gpu_scheduler_submit_once" not in names
    assert "resource_evaluate_plan" not in names
    assert "resource_claim" not in names
    schema = next(tool.inputSchema for tool in tools if tool.name == "queue")
    items = schema["properties"]["jobs"]["items"]["anyOf"]
    variants = {item["$ref"].split("/")[-1] for item in items}
    assert variants == {"QueuedJob", "JobReference"}
    reference = schema["$defs"]["JobReference"]
    assert set(reference["required"]) == {"run", "attempt", "version"}
    assert reference["additionalProperties"] is False
    fields = set(schema["$defs"]["QueuedJob"]["properties"])
    assert {"command", "group", "server", "run", "attempt", "version"} <= fields
    assert not {"job_id", "server_id", "server_group_id"} & fields
