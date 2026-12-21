"""Returning a task in the App ends its processes, and only provably its own."""

from __future__ import annotations

import ast
import asyncio
import json
import shlex
import signal
import subprocess
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from serverpilot.adapters import RawSSHResult
from serverpilot.config import EndpointConfig
from serverpilot.process_stop import _SECTION, Card, StopPlan, StopTarget, stop_processes

STARTED = datetime(2026, 11, 10, 1, 2, 3, tzinfo=UTC)
LATER = datetime(2026, 11, 10, 5, 6, 7, tzinfo=UTC)
ENDPOINT = EndpointConfig(id="server-a", host="gpu.example", ssh_user="alice", port=22, workspace_path="/srv/work")


class FakeServer:
    """Run the actual stop program against a fake /proc, ps and pidfd table."""

    def __init__(self, processes: dict[int, dict], *, boot: str = "boot-1", login_uid: int = 1000) -> None:
        self.processes = processes
        self.boot = boot
        self.login_uid = login_uid
        self.signals: list[tuple[str, list[int]]] = []
        self.fail = False
        self.unsupported = False
        self.delays: list[float] = []
        self.pinned: dict[int, tuple[int, dict]] = {}
        self.before_open = lambda: None
        self.before_signal = lambda: None
        self.after_term = lambda: None
        #: The container's own processes with a GPU open, by their local PIDs.
        self.container: dict[int, dict] = {}

    async def run(self, endpoint: EndpointConfig, command: str) -> RawSSHResult:
        if self.fail:
            return RawSSHResult(returncode=255, stdout="", stderr="ssh: connect to host gpu.example: timed out")
        if _SECTION in command:
            rows = "".join(
                f"{pid} {item['uid']} {item['ticks']} {item['elapsed']} {item['cvd']}|{item['order']}|{item['comm']}\n"
                for pid, item in self.container.items() if item.get("alive", True)
            )
            stdout = f"{self.boot}\n{self.login_uid}\n{_SECTION}\n{rows}"
            return RawSSHResult(returncode=0, stdout=stdout, stderr="")
        python, isolated, no_site, flag, script, payload = shlex.split(command)
        assert (python, isolated, no_site, flag) == ("python3", "-I", "-S", "-c")
        ast.parse(script, feature_version=(3, 6))
        definitions, _ = script.rsplit("\n", 1)
        env = {}
        exec(definitions, env)
        env.update(
            os=SimpleNamespace(
                pidfd_open=self.open_pid, geteuid=lambda: self.login_uid,
                environ={}, readlink=lambda fd: "/dev/nvidia0",
            ),
            signal=SimpleNamespace(pidfd_send_signal=self.send, SIGTERM=signal.SIGTERM, SIGKILL=signal.SIGKILL),
            subprocess=SimpleNamespace(check_output=self.ps, CalledProcessError=subprocess.CalledProcessError),
            time=SimpleNamespace(sleep=self.sleep, strptime=time.strptime),
            select=SimpleNamespace(poll=lambda: FakePoll(self.pinned), POLLIN=1),
            Path=self.path,
        )
        self.before_open()
        result = env["stop"](*json.loads(payload))
        return RawSSHResult(returncode=0, stdout=json.dumps(result), stderr="")

    def path(self, path: str) -> SimpleNamespace:
        if path == "/proc/sys/kernel/random/boot_id":
            return SimpleNamespace(read_text=lambda: self.boot)
        pid = int(path.split("/")[2])
        if path.endswith("/fd"):
            return SimpleNamespace(iterdir=lambda: [] if self.container[pid].get("detached") else [1])
        stat = f"{pid} (some name) " + "0 " * 19 + str(self.container[pid]["ticks"])
        return SimpleNamespace(read_bytes=lambda: stat.encode())

    def ps(self, command: list[str], *, env: dict) -> bytes:
        assert env == {"TZ": "UTC", "LC_ALL": "C"}
        pid = int(command[-1])
        item = self.processes.get(pid) or self.container[pid]
        return f"{item['uid']} {item.get('started', STARTED):%a %b %d %H:%M:%S %Y}".encode()

    def open_pid(self, pid: int) -> int:
        if self.unsupported:
            raise NotImplementedError
        item = self.processes.get(pid) or self.container.get(pid)
        if not item or not item["alive"]:
            raise ProcessLookupError
        fd = 100 + len(self.pinned)
        self.pinned[fd] = (pid, item)
        return fd

    def send(self, fd: int, sig: int) -> None:
        self.before_signal()
        pid, item = self.pinned[fd]
        if not item["alive"]:
            raise ProcessLookupError
        name = "TERM" if sig == signal.SIGTERM else "KILL"
        if not self.signals or self.signals[-1][0] != name:
            self.signals.append((name, []))
        self.signals[-1][1].append(pid)
        if sig == signal.SIGKILL or not item["ignores_term"]:
            item["alive"] = False

    def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)
        if seconds == 10:
            self.after_term()


class FakePoll:
    def __init__(self, pinned: dict[int, tuple[int, dict]]):
        self.pinned = pinned
        self.fds = set()

    def register(self, fd: int, event: int) -> None:
        self.fds.add(fd)

    def poll(self, timeout: int) -> list[tuple[int, int]]:
        return [(fd, 1) for fd in self.fds if not self.pinned[fd][1]["alive"]]


def process(*, uid: int = 1000, started: datetime = STARTED, ignores_term: bool = False) -> dict:
    return {"uid": uid, "user": "alice", "started": started, "comm": "python", "alive": True,
            "ignores_term": ignores_term}


def target(pid: int, *, boot: str = "boot-1") -> StopTarget:
    return StopTarget(pid=pid, boot_id=boot, started_at=STARTED, executable="python")


def stop(server: FakeServer, targets: list[StopTarget], **plan) -> dict[int, tuple[str, str | None]]:
    outcomes = asyncio.run(stop_processes(ENDPOINT, StopPlan(seen=targets, **plan), run=server.run))
    return {item["pid"]: (item["result"], item["detail"]) for item in outcomes}


def worker(cvd: str, *, order: str = "PCI_BUS_ID", uid: int = 1000, elapsed: int = 600,
           ignores_term: bool = False) -> dict:
    return {"uid": uid, "ticks": 4_330_117_992, "elapsed": elapsed, "cvd": cvd, "order": order,
            "comm": "python", "alive": True, "ignores_term": ignores_term}


# The driver's PIDs for this task's two cards, which the container cannot see.
UNSEEN = [(3_467_697, "[Not Found]"), (3_458_764, "[Not Found]")]
CARDS = [Card(0, "GPU-aaaa-0"), Card(1, "GPU-bbbb-1")]


def test_only_the_observed_process_owned_by_the_login_account_is_signalled() -> None:
    server = FakeServer({
        11: process(),
        12: process(started=LATER),
        13: process(uid=0),
    })

    outcomes = stop(server, [target(11), target(12), target(13), target(14)])

    assert outcomes[11] == ("stopped", None)
    assert outcomes[12] == ("skipped", "这个 PID 已属于另一个进程")
    assert outcomes[13] == ("skipped", "不属于 ServerPilot 登录的账号")
    assert outcomes[14] == ("already_gone", None)
    assert server.signals == [("TERM", [11])]
    assert server.processes[12]["alive"] and server.processes[13]["alive"]


def test_what_ignores_sigterm_gets_sigkill_after_the_grace_period() -> None:
    server = FakeServer({21: process(ignores_term=True), 22: process()})

    outcomes = stop(server, [target(21), target(22)])

    assert outcomes == {21: ("killed", None), 22: ("stopped", None)}
    assert server.signals == [("TERM", [21, 22]), ("KILL", [21])]
    assert server.delays == [10, 1]


def test_a_rebooted_server_has_none_of_the_observed_processes() -> None:
    server = FakeServer({31: process()}, boot="boot-2")

    assert stop(server, [target(31)]) == {31: ("skipped", "服务器重启过，这个 PID 已不是原来的进程")}
    assert server.signals == []


def test_a_server_that_does_not_answer_is_reported_not_guessed() -> None:
    server = FakeServer({41: process()})
    server.fail = True

    result, detail = stop(server, [target(41)])[41]

    assert result == "failed"
    assert "ssh: connect to host" in (detail or "")
    assert server.signals == []


def test_a_container_task_is_found_by_its_cards_and_nothing_else_is_touched() -> None:
    server = FakeServer({})
    server.container = {
        101: worker("0"),
        102: worker("GPU-bbbb"),
        103: worker("2"),                   # another task's card
        104: worker(""),                     # nobody can say whose
        105: worker("1", order=""),          # an index without the PCI order
        106: worker("0", elapsed=90_000),    # older than the task
        107: worker("0", uid=0),             # another account
    }

    outcomes = stop(server, [], unseen=UNSEEN, cards=CARDS, task_age_seconds=3_600)

    assert outcomes[101] == ("stopped", "容器内进程，CUDA_VISIBLE_DEVICES=0")
    assert outcomes[102] == ("stopped", "容器内进程，CUDA_VISIBLE_DEVICES=GPU-bbbb")
    assert outcomes[104][0] == outcomes[105][0] == outcomes[106][0] == "skipped"
    assert 103 not in outcomes and 107 not in outcomes
    assert server.signals == [("TERM", [101, 102])]
    assert all(server.container[pid]["alive"] for pid in (103, 104, 105, 106, 107))


def test_an_unseen_process_is_never_reported_gone() -> None:
    server = FakeServer({})
    server.container = {103: worker("2")}

    outcomes = stop(server, [], unseen=UNSEEN, cards=CARDS, task_age_seconds=3_600)

    assert {pid: result for pid, (result, _detail) in outcomes.items()} == {
        3_467_697: "skipped", 3_458_764: "skipped",
    }
    assert "看不到这个 PID" in (outcomes[3_467_697][1] or "")
    assert server.signals == []


def test_a_container_process_that_ignores_sigterm_gets_sigkill() -> None:
    server = FakeServer({})
    server.container = {201: worker("0", ignores_term=True), 202: worker("1")}

    outcomes = stop(server, [], unseen=UNSEEN, cards=CARDS, task_age_seconds=3_600)

    assert outcomes[201][0] == "killed" and outcomes[202][0] == "stopped"
    assert server.signals == [("TERM", [201, 202]), ("KILL", [201])]


def test_same_pid_reused_between_identity_check_and_term_is_never_signalled() -> None:
    server = FakeServer({51: process()})

    def replace() -> None:
        server.processes[51]["alive"] = False
        server.processes[51] = process(started=LATER)

    server.before_signal = replace
    assert stop(server, [target(51)]) == {51: ("already_gone", None)}
    assert server.signals == []
    assert server.processes[51]["alive"]


def test_same_second_pid_reuse_during_grace_does_not_redirect_kill() -> None:
    server = FakeServer({52: process(ignores_term=True)})

    def replace() -> None:
        server.processes[52]["alive"] = False
        server.processes[52] = process()

    server.after_term = replace
    assert stop(server, [target(52)]) == {52: ("stopped", None)}
    assert server.signals == [("TERM", [52])]
    assert server.processes[52]["alive"]


def test_changed_owner_during_grace_prevents_escalation() -> None:
    server = FakeServer({53: process(ignores_term=True)})
    server.after_term = lambda: server.processes[53].update(uid=0)
    assert stop(server, [target(53)])[53][0] == "skipped"
    assert server.signals == [("TERM", [53])]


def test_pidfd_unavailable_never_falls_back_to_a_numeric_signal() -> None:
    server = FakeServer({54: process()})
    server.unsupported = True
    result, detail = stop(server, [target(54)])[54]
    assert result == "failed" and "pidfd" in detail
    assert server.signals == []


@pytest.mark.parametrize("reboot", [True, False])
def test_container_reboot_or_pid_reuse_after_discovery_never_sends_term(reboot: bool) -> None:
    server = FakeServer({})
    server.container = {301: worker("0")}
    if reboot:
        server.before_open = lambda: setattr(server, "boot", "new")
    else:
        server.before_open = lambda: server.container[301].update(ticks=123)
    results = stop(server, [], unseen=UNSEEN, cards=CARDS, task_age_seconds=3_600)
    assert results[301][0] == "skipped"
    assert server.signals == []
    assert server.container[301]["alive"]


def test_container_process_that_closes_the_gpu_during_grace_is_not_killed() -> None:
    server = FakeServer({})
    server.container = {302: worker("1", ignores_term=True)}
    server.after_term = lambda: server.container[302].update(detached=True)
    results = stop(server, [], unseen=UNSEEN, cards=CARDS, task_age_seconds=3_600)
    assert results[302] == ("skipped", "容器内进程已不再使用显卡")
    assert server.signals == [("TERM", [302])]
