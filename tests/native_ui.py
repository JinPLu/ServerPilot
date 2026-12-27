"""Opt-in macOS UI gate. Run with python -m tests.native_ui --output /tmp/ui-results.

The only app under test is the root bundle, run against a private loopback
broker. Synthetic endpoints, a fake collector and a fake job runner mean this
test never needs SSH, a login key or an available GPU. UI events are sent only
to the isolated process. Screenshots are scoped to its own window.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import logging
import os
import plistlib
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from fastapi.responses import JSONResponse

from serverpilot.api import create_app
from serverpilot.collector import parse_server_script_snapshot
from serverpilot.config import Settings
from serverpilot.host_identity import HostKey, HostTrust
from serverpilot.plugins import PluginInfo
from serverpilot.timeutil import utcnow
from tests.helpers import observation, process_for_gpu
from tests.test_job_queue import FakeServers
from tests.test_keepalive_api_mcp import FakeKeepaliveAdapter
from tests.test_mcp_workflows import agent
from tests.test_provider_allocations import allocation_fact, provider_snapshot

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "ServerPilot.app/Contents/MacOS/ServerPilot"
DRIVER = ROOT / "scripts/native_ui_driver.swift"


COUNTS = {
    "train-a": 8,
    "train-b": 4,
    "server-with-a-very-long-hostname-for-width-checks": 2,
    "cpu-c": 0,
}
TRIAL = "image-generation-shared-trunk-benchmark-trial-"

PROVIDER = PluginInfo(
    plugin_id="sample-provider",
    display_name="模拟集群",
    schema_version=5,
    capabilities=("observe", "apply", "release", "connect", "disconnect"),
    path=Path("/not-executed"),
    source="local",
    release_granularity="allocation",
    entry_kind="allocation",
    limits={
        "lease_ends": "hard_kill_at_time_limit",
        "max_lease_seconds": 86400,
        "apply_max_seconds": 40,
        "queues": False,
    },
)


class FakeCollector:
    def __init__(self, adapter):
        self.adapter = adapter
        self.records = {}
        self.allocations = []

    def payload(self, endpoint_id):
        count = COUNTS.get(endpoint_id, 4)
        processes = [
            self.records.setdefault(pid, process_for_gpu(uuid, pid=pid))
            for uuid, pid in self.adapter.active_pids.items()
            if uuid.startswith(f"GPU-{endpoint_id}-")
        ]
        return observation(
            endpoint_id,
            count=count,
            gpu_probe_status="gpu" if count else "cpu_only",
            processes=processes,
        )

    def provider(self, endpoint_id):
        return parse_server_script_snapshot(
            provider_snapshot(self.allocations), endpoint_id=endpoint_id, observed_at=utcnow()
        )

    async def collect_selected(self, service, endpoints):
        result = {}
        for endpoint in endpoints:
            assert endpoint.host.endswith(".test")
            if endpoint.observation_profile == PROVIDER.plugin_id:
                result[endpoint.id] = await service.in_domain(
                    service.ingest_observation, self.provider(endpoint.id)
                )
            elif endpoint.host == "trust.test" and not service.host_trust.path.exists():
                failure = "CollectionError: Host key verification failed."
                await service.in_domain(
                    service.record_provider_failure, endpoint.id, failure, "host_key_rejected"
                )
                result[endpoint.id] = {"error": failure}
            else:
                result[endpoint.id] = await service.in_domain(
                    service.ingest_observation, self.payload(endpoint.id)
                )
        return result


def isolated_app(home, port):
    groups = ["training", "training", "eval", "eval"]
    inventory = {
        "schema_version": 1,
        "projects": [{"id": "project-a", "display_name": "Project A"}],
        "server_groups": [
            {
                "id": "training",
                "display_name": "训练集群",
                "workspace_path": "/shared/train",
                "description": "模型训练",
            },
            {"id": "eval", "display_name": "评测集群", "workspace_path": "/shared/eval"},
        ],
        "collector": {"enabled": False},
        "endpoints": [
            {
                "id": name,
                "host": f"{name}.test",
                "port": 7212 + i,
                "ssh_user": "gpu",
                "server_group_id": groups[i],
            }
            for i, name in enumerate(COUNTS)
        ],
    }
    path = home / "inventory.yaml"
    path.write_text(json.dumps(inventory))
    settings = Settings(
        database_url=f"sqlite:///{home / 'ui.db'}",
        inventory_path=path,
        project_root=ROOT,
        bind_port=port,
        rate_limit_per_minute=3000,
    )
    adapter = FakeKeepaliveAdapter()
    collector = FakeCollector(adapter)
    collector.control_dir = home / "fake-ssh"
    app = create_app(settings, collector=collector, keepalive_adapter_resolver=lambda _: adapter)
    public = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"a" * 32
    app.state.host_key_scans = []

    def scan(host, port):
        app.state.host_key_scans.append((host, port))
        return HostKey("ssh-ed25519", base64.b64encode(public).decode())

    app.state.service.host_trust = HostTrust(home / "known_hosts", scan=scan)
    fake = FakeServers(home)
    app.state.job_command_runner = fake.run
    for name in COUNTS:
        app.state.service.ingest_observation(collector.payload(name))
    observed = time.monotonic()
    app.state.requests = []
    app.state.fail_next = set()
    app.state.adapter = adapter
    app.state.collector = collector

    @app.middleware("http")
    async def record(request, call_next):
        nonlocal observed
        path = request.url.path
        if path in ("/api/v2/pulse", "/api/v2/state") and time.monotonic() - observed > 8:
            observed = time.monotonic()
            service = app.state.service
            endpoints = await service.in_domain(service.collector_endpoints)
            await collector.collect_selected(service, endpoints)
        if path in app.state.fail_next:
            app.state.fail_next.remove(path)
            response = JSONResponse({}, status_code=503)
        else:
            response = await call_next(request)
        app.state.requests.append([request.method, path, response.status_code])
        return response

    return app, fake


class UI:
    def __init__(self, proc, driver, out):
        self.proc, self.driver, self.out = proc, driver, out
        self.steps = []

    def run(self, *args):
        assert self.proc.poll() is None, self.proc.returncode
        if args[0] not in ("tree", "windows"):
            self.steps.append(args)
        try:
            return subprocess.check_output(
                [self.driver, str(self.proc.pid), *map(str, args)],
                text=True,
                stderr=subprocess.PIPE,
                timeout=12,
            ).strip()
        except subprocess.CalledProcessError as exc:
            exc.add_note(exc.stderr.strip())
            raise

    def tree(self, path="AXMainWindow"):
        return json.loads(self.run("tree", path))

    def screenshot(self, name, sheet=False):
        windows = [list(map(int, row.split())) for row in self.run("windows").splitlines()]
        main = (
            next(w for w in windows if w[1] == 0)
            if sheet
            else max((w for w in windows if w[1] == 0), key=lambda w: w[4] * w[5])
        )
        target = self.out / f"{name}.png"
        subprocess.run(["screencapture", "-x", "-o", "-l", str(main[0]), str(target)], check=True)
        (self.out / f"{name}.json").write_text(
            json.dumps(self.tree(), ensure_ascii=False, indent=1)
        )

    def find(self, name="", *, role="", path="AXMainWindow", index=0, timeout=4):
        deadline = time.monotonic() + timeout
        while True:
            rows = [
                r
                for r in self.tree(path)
                if (not role or r["role"] == role)
                and (
                    not name
                    or any(
                        r.get(k) == name
                        for k in (
                            "Identifier",
                            "Description",
                            "Title",
                            "Value",
                            "PlaceholderValue",
                            "Help",
                        )
                    )
                )
            ]
            if index < len(rows):
                return rows[index]
            if time.monotonic() >= deadline:
                raise AssertionError(f"Missing {name!r} {role} #{index} in {path}")
            time.sleep(0.8 if timeout > 10 else 0.15)

    def press(self, name="", *, operation="press", **kwargs):
        row = self.find(name, **kwargs)
        assert row.get("Enabled", True), row
        self.steps.append([operation, name, row.get("Description", row.get("Title", ""))])
        self.run(operation, row["path"])
        time.sleep(0.28)

    def field(self, name, value):
        assert name in ("搜索服务器、GPU、项目或任务", "搜索作业或项目")
        row = self.find(name, role="AXTextField")
        self.run("set", row["path"], value)
        time.sleep(0.18)
        assert self.find(name, role="AXTextField").get("Value", "") == value

    def sheet(self):
        return self.find(role="AXSheet")["path"]

    def on_sheet(self, name, role="AXButton"):
        self.press(name, path=self.sheet(), role=role)

    def disclose(self, name):
        self.on_sheet(name, "AXDisclosureTriangle")

    def view_option(self, name, role, desired):
        # The view popover dismisses on loss of focus. Reopen and read the
        # setting before acting so retries never undo a delivered toggle.
        for attempt in range(5):
            if not any(row["role"] == "AXPopover" for row in self.tree()):
                if attempt:
                    time.sleep(attempt)
                self.press("视图")
            try:
                if bool(self.find(name, role=role, timeout=1)["Value"]) != desired:
                    self.press(name, role=role, timeout=1)
                assert bool(self.find(name, role=role, timeout=1)["Value"]) == desired
                return
            except subprocess.CalledProcessError as exc:
                if attempt == 4 or "Stale AX path" not in exc.stderr:
                    raise
            except AssertionError:
                if attempt == 4 or any(row["role"] == "AXPopover" for row in self.tree()):
                    raise

    def confirm(self, name):
        self.press(name, path="AXFocusedWindow", role="AXButton")
        time.sleep(0.3)

    def menu(self, title, item, *, dialog=False):
        # SwiftUI rebuilds the menu on a background refresh. Reopen only
        # when the old element disappeared before AX dispatched the action.
        for attempt in range(3):
            self.press(title)
            try:
                self.press(
                    item, role="AXMenuItem", timeout=1.5, operation="dialog" if dialog else "press"
                )
            except subprocess.CalledProcessError as exc:
                if attempt == 2 or "Stale AX path" not in exc.stderr:
                    raise
            except AssertionError:
                if attempt == 2 or any(r["role"] == "AXMenuItem" for r in self.tree()):
                    raise
            else:
                time.sleep(0.45)
                return

    def alert(self, title, action):
        self.press(title, operation="dialog")
        self.confirm(action)


@contextlib.contextmanager
def session(out):
    assert b"SERVERPILOT_UI_TEST_PORT" in APP.read_bytes(), (
        "Rebuild the root App with the isolated test port first"
    )
    out.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix="serverpilot-ui-") as temp,
        socket.socket() as sock,
        patch("serverpilot.api.sealed_runner", return_value=None),
        patch("serverpilot.plugins.discover_plugins_with_failures", return_value=([PROVIDER], [])),
        patch(
            "serverpilot.plugins.invoke_plugin",
            side_effect=AssertionError("unexpected external plugin invocation"),
        ),
    ):
        home = Path(temp)
        driver = home / "driver"
        subprocess.run(["swiftc", DRIVER, "-o", driver], check=True)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        assert 49152 <= port <= 65535
        app, fake = isolated_app(home, port)
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", lifespan="off", access_log=False)
        )
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        process = None
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if time.monotonic() > deadline:
                    raise AssertionError("isolated broker startup timed out")
                time.sleep(0.05)
            with httpx.Client(
                base_url=f"http://127.0.0.1:{port}",
                trust_env=False,
                headers={"X-ServerPilot-Actor": "claude-code"},
            ) as client:
                jobs = [
                    {
                        "task": f"{TRIAL}{i}",
                        "command": f"echo ui-test-{i}",
                        "gpu_count": 8,
                        "server_group_id": "training",
                        "duration_seconds": 2700,
                    }
                    for i in range(3)
                ]
                response = client.post("/api/v2/jobs", json={"project": "project-a", "jobs": jobs})
                assert response.status_code == 200, response.text
                asyncio.run(app.state.dispatch_jobs())
                assert len(fake.started()) == 1
                env = {
                    **os.environ,
                    "HOME": temp,
                    "CFFIXED_USER_HOME": temp,
                    "SERVERPILOT_UI_TEST_PORT": str(port),
                }
                process = subprocess.Popen([APP], cwd=home, env=env)
                ui = UI(process, driver, out)
                ui.home = home
                time.sleep(1.5)
                ui.find("endpoint-row-train-a")
                ui.run("background")
                try:
                    yield ui, client, app, fake
                except Exception:
                    if process.poll() is None:
                        with contextlib.suppress(Exception):
                            (out / "failure.json").write_text(
                                json.dumps(ui.tree(""), ensure_ascii=False, indent=1)
                            )
                    raise
                finally:
                    (out / "actions.json").write_text(
                        json.dumps(ui.steps, ensure_ascii=False, indent=1)
                    )
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            server.should_exit = True
            thread.join(5)
            app.state.service.shutdown()
            (out / "http.json").write_text(json.dumps(app.state.requests, indent=1))


def resource_pages(ui, client, app, fake):
    no_configuration(ui)
    ui.screenshot("default")
    ui.view_option("GPU 温度", "AXCheckBox", True)
    if any(row["role"] == "AXPopover" for row in ui.tree()):
        ui.press("视图")
        time.sleep(0.35)
    assert not any(row["role"] == "AXPopover" for row in ui.tree())
    for width, height, label in [(1440, 820, "wide"), (900, 640, "narrow")]:
        ui.run("size", width, height)
        time.sleep(0.55)
        for name, tab in [("servers", "服务器"), ("tasks", "任务"), ("settings", "设置")]:
            ui.press(tab, role="AXButton")
            assert ui.find(tab)["Value"] == "当前页面"
            if name == "settings":
                ui.find("当前没有生效中的委托。")
                assert all(path != "/api/v2/mcp-entry" for _, path, _ in app.state.requests)
            no_configuration(ui)
            ui.screenshot(f"{name}-{label}")
            assert ui.tree()[0]["frame"][-2:] == [width, height]
    ui.run("size", 1440, 820)
    ui.press("服务器")
    ui.press("更新资源数据")
    for action, count in [
        ("有空闲", 2),
        ("使用中", 1),
        ("占卡中", 0),
        ("连接异常", 0),
        ("全部", 4),
    ]:
        ui.press(action)
        assert (
            len([r for r in ui.tree() if r.get("Identifier", "").startswith("endpoint-row-")])
            == count
        )
    for label in ["服务器", "任务", "每张卡", "空闲", "GPU", "显存", "CPU", "内存", "温度"]:
        ui.press(f"按{label}排序")
        assert ui.find(f"按{label}排序")["Value"] in ("升序", "降序")
    ui.field("搜索服务器、GPU、项目或任务", "train-b")
    assert ui.find("endpoint-row-train-b") and "endpoint-row-train-a" not in str(ui.tree())
    ui.press("清除搜索")
    ui.field("搜索服务器、GPU、项目或任务", "unlisted")
    ui.press("清除筛选和搜索")
    ui.find("endpoint-row-train-a")
    for label in ["任务", "每张卡", "GPU", "显存", "CPU", "内存", "GPU 温度"]:
        ui.view_option(label, "AXCheckBox", False)
        ui.view_option(label, "AXCheckBox", True)
    for label in ["需要留意", "服务器", "降序", "升序", "不分组", "按服务器组"]:
        ui.view_option(label, "AXRadioButton", True)
    ui.press("批量移除服务器…")
    ui.press("endpoint-bulk-select-all")
    assert ui.find("endpoint-bulk-select-all")["Description"] == "取消全选"
    ui.press("endpoint-bulk-select-all")
    ui.press("endpoint-row-train-b")
    ui.alert("endpoint-bulk-remove-action", "取消")
    ui.press("完成批量移除")
    assert len(client.get("/api/v2/endpoints").json()["data"]) == 4


def no_configuration(ui):
    """The app may search resources, but all directory authorship is via MCP."""
    rows = ui.tree()
    for row in rows:
        if row["role"] in ("AXTextField", "AXTextArea", "AXComboBox"):
            assert any(
                label in str(row) for label in ["搜索服务器、GPU、项目或任务", "搜索作业或项目"]
            ), row
    forbidden = (
        "添加服务器",
        "编辑服务器",
        "新建服务器组",
        "编辑服务器组",
        "搜索服务器或分组",
        "保存设置",
        "编辑分组",
        "endpoint-advanced",
        "Agent MCP",
        "mcpServers",
        "复制入口路径",
        "查看项目委托",
        "ssh -p ",
    )
    assert not any(label in str(rows) for label in forbidden)
    return rows


def compact_detail(ui):
    """A CPU host or pending fingerprint should fit in the short sheet."""
    no_configuration(ui)
    rows = ui.tree(ui.sheet())
    assert 420 <= rows[0]["frame"][3] <= 480, rows[0]
    detail = str(rows)
    assert "占卡" not in detail and "endpoint-keepalive" not in detail
    return detail


def directory_views(ui, client, app, fake):
    """Exercise the default directory, group list and details without any writes."""
    start = len(app.state.requests)
    for width, height, suffix in [(1440, 820, ""), (900, 640, "-narrow")]:
        ui.run("size", width, height)
        time.sleep(0.55)
        ui.press("服务器")
        assert ui.tree()[0]["frame"][2:] == [width, height]
        ui.find("manage-server-groups")
        no_configuration(ui)
        if not suffix:
            ui.press("训练集群", role="AXButton")
            no_configuration(ui)
            ui.screenshot("group")
            assert "endpoint-row-cpu-c" not in str(ui.tree())
            ui.press("服务器")
        ui.press("manage-server-groups")
        ui.find("完成", path=ui.sheet())
        groups = str(no_configuration(ui))
        assert "训练集群" in groups and "评测集群" in groups
        assert not any(
            row.get("Enabled") and "删除服务器组" in str(row) for row in ui.tree(ui.sheet())
        )
        ui.screenshot("groups" + suffix, sheet=True)
        ui.disclose("group-members-training")
        no_configuration(ui)
        members = str(ui.tree(ui.sheet()))
        assert "train-b.test:7213" in members and "cpu-c.test:7215" not in members
        ui.screenshot("group-members" + suffix, sheet=True)
        ui.disclose("group-members-training")
        ui.on_sheet("完成")
        ui.press("endpoint-row-train-b")
        ui.find("move-server-group")
        ui.find("endpoint-delete-action")
        no_configuration(ui)
        closed = str(ui.tree(ui.sheet()))
        assert "服务器详情" in closed and "gpu@train-b.test:7213" in closed
        assert "组默认工作区" not in closed and "申请等待上限" not in closed
        ui.screenshot("detail" + suffix, sheet=True)
        ui.disclose("server-metadata")
        ui.find("组默认工作区", path=ui.sheet())
        no_configuration(ui)
        assert "/shared/train" in str(ui.tree(ui.sheet()))
        ui.screenshot("detail-expanded" + suffix, sheet=True)
        ui.disclose("server-metadata")
        ui.on_sheet("close-server-detail")
        ui.press("服务器 cpu-c.test:7215", role="AXButton")
        ui.find("move-server-group")
        ui.find("CPU 使用率", path=ui.sheet())
        cpu = compact_detail(ui)
        assert "CPU 节点" in cpu and "cpu-c.test:7215" in cpu
        assert "CPU 使用率" in cpu and "内存占用率" in cpu
        assert not any(text in cpu for text in ["GPU 利用率", "显存占用率", "GPU 状态"])
        ui.screenshot("cpu-detail" + suffix, sheet=True)
        ui.on_sheet("close-server-detail")
    ui.run("size", 1440, 820)
    assert all(method == "GET" for method, _, _ in app.state.requests[start:])


def detail(ui, client, app, fake):
    ui.press("服务器")
    ui.press("endpoint-row-train-b")
    for label in ["6h", "24h", "1h"]:
        ui.press(label, role="AXRadioButton")
        assert ui.find(label, role="AXRadioButton")["Value"]
    ui.press("GPU 0")
    ui.press("关闭", index=1)
    ui.menu("占卡目标", "80%")
    time.sleep(0.45)
    assert "80%" in ui.find("占卡目标")["Value"]
    ui.press("开始占卡")
    ui.find("结束占卡")
    assert len(app.state.adapter.active_pids) == 4
    ui.alert("结束占卡", "取消")
    ui.alert("结束占卡", "结束占卡")
    ui.find("开始占卡")
    assert not app.state.adapter.active_pids
    ui.on_sheet("close-server-detail")
    result = asyncio.run(
        mcp(
            ui.home,
            client,
            [
                ("status", {"server": "train-b"}),
                (
                    "server",
                    {
                        "action": "update",
                        "server": "train-b",
                        "ssh_user": "research",
                        "cwd": "/tmp/overridden",
                    },
                ),
                ("server", {"action": "verify", "server": "train-b"}),
            ],
        )
    )
    assert result["observation"]["verified"]
    ui.press("更新资源数据")
    ui.press("endpoint-row-train-b")
    no_configuration(ui)
    header = str(ui.tree(ui.sheet()))
    assert "research@train-b.test:7213" in header
    ui.disclose("server-metadata")
    ui.find("本机路径覆盖", path=ui.sheet())
    assert "/tmp/overridden" in str(ui.tree(ui.sheet()))
    ui.screenshot("detail-saved", sheet=True)
    ui.on_sheet("close-server-detail")


async def mcp(home, client, calls, project="project-a"):
    async with agent((str(client.base_url), home, None, None)) as call:
        for tool, args in calls:
            result = await call(tool, project=project, **args)
    return result


def membership(ui, client, app, fake):
    def cpu():
        return next(e for e in client.get("/api/v2/endpoints").json()["data"] if e["id"] == "cpu-c")

    added = asyncio.run(
        mcp(
            ui.home,
            client,
            [
                (
                    "group",
                    {
                        "action": "create",
                        "group": "CPU tests",
                        "cwd": "/srv/cpu",
                        "description": "处理数据。",
                    },
                ),
                (
                    "server",
                    {"action": "add", "ssh": "ssh -p 5233 gpu@extra.test", "group": "CPU tests"},
                ),
            ],
        )
    )
    assert added["cwd"] == "/srv/cpu"
    ui.press("服务器")
    ui.press("更新资源数据")
    ui.press("endpoint-row-cpu-c")
    no_configuration(ui)
    ui.menu("move-server-group", "CPU tests", dialog=True)
    ui.confirm("取消")
    assert cpu()["server_group_name"] == "评测集群" and cpu()["workspace_path"] == "/shared/eval"
    for target, expected, path in [
        ("CPU tests", "CPU tests", "/srv/cpu"),
        ("未分组", None, "/srv/cpu"),
        ("评测集群", "评测集群", "/shared/eval"),
    ]:
        if not any(r["role"] == "AXSheet" for r in ui.tree()):
            ui.press("endpoint-row-cpu-c")
        ui.menu("move-server-group", target, dialog=True)
        ui.confirm("移动")
        time.sleep(0.45)
        current = cpu()
        assert current["server_group_name"] == expected and current["workspace_path"] == path, (
            current
        )
        no_configuration(ui)
    if any(r["role"] == "AXSheet" for r in ui.tree()):
        ui.on_sheet("close-server-detail")
    ui.press("服务器 extra.test:5233")
    ui.alert("endpoint-delete-action", "取消")
    assert len(client.get("/api/v2/endpoints").json()["data"]) == 5
    ui.alert("endpoint-delete-action", "从 ServerPilot 移除")
    assert len(client.get("/api/v2/endpoints").json()["data"]) == 4
    ui.press("manage-server-groups")
    no_configuration(ui)
    ui.alert("删除服务器组 CPU tests", "取消")
    ui.alert("删除服务器组 CPU tests", "删除服务器组")
    ui.on_sheet("完成")


def directory(ui, client, app, fake):
    """Agent registers and renames, a person checks trust and removes hosts."""
    guide = "This guidance stays in MCP only."
    ssh = "ssh -p 7212 gpu@trust.test"

    async def register():
        async with agent((str(client.base_url), ui.home, None, None)) as call:
            group = await call(
                "group",
                action="create",
                group="Lab",
                cwd="/srv/lab",
                description="训练用途。",
                guide={"data": guide},
            )
            assert group["description"] == "训练用途。"
            changed = await call("group", action="update", group="Lab", description="用于评测。")
            assert changed["description"] == "用于评测。"
            await call("group", action="rename", group="Lab", new_name="Lab renamed")
            first = await call("server", action="add", ssh=ssh, group="Lab renamed")
            assert (
                first["registered"]
                and not first["observation"]["verified"]
                and first["next"]["human"]
            )
            duplicate = await call("server", action="add", ssh=ssh, group="Lab renamed")
            assert not duplicate["changed"] and duplicate["server"] == first["server"]
            return first["server"], first["host_key"]["fingerprint"]

    server_id, fingerprint = asyncio.run(register())
    ui.press("服务器")
    ui.press("更新资源数据")
    ui.press("manage-server-groups")
    no_configuration(ui)
    group_list = str(ui.tree(ui.sheet()))
    assert "Lab renamed" in group_list and "用于评测。" in group_list and guide not in group_list
    ui.screenshot("managed-groups", sheet=True)
    ui.on_sheet("完成")
    opened = len(app.state.requests)
    scans = list(app.state.host_key_scans)
    assert scans and scans[-1] == ("trust.test", 7212)
    for width, height, suffix in [(900, 640, "-narrow"), (1440, 820, "")]:
        ui.run("size", width, height)
        time.sleep(0.45)
        assert ui.tree()[0]["frame"][2:] == [width, height]
        ui.press("服务器 trust.test:7212")
        ui.find("核对并信任…")
        challenge = compact_detail(ui)
        assert (
            "trust.test:7212" in challenge and fingerprint in challenge and "7,212" not in challenge
        )
        ui.screenshot("fingerprint" + suffix, sheet=True)
        if suffix:
            ui.alert("核对并信任…", "返回")
            ui.on_sheet("close-server-detail")
    reads = app.state.requests[opened:]
    assert ["GET", f"/api/v2/endpoints/{server_id}/host-key", 200] in reads
    assert all(method == "GET" for method, _, _ in reads)
    assert app.state.host_key_scans == scans
    assert not app.state.service.host_trust.path.exists()
    ui.alert("核对并信任…", "信任并复查")
    assert sum(path.endswith("/trust") for _, path, _ in app.state.requests[opened:]) == 1
    assert "[trust.test]:7212" in app.state.service.host_trust.path.read_text()
    ui.on_sheet("close-server-detail")
    detail = asyncio.run(
        mcp(
            ui.home,
            client,
            [
                ("status", {"group": "Lab renamed"}),
                (
                    "server",
                    {"action": "add", "group": "Lab renamed", "ssh": "ssh -p 7213 gpu@trust.test"},
                ),
                ("status", {"server": "trust.test:7212"}),
            ],
        )
    )
    assert "/srv/lab" in str(detail) and guide in str(detail)
    ui.press("更新资源数据")
    ui.press("服务器 trust.test:7213")
    ui.disclose("server-metadata")
    no_configuration(ui)
    sheet = str(ui.tree(ui.sheet()))
    assert "用于评测。" in sheet and guide not in sheet
    ui.on_sheet("close-server-detail")
    ui.field("搜索服务器、GPU、项目或任务", "trust.test")
    ui.press("视图")
    ui.press("批量移除服务器…")
    ui.press("endpoint-bulk-select-all")
    ui.alert("endpoint-bulk-remove-action", "移除 2 台")
    assert len(client.get("/api/v2/endpoints").json()["data"]) == 4
    if "完成批量移除" in str(ui.tree()):
        ui.press("完成批量移除")
    ui.press("manage-server-groups")
    ui.alert("删除服务器组 Lab renamed", "删除服务器组")
    ui.on_sheet("完成")
    assert not any(row.get("Description") == "Lab renamed" for row in ui.tree())


def settings(ui, client, app, fake):
    """An external agent updates the grant while a person reviews it in place."""
    endpoint = "/api/v2/projects"
    stale = "其他窗口已更改委托，请重新读取后核对。"

    def policy():
        return client.get(endpoint, params={"project": "ui-demo"}).json()["projects"][0]

    def inline():
        rows = no_configuration(ui)
        assert "项目委托" in str(rows) and "复制" not in str(rows)
        assert not any(
            row["role"] in ("AXSheet", "AXTextField", "AXCheckBox", "AXPopUpButton") for row in rows
        )
        assert all(path != "/api/v2/mcp-entry" for _, path, _ in app.state.requests)
        return str(rows)

    def set_limit(revision, count):
        asyncio.run(
            mcp(
                ui.home,
                client,
                [
                    ("status", {}),
                    (
                        "project",
                        {
                            "action": "set",
                            "revision": revision,
                            "max_gpus": count,
                            "allow_queue": True,
                            "groups": ["训练集群"],
                        },
                    ),
                ],
                project="ui-demo",
            )
        )

    ui.press("服务器")
    set_limit(0, 1)
    app.state.fail_next.add(endpoint)
    ui.press("设置", role="AXButton")
    ui.find("重新读取")
    assert ["GET", endpoint, 503] in app.state.requests
    assert "无法读取最新委托" in inline()
    ui.screenshot("settings-failure")
    ui.press("重新读取")
    ui.find("撤销委托…")
    assert "0 / 1 张卡" in inline()

    # No refresh click: the new revision must appear while Settings stays open.
    updated = len(app.state.requests)
    set_limit(policy()["revision"], 2)
    # A covered app refreshes at most once a minute, on the next periodic tick.
    ui.find("0 / 2 张卡", timeout=85)
    assert ["GET", endpoint, 200] in app.state.requests[updated:]
    for width, height, label in [(1440, 820, "wide"), (900, 640, "narrow")]:
        ui.run("size", width, height)
        time.sleep(0.45)
        assert ui.tree()[0]["frame"][-2:] == [width, height]
        page = inline()
        assert all(
            value in page for value in ["ui-demo", "0 / 2 张卡", "训练集群 · 允许托管 · 长期有效"]
        )
        ui.screenshot(f"project-{label}")

    prior = policy()
    start = len(app.state.requests)
    ui.alert("撤销委托…", "返回")
    assert all(
        method == "GET" for method, path, _ in app.state.requests[start:] if path == endpoint
    )
    assert policy()["revision"] == prior["revision"]
    ui.press("撤销委托…", operation="dialog")
    ui.find("撤销委托", role="AXButton", path="AXFocusedWindow")
    set_limit(prior["revision"], 3)
    ui.confirm("撤销委托")
    assert ["POST", endpoint, 409] in app.state.requests
    ui.find(stale)
    assert policy()["max_gpus"] == 3 and "重新读取" in inline()
    ui.screenshot("project-conflict")
    ui.press("重新读取")
    ui.find("0 / 3 张卡")
    assert stale not in inline()
    ui.alert("撤销委托…", "撤销委托")
    ui.find("已撤销委托")
    assert policy()["state"] == "cleared"
    assert "撤销委托…" not in inline()
    ui.screenshot("project-revoked")

    ui.run("size", 1440, 820)
    for seconds in [5, 30, 10]:
        ui.press(f"{seconds} 秒")
        assert (
            client.get("/api/v2/settings/collector").json()["data"]["interval_seconds"] == seconds
        )
    assert "服务地址" not in inline()
    ui.press("service-details", role="AXDisclosureTriangle")
    assert "服务地址" in inline()
    ui.press("service-details", role="AXDisclosureTriangle")
    assert "服务地址" not in inline()
    ui.press("任务")
    tasks = str(no_configuration(ui))
    assert not any(
        text in tasks for text in [stale, "无法读取最新委托", "数据采集间隔已设为", "已撤销委托"]
    )
    # Leaving the failed panel directly must not carry the error to other pages.
    app.state.fail_next.add(endpoint)
    ui.press("设置", role="AXButton")
    ui.find("重新读取")
    assert "无法读取最新委托" in inline()
    ui.press("任务")
    assert "无法读取最新委托" not in str(no_configuration(ui))
    ui.press("设置", role="AXButton")
    ui.find("当前没有生效中的委托。")
    assert stale not in inline()
    ui.press("任务")


def jobs(ui, client, app, fake):
    def dispatch():
        asyncio.run(app.state.dispatch_jobs())
        asyncio.run(app.state.dispatch_jobs())
        ui.press("更新资源数据")

    ui.press("任务")
    ui.press(f"job-detail-{TRIAL}0")
    detail = ui.tree()
    assert any(r.get("Value") == TRIAL + "0" and r["role"] == "AXStaticText" for r in detail)
    assert any(
        text in str(detail)
        for text in ["可离线继续", "请保持这台 Mac 在线", "暂时无法确认能否离线"]
    )
    assert "echo ui-test-" not in str(detail) and "serverpilot-logs" not in str(detail)
    ui.screenshot("job-detail")
    ui.press(f"job-detail-{TRIAL}0")
    ui.alert(f"job-control-{TRIAL}1", "返回")
    ui.alert(f"job-control-{TRIAL}1", "取消排队")
    dispatch()
    assert not fake.host("train-a").signals
    # A remote launch crosses the operator's cancellation. Neither the
    # original request nor a network retry may terminate the new process.
    fake.exit("ui-test-0", 0)
    fake.tick("train-a")
    assert fake.started("ui-test-2")
    ui.alert(f"job-control-{TRIAL}2", "取消排队")
    fake.away.add("train-a")
    dispatch()
    assert not fake.host("train-a").signals
    fake.away.clear()
    dispatch()
    current = client.get("/api/v2/jobs").json()["jobs"]
    changed = next(job for job in current if job["task"] == TRIAL + "2")
    assert changed["state"] == "running" and changed["control_result"] == "job_changed"
    assert not fake.host("train-a").signals
    ui.alert(f"job-control-{TRIAL}2", "停止作业")
    dispatch()
    assert fake.host("train-a").signals == [(fake.started("ui-test-2")[0]["pid"], "TERM")]
    (ui.out / "signals.json").write_text(json.dumps(fake.host("train-a").signals))


def history(ui, client, app, fake):
    ui.press("服务器")
    rows = [
        {"task": f"history-{i}", "command": f"echo history-{i}", "server_group_id": "eval"}
        for i in range(16)
    ]
    response = client.post("/api/v2/jobs", json={"project": "project-a", "jobs": rows})
    assert response.status_code == 200, response.text
    for row in response.json()["jobs"]:
        ref = {key: row[key] for key in ("task", "job_id", "attempt", "version")}
        result = client.post(
            "/api/v2/jobs/cancel", json={**ref, "project": "project-a", "action": "cancel_waiting"}
        )
        assert result.is_success, result.text
    app.state.fail_next.add("/api/v2/jobs/history")
    ui.press("任务")
    ui.press("重试")
    assert ["GET", "/api/v2/jobs/history", 503] in app.state.requests
    ui.press("下一页")
    ui.find("第 2 页，共 2 页")
    ui.press("上一页")
    ui.find("第 1 页，共 2 页")
    for label in ["失败", "已完成", "其他", "全部"]:
        ui.press(label, role="AXButton")
    ui.field("搜索作业或项目", "history-15")
    time.sleep(0.6)
    ui.press("已折叠", role="AXButton")
    ui.find("已展开", role="AXButton")
    assert "echo history-" not in str(ui.tree()) and "serverpilot-logs" not in str(ui.tree())
    ui.press("已展开", role="AXButton")
    ui.press("清除搜索")


def interactive(ui, client, app, fake):
    result = asyncio.run(
        mcp(
            ui.home,
            client,
            [("allocate", {"task": "human-return", "group": "评测集群", "gpu_count": 1})],
        )
    )
    ui.press("更新资源数据")
    ui.press("任务")
    ui.alert("归还", "取消")
    ui.alert("归还", "归还")
    detail = asyncio.run(mcp(ui.home, client, [("status", {"run": result["run"]})]))
    assert detail["ended"], detail


def provider(ui, client, app, fake):
    """A simulated cluster implements only the sealed plugin operations."""
    connections, released = [], []

    def connect(plugin, *, enabled):
        assert plugin == PROVIDER.plugin_id
        connections.append(enabled)
        return {
            "state": "connected" if enabled else "disconnected",
            "error_code": None,
            "message": "ok",
        }

    def allocate(plugin, **kw):
        assert plugin == PROVIDER.plugin_id
        fact = allocation_fact(kw["request_id"])
        app.state.collector.allocations.append(fact)
        return fact

    def release(plugin, *, allocation_ref):
        assert plugin == PROVIDER.plugin_id
        released.append(allocation_ref)
        app.state.collector.allocations.clear()
        return {"state": "released"}

    with (
        patch("serverpilot.plugins.set_plugin_connection", side_effect=connect),
        patch("serverpilot.plugins.apply_plugin", side_effect=allocate),
        patch("serverpilot.plugins.release_plugin", side_effect=release),
    ):
        ui.press("服务器")
        asyncio.run(
            mcp(
                ui.home,
                client,
                [
                    (
                        "server",
                        {
                            "action": "add",
                            "ssh": "ssh -p 7220 gpu@provider.test",
                            "cwd": "/work",
                            "profile": PROVIDER.plugin_id,
                        },
                    )
                ],
            )
        )
        ui.press("更新资源数据")
        ui.menu("provider.test:7220 连接管理", "连接并自动维持")
        assert connections == [True]
        result = asyncio.run(
            mcp(
                ui.home,
                client,
                [
                    ("status", {"server": "provider.test:7220"}),
                    (
                        "allocate",
                        {
                            "server": "provider.test:7220",
                            "task": "provider-return",
                            "gpu_count": 2,
                            "duration_seconds": 14400,
                        },
                    ),
                ],
            )
        )
        entry = result["servers"][0]["entry"]
        assert entry["kind"] == "allocation" and entry["argv"] == ["provider-enter", "901"]
        assert entry["host"] == "login.example" and entry["workspace_path"] == "/work"
        assert entry["instructions"] == "Enter the existing allocation."
        ui.press("更新资源数据")
        ui.press("scheduler-node-node07")
        ui.find("归还分配", path=ui.sheet())
        hidden = [
            "provider-enter",
            "login.example",
            "/work",
            entry["instructions"],
            "复制",
            "GPU-a",
        ]

        def check_allocation(label):
            no_configuration(ui)
            allocation = str(ui.tree(ui.sheet()))
            assert "provider-return" in allocation and "node07 · GPU 4、7" in allocation
            assert "到期" in allocation and "计算进程" not in allocation
            assert not any(value in allocation for value in hidden)
            ui.screenshot(label, sheet=True)
            ui.disclose("allocation-gpu-usage")
            expanded = str(ui.tree(ui.sheet()))
            assert "node07 · GPU 7" in expanded and "计算进程 0" in expanded
            assert not any(value in expanded for value in hidden)
            ui.screenshot(label + "-usage", sheet=True)
            ui.disclose("allocation-gpu-usage")

        check_allocation("provider")
        ui.on_sheet("查看服务器详情", "AXLink")
        ui.find("close-server-detail")
        check_allocation("provider-detail")
        ui.on_sheet("close-server-detail")
        ui.press("scheduler-node-node07")
        ui.alert("归还分配", "取消")
        assert not released
        ui.alert("归还分配", "归还")
        assert released == ["901"]
        ui.on_sheet("完成")
        ui.menu("provider.test:7220 连接管理", "停止维持并断开连接")
        assert connections == [True, False]


def menu(ui, client, app, fake):
    ui.run("press", "AXMainWindow.AXCloseButton")
    time.sleep(0.35)
    assert not any(line.split()[1] == "0" for line in ui.run("windows").splitlines())
    ui.press("ServerPilot", path="AXExtrasMenuBar")
    ui.press("打开 ServerPilot", path="")
    ui.find("服务器")
    ui.press("服务器")
    no_configuration(ui)
    ui.press("manage-server-groups")
    ui.on_sheet("完成")
    assert not any(row["role"] == "AXSheet" for row in ui.tree())

    ui.press("ServerPilot", path="AXExtrasMenuBar")
    ui.press("退出 ServerPilot", role="AXButton", path="", operation="quit")
    assert ui.proc.wait(timeout=4) == 0


if __name__ == "__main__":
    logging.disable(logging.INFO)
    gates = [
        resource_pages,
        directory_views,
        detail,
        membership,
        directory,
        settings,
        jobs,
        history,
        interactive,
        provider,
        menu,
    ]
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--only", nargs="+", choices=[gate.__name__ for gate in gates])
    args = parser.parse_args()
    with (APP.parents[1] / "Info.plist").open("rb") as source:
        app_build = plistlib.load(source)["ServerPilotBuildID"]
    report = {"build": app_build, "passed": [], "skipped": [], "failed": []}
    with session(args.output) as ctx:
        for gate in gates:
            if args.only and gate.__name__ not in args.only:
                report["skipped"].append(gate.__name__)
                continue
            print("Running", gate.__name__, flush=True)
            try:
                gate(*ctx)
            except Exception:
                report["failed"].append(gate.__name__)
                raise
            else:
                report["passed"].append(gate.__name__)
                print("PASS", gate.__name__, flush=True)
            finally:
                (args.output / "results.json").write_text(json.dumps(report, indent=2))
