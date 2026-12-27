"""Independent MCP processes exercising a loopback API and synthetic SSH hosts."""

from __future__ import annotations

import asyncio
import base64
import os
import socket
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from serverpilot.config import InventoryConfig
from serverpilot.host_identity import HostKey, HostTrust
from tests.helpers import observation
from tests.test_job_queue import FakeServers


@pytest.fixture
def sandbox(build_app, tmp_path: Path):
    known_hosts = tmp_path / "known_hosts"
    fake = FakeServers(tmp_path)

    class Collector:
        control_dir = None

        async def collect_selected(self, service, endpoints):
            for endpoint in endpoints:
                assert endpoint.host == "node.example.test"
                if endpoint.port == 7212 and not known_hosts.exists():
                    await service.in_domain(service.record_provider_failure, endpoint.id,
                                            "Host key verification failed", "host_key_rejected")
                else:
                    await service.in_domain(service.ingest_observation, observation(endpoint.id, count=4))
            return {}

    def scan(host: str, port: int) -> HostKey:
        assert (host, port) == ("node.example.test", 7212)
        data = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"a" * 32
        return HostKey("ssh-ed25519", base64.b64encode(data).decode())

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        app = build_app(
            "workflows", inventory_config=InventoryConfig(schema_version=1, projects=[], endpoints=[]),
            bind_host="127.0.0.1", bind_port=port, rate_limit_per_minute=3000,
            collector=Collector(), keepalive_adapter_resolver=lambda _: None,
        )
        app.state.service.host_trust = HostTrust(known_hosts, scan=scan)
        app.state.job_command_runner = fake.run
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert time.monotonic() < deadline and thread.is_alive()
                time.sleep(0.02)
            yield f"http://127.0.0.1:{port}", tmp_path, app, fake
        finally:
            server.should_exit = True
            thread.join(timeout=10)


@asynccontextmanager
async def agent(sandbox):
    url, home, _, _ = sandbox
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "serverpilot.mcp_server"], cwd=str(home),
        env={"HOME": str(home), "USERPROFILE": str(home), "PATH": os.environ.get("PATH", ""),
             "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
             "SERVERPILOT_URL": url, "SERVERPILOT_AUTOSTART": "0", "SERVERPILOT_PROJECT": "lab"},
    )
    async with (
        stdio_client(params) as streams,
        ClientSession(*streams, read_timeout_seconds=timedelta(seconds=20)) as session,
    ):
        await session.initialize()
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert list(tools) == ["status", "allocate", "queue", "release", "task_control", "server", "group", "project"]
        assert all(t.inputSchema["additionalProperties"] is False for t in tools.values())

        async def call(tool, *, refused=False, **kwargs):
            result = await session.call_tool(tool, kwargs)
            assert not result.isError, (tool, kwargs, result.content)
            response = result.structuredContent
            assert response["ok"] is not refused, (tool, kwargs, response)
            return response

        yield call


async def register(call):
    await call("group", action="create", group="百舸", cwd="/shared",
               guide={"data": "Datasets under /shared/data are read-only."})
    ssh = "ssh -p 7212 gpu@node.example.test"
    await call("status", server=ssh, refused=True)
    assert not (await call("status", group="百舸"))["servers"]
    first = await call("server", action="add", ssh=ssh, group="百舸")
    assert first["registered"] and first["changed"] and first["cwd"] == "/shared"
    assert not first["observation"]["observed"] and first["next"]["human"]
    repeat = await call("server", action="add", ssh=ssh, group="百舸")
    assert not repeat["changed"] and repeat["server"] == first["server"]
    server = first["server"]
    key = first["host_key"]
    await call("server", action="trust", server=server, host_key={**key, "port": 22}, refused=True)
    verified = await call("server", action="trust", server=server, host_key=key)
    assert verified["observation"]["verified"]
    assert verified["observation"]["available_gpu_count"] == 4
    return server


def test_host_and_group_lifecycle(sandbox):
    async def run():
        async with agent(sandbox) as call:
            server = await register(call)
            assert (await call("server", action="verify", server=server))["observation"]["verified"]
            await call("server", action="keepalive", server=server, keepalive={"enabled": False})
            await call("server", action="update", server=server, guide={"storage": "Scratch is ephemeral."})
            detail = (await call("status", server="node.example.test:7212"))["server"]
            assert detail["ssh_user"] == "gpu"
            assert "data" in detail["group_guide"] and "storage" in detail["server_guide"]
            assert "read-only" not in str(await call("status"))
            await call("group", action="update", group="百舸", guide={"network": "Use the internal mirror."})
            await call("group", action="rename", group="百舸", new_name="training-east")
            await call("status", group="百舸", refused=True)
            await call("group", action="create", group="二组", cwd="/other")
            await call("server", action="update", server=server, group="二组", guide={"storage": None})
            moved = (await call("status", server=server))["server"]
            assert moved["cwd"] == "/other" and "server_guide" not in moved and "group_guide" not in moved
            await call("group", action="remove", group="二组", refused=True)
            updated = await call("server", action="update", server=server, ssh_user="new_login")
            assert updated["next"]["tool"] == "server" and updated["ssh"]["user"] == "new_login"
            await call("status", server="ssh -p 7212 gpu@node.example.test", refused=True)
            again = await call("server", action="verify", server=server)
            assert again["observation"]["verified"]
            await call("server", action="remove", server=server)
            await call("group", action="remove", group="二组")
            await call("group", action="remove", group="training-east")
            assert not (await call("status"))["groups"]

    asyncio.run(run())


def test_interactive_team_and_group_reuse(sandbox):
    async def run():
        async with agent(sandbox) as a, agent(sandbox) as b:
            server = await register(a)
            await a("project", action="set", project="lab", groups=["百舸"], max_gpus=2, allow_queue=True, revision=0)
            check = await a("status", group="百舸", needs={"gpu_count": 2})
            assert check["preview"]["available"]
            assert (await b("status"))["delegation"]["max_gpus"] == 2
            launch = await a("allocate", task="train", group="百舸", gpu_count=2)
            ref = launch["run"]
            assert launch["servers"][0]["server_id"] == server
            await b("allocate", task="extra", group="百舸", refused=True)
            assert (await b("status", run=ref))["task"] == "train"
            await b("allocate", action="resume", run=ref)
            await a("allocate", action="heartbeat", run=ref)
            changed = await b("allocate", action="resize", run=ref, version=launch["version"], gpu_count=1)
            await a("release", run=ref, version=launch["version"], refused=True)
            assert (await b("release", run=ref, version=changed["version"]))["ended"]
            assert (await a("status", run=ref))["ended"]
            await a("group", action="rename", group="百舸", new_name="training-east")
            policy = (await a("status"))["delegation"]
            assert policy["groups"] == ["training-east"]
            await a("group", action="create", group="百舸", cwd="/other")
            stale = await b("group", action="update", group="百舸", cwd="/stale", refused=True)
            assert stale["error"]["code"] == "state_changed"
            await b("project", action="clear", project="lab", revision=policy["revision"])
            await a("allocate", task="again", group="training-east", refused=True)
            once = await a("allocate", task="again", group="training-east", authorized_once=True)
            assert (await a("release", run=once["run"], version=once["version"]))["ended"]

    asyncio.run(run())


def ref(job):
    return {key: job[key] for key in ("run", "version", "attempt")}


def test_queue_edit_cancel_and_stop(sandbox):
    async def run():
        _, _, app, fake = sandbox
        async with agent(sandbox) as call:
            server = await register(call)
            jobs = [{"task": name, "command": f"train {name}", "group": "百舸", "gpu_count": 4}
                    for name in ["first", "second"]]
            queued = (await call("queue", jobs=jobs, request_id="batch-1"))["jobs"]
            assert (await call("queue", jobs=jobs, request_id="batch-1"))["jobs"] == queued
            await call("queue", jobs=jobs[:1], request_id="batch-1", refused=True)
            await call("queue", action="reorder", jobs=[ref(job) for job in reversed(queued)])
            old = (await call("status", task="first"))["job"]
            await call("queue", action="replace", jobs=[{**jobs[0], **ref(old), "command": "new train"}])
            await call("task_control", action="cancel_waiting", **ref(old), refused=True)
            current = (await call("status", run=old["run"]))["job"]
            assert current["command"] == "new train"
            await call("task_control", action="cancel_waiting", **ref(current))
            await call("release", run=queued[1]["run"], refused=True)
            for _ in range(3):
                await app.state.dispatch_jobs()
            running = (await call("status", task="second"))["job"]
            assert running["state"] == "running", running
            await call("task_control", action="cancel_waiting", **ref(running), refused=True)
            assert not fake.host(server).signals
            await call("task_control", action="stop_running", **ref(running))
            for _ in range(3):
                await app.state.dispatch_jobs()
            assert fake.host(server).signals
            assert (await call("status", run=running["run"]))["job"]["ended_at"]

    asyncio.run(run())


def test_two_windows_cannot_turn_a_cancel_into_a_stop_or_stop_a_retry(sandbox):
    async def run():
        _, _, app, fake = sandbox
        async with agent(sandbox) as producer, agent(sandbox) as observer:
            server = await register(producer)
            batch = await producer("queue", jobs=[
                {"task": "first", "command": "run first", "group": "百舸", "gpu_count": 4},
                {"task": "next", "command": "run next", "group": "百舸", "gpu_count": 4, "retries": 1},
            ])
            await app.state.dispatch_jobs()
            job = batch["jobs"][1]["run"]
            waiting = (await observer("status", run=job))["job"]
            assert waiting["delivery"] == "received" and waiting["offline_ready"], waiting
            fake.exit("run first", 0)
            fake.tick(server)
            assert len(fake.started("run next")) == 1
            await observer("task_control", action="cancel_waiting", **ref(waiting))
            fake.away.add(server)
            await app.state.dispatch_jobs()
            offline = (await producer("status", run=job))["job"]
            assert offline["pending_action"] == "cancel_waiting" and offline["sync_error"]
            fake.away.clear()
            await app.state.dispatch_jobs()
            running = (await observer("status", run=job))["job"]
            assert running["control_result"] == "job_changed" and running["state"] == "running"
            assert not fake.host(server).signals
            fake.exit("run next", 1)
            fake.tick(server)
            assert len(fake.started("run next")) == 2
            await observer("task_control", action="stop_running", **ref(running))
            await app.state.dispatch_jobs()
            retry = (await producer("status", run=job))["job"]
            assert retry["attempt"] == 2 and retry["state"] == "running", retry
            await observer("task_control", action="stop_running", **ref(running), refused=True)
            assert not fake.host(server).signals
            await producer("task_control", action="stop_running", **ref(retry))
            await app.state.dispatch_jobs()
            assert fake.host(server).signals == [(fake.started("run next")[-1]["pid"], "TERM")]
            assert (await observer("status", run=job))["job"]["state"] == "cancelled"

    asyncio.run(run())


def test_pinned_resize_keeps_each_servers_storage_guide(sandbox):
    async def run():
        async with agent(sandbox) as call:
            original = await register(call)
            await call("server", action="update", server=original, guide={"storage": "Use disk A."})
            added = await call(
                "server", action="add", ssh="ssh -p 7213 gpu@node.example.test",
                group="百舸", guide={"storage": "Use disk B."},
            )
            lease = await call("allocate", task="grow", group="百舸", server=original)
            expanded = await call(
                "allocate", action="resize", run=lease["run"], version=lease["version"],
                gpu_count=2, server=added["server"],
            )
            assert {s["server_id"]: s["server_guide"]["storage"] for s in expanded["servers"]} == {
                original: "Use disk A.", added["server"]: "Use disk B.",
            }
            assert (await call("release", run=expanded["run"], version=expanded["version"]))["ended"]

    asyncio.run(run())


def test_interactive_stop_requires_the_calling_window_to_review_processes(sandbox, monkeypatch):
    from tests.helpers import age_out_processes, process_for_gpu

    seen = []

    async def stop(endpoint, target, *, run):
        seen.extend(process.pid for process in target.seen)
        return [{"pid": process.pid, "result": "stopped"} for process in target.seen]

    monkeypatch.setattr("serverpilot.api.sealed_runner", lambda _: None)
    monkeypatch.setattr("serverpilot.api.stop_processes", stop)

    async def run():
        _, _, app, _ = sandbox
        service = app.state.service
        async with agent(sandbox) as first, agent(sandbox) as second:
            server = await register(first)
            lease = await first("allocate", task="training", group="百舸")
            gpu = lease["servers"][0]["cards"][0]["gpu_id"]
            service.ingest_observation(observation(server, processes=[process_for_gpu(gpu, pid=1231)]))
            reviewed = await first("status", run=lease["run"])
            action = {"action": "stop_running", "run": reviewed["run"], "version": reviewed["version"]}
            age_out_processes(service)
            service.ingest_observation(observation(server, processes=[process_for_gpu(gpu, pid=1232)]))
            stale = await first("task_control", **action, refused=True)
            assert stale["error"]["code"] == "process_set_changed"
            unreviewed = await second("task_control", **action, refused=True)
            assert unreviewed["error"]["code"] == "version_required"
            assert unreviewed["error"]["next"] == {"tool": "status", "args": {"run": lease["run"]}}
            assert not seen
            current = await second("status", run=lease["run"])
            assert current["version"] == reviewed["version"]
            assert (await second("task_control", **action))["ended"]
            assert seen == [1232]

    asyncio.run(run())


def test_overview_does_not_rebind_a_reused_group_name(sandbox):
    async def run():
        async with agent(sandbox) as editor, agent(sandbox) as operator:
            await register(editor)
            assert (await operator("status", group="百舸"))["cwd"] == "/shared"
            await editor("group", action="rename", group="百舸", new_name="original")
            await editor("group", action="create", group="百舸", cwd="/replacement")
            await editor("server", action="add", group="百舸", ssh="ssh -p 7213 gpu@node.example.test")
            overview = await operator("status")
            assert any(row["name"] == "百舸" and row["cwd"] == "/replacement" for row in overview["groups"])
            stale = await operator("group", action="update", group="百舸", cwd="/wrong", refused=True)
            assert stale["error"]["code"] == "state_changed"
            assert stale["error"]["next"] == {"tool": "status", "args": {"group": "百舸"}}
            assert (await operator("status", group="百舸"))["cwd"] == "/replacement"
            saved = await operator("group", action="update", group="百舸", cwd="/reviewed")
            assert saved["cwd"] == "/reviewed"
            assert (await editor("status", group="original"))["cwd"] == "/shared"

    asyncio.run(run())


def test_server_detail_protects_its_group_across_rename_and_equivalent_spellings(sandbox):
    async def run():
        async with agent(sandbox) as editor, agent(sandbox) as operator:
            server = await register(editor)
            await editor("group", action="rename", group="百舸", new_name="Café")
            assert (await operator("status", server=server))["server"]["group"] == "Café"
            await editor("group", action="rename", group="Café", new_name="original")
            await editor("group", action="create", group="Café", cwd="/replacement")
            ssh = "ssh -p 7213 gpu@node.example.test"
            spelling = " Cafe\u0301 "
            for name in ("Café", spelling):
                stale = await operator("server", action="add", group=name, ssh=ssh, refused=True)
                assert stale["error"]["code"] == "state_changed"
                assert stale["error"]["next"] == {"tool": "status", "args": {"group": name}}
            await operator("status", group="Café", server=server, refused=True)
            await operator("group", action="update", group=spelling, cwd="/wrong", refused=True)
            await operator("project", action="set", project="lab", groups=[spelling],
                           revision=0, max_gpus=1, refused=True)
            replacement = await operator("status", group=spelling)
            assert replacement["cwd"] == "/replacement" and replacement["servers"] == []
            added = await operator("server", action="add", group="Café", ssh=ssh)
            assert added["cwd"] == "/replacement"
            policy = await operator("project", action="set", project="lab", groups=[spelling],
                                    revision=0, max_gpus=1)
            assert policy["delegation"]["groups"] == ["Café"]

    asyncio.run(run())


def test_version_follows_server_across_id_alias_address_and_ssh(sandbox):
    async def run():
        async with agent(sandbox) as editor, agent(sandbox) as operator:
            server = await register(editor)
            address = "NODE.example.test.:7212"
            ssh = "ssh -p7212 gpu@node.example.test"
            assert (await operator("status", server=server))["server"]["cwd"] == "/shared"
            await editor("server", action="update", server=server, cwd="/new", alias="lab-host")
            for key in (server, address, ssh, "lab-host"):
                stale = await operator("server", action="update", server=key, cwd="/wrong", refused=True)
                assert stale["error"]["code"] == "state_changed"
                assert stale["error"]["next"] == {"tool": "status", "args": {"server": key}}
            assert (await operator("status", server=ssh))["server"]["cwd"] == "/new"
            saved = await operator("server", action="update", server="lab-host", cwd="/accepted")
            assert saved["cwd"] == "/accepted"
            await operator("server", action="update", server=address, cwd="/local")
            await operator("server", action="keepalive", server=server, keepalive={"enabled": False})
            await operator("server", action="update", server=ssh, inherit_cwd=True)
            await editor("status", server=address)
            await editor("server", action="update", server=server, ssh_user="collector")
            stale = await operator("server", action="remove", server=address, refused=True)
            assert stale["error"]["code"] == "state_changed"
            mismatch = await operator("status", server=ssh, refused=True)
            assert mismatch["error"]["code"] == "ssh_user_mismatch"
            assert (await operator("status", server="lab-host"))["server"]["ssh_user"] == "collector"
            await operator("server", action="update", server=server, cwd="/reviewed")

    asyncio.run(run())


def test_repeated_claim_never_instructs_agent_to_start_another_copy(sandbox):
    from tests.helpers import process_for_gpu

    async def run():
        _, _, app, _ = sandbox
        async with agent(sandbox) as call:
            server = await register(call)
            request = {"task": "training", "group": "百舸", "server": server}
            first = await call("allocate", **request)
            gpu = first["servers"][0]["cards"][0]["gpu_id"]
            app.state.service.ingest_observation(observation(server, processes=[process_for_gpu(gpu)]))
            again = await call("allocate", **request)
            assert again["existing"] and again["run"] == first["run"]
            assert again["next"] and again["next"] != first["next"]
            assert "Enter servers[] and start now" not in again["next"]

    asyncio.run(run())


def test_agent_maintains_human_group_description_without_changing_guide(sandbox):
    async def run():
        _, _, app, _ = sandbox
        service = app.state.service
        reader = service.local_actor("desktop-app", register=False)

        def human_view():
            return service.snapshot(reader)["data"]["server_groups"][0]

        async with agent(sandbox) as editor, agent(sandbox) as peer:
            created = await editor(
                "group", action="create", group="训练", cwd="/shared",
                description="用于自用训练和批量评测。", guide={"data": "Shared weights are read-only."},
            )
            assert created["description"] == human_view()["description"] == "用于自用训练和批量评测。"
            assert "guide" not in human_view()
            assert "Shared weights" not in str(human_view())
            old = await peer("status", group="训练")
            assert old["description"] == created["description"]
            revised = await editor("group", action="update", group="训练", description="用于视频模型训练。")
            assert revised["description"] == human_view()["description"] == "用于视频模型训练。"
            stale = await peer("group", action="update", group="训练", description="", refused=True)
            assert stale["error"]["code"] == "state_changed"
            current = await peer("status", group="训练")
            assert current["description"] == revised["description"] and current["group_guide"] == old["group_guide"]
            guide = await peer("group", action="update", group="训练", guide={"storage": "Scratch is temporary."})
            assert guide["description"] == revised["description"]
            for invalid in ["   ", "多行\n说明", "TOKEN=obviously-fake", "bash train.sh"]:
                await peer("group", action="update", group="训练", description=invalid, refused=True)
            assert human_view()["description"] == revised["description"]
            cleared = await peer("group", action="update", group="训练", description="")
            assert cleared["changed"] and cleared["description"] is None and human_view()["description"] is None
            assert not (await peer("group", action="update", group="训练", description=""))["changed"]
            detail = await editor("status", group="训练")
            assert detail["description"] is None
            assert detail["group_guide"] == {**old["group_guide"], "storage": "Scratch is temporary."}

    asyncio.run(run())
