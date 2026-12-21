"""Stopping a returned task's processes on one server, and nothing else.

A person who returns a task in the App is ending its work, not only asking the
ledger to forget it: returning used to leave the job running, and the cards
then read as held by a foreign process. This is the one place ServerPilot sends
a signal to a process it did not start, so it stays narrow on purpose.

A process the collector could name (``ps`` saw its PID) is stopped by that PID,
and only while it is still that process: the server has not rebooted, the PID
still has the start time it was observed with (a reused PID is somebody
else's), and it belongs to the account ServerPilot logs in as, compared by uid
because ``ps`` truncates long user names.

A process the collector could not name is the usual case on a container: the
driver reports the host's PID, which the container's ``ps`` cannot see, so that
PID cannot be signalled from here. The container's own processes are found
instead, and one is stopped only when all of this holds:

* it is the login account's and has a GPU device open;
* its ``CUDA_VISIBLE_DEVICES`` names only this task's cards, by UUID or, under
  ``CUDA_DEVICE_ORDER=PCI_BUS_ID``, by the index nvidia-smi prints, which is
  the environment gpu_apply hands an agent (a process can open every card's
  device file, so the device files alone cannot say whose it is);
* it has not been running longer than the task has existed.

One remote call opens a Linux pidfd before checking the process identity and
uses that handle for both signals. A recycled PID cannot redirect either. SIGTERM
first, so the program can save and exit, and SIGKILL only for what is still
there ``TERM_GRACE_SECONDS`` later. Every target is answered by name, and a
process that could not be found is never reported as gone. Agents never reach
this: they return their own tasks when the work has already ended.
"""

from __future__ import annotations

import inspect
import json
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from serverpilot.adapters import RawSSHResult, run_sealed_ssh
from serverpilot.config import SSH_BUDGETS, EndpointConfig

TERM_GRACE_SECONDS = 10
#: How much longer than the task a container process may seem to have run:
#: the two clocks behind that comparison are a second apart at worst, and an
#: agent starts its job after the claim returns.
START_SLACK_SECONDS = 120
_SECTION = "__SERVERPILOT_STOP__"

Runner = Callable[[EndpointConfig, str], Awaitable[RawSSHResult]]


@dataclass(frozen=True)
class StopTarget:
    """A process the collector could name, by the PID ``ps`` saw."""

    pid: int
    boot_id: str
    started_at: datetime
    executable: str


@dataclass(frozen=True)
class Card:
    index: int
    uuid: str


@dataclass(frozen=True)
class StopPlan:
    """Everything to stop on one server for one task."""

    seen: list[StopTarget] = field(default_factory=list)
    #: Driver PIDs the collector could not name, and what nvidia-smi called them.
    unseen: list[tuple[int, str]] = field(default_factory=list)
    #: The task's cards on this server, for finding unseen work by its devices.
    cards: list[Card] = field(default_factory=list)
    #: How long ago the task was issued, measured on this machine.
    task_age_seconds: float = 0.0


class ProcessStopError(RuntimeError):
    pass


@dataclass(frozen=True)
class _GpuProcess:
    """A process of the server's own namespace with a GPU device open."""

    pid: int
    uid: int
    #: Kernel start time in clock ticks since boot: the same process while it
    #: matches, whatever its PID is reused for later.
    start_ticks: int
    elapsed_seconds: int
    visible_devices: str
    device_order: str
    comm: str


def sealed_runner(control_dir: Path) -> Runner:
    async def run(endpoint: EndpointConfig, command: str) -> RawSSHResult:
        return await run_sealed_ssh(
            endpoint,
            remote_command=command,
            control_dir=control_dir,
            deadline_seconds=SSH_BUDGETS.probe_deadline_seconds,
            what="process stop",
        )

    return run


# One line per process with a GPU device open: pid, uid, start ticks, elapsed
# seconds, then CUDA_VISIBLE_DEVICES|CUDA_DEVICE_ORDER|comm.  Fixed text: nothing
# from the task reaches it.
_GPU_PROCESSES_COMMAND = (
    "cat /proc/sys/kernel/random/boot_id; id -u; "
    f"printf '%s\\n' {_SECTION}; "
    "for d in /proc/[0-9]*; do "
    "ls -l \"$d/fd\" 2>/dev/null | grep -q '/dev/nvidia[0-9]' || continue; "
    "p=${d#/proc/}; "
    "env_of() { tr '\\0' '\\n' < \"$d/environ\" 2>/dev/null | sed -n \"s/^$1=//p\" | head -1; }; "
    "printf '%s %s %s %s %s|%s|%s\\n' \"$p\" \"$(stat -c %u \"$d\" 2>/dev/null)\" "
    "\"$(sed 's/^.*) //' \"$d/stat\" 2>/dev/null | cut -d' ' -f20)\" "
    "\"$(ps -o etimes= -p \"$p\" 2>/dev/null | tr -d ' ')\" "
    "\"$(env_of CUDA_VISIBLE_DEVICES)\" \"$(env_of CUDA_DEVICE_ORDER)\" \"$(cat \"$d/comm\" 2>/dev/null)\"; "
    "done; true"
)


def _parse_gpu_processes(stdout: str) -> tuple[str, int, list[_GpuProcess]]:
    parts = stdout.split(f"{_SECTION}\n")
    if len(parts) != 2:
        raise ProcessStopError("服务器没有按预期回答显卡进程查询")
    try:
        boot, uid = parts[0].split()
        login_uid = int(uid)
    except ValueError as exc:
        raise ProcessStopError("服务器没有回答登录账号的 uid") from exc
    found: list[_GpuProcess] = []
    for line in parts[1].splitlines():
        head, _, tail = line.partition("|")
        fields = head.split(" ")
        if len(fields) != 5 or not all(field.isdigit() for field in fields[:4]):
            continue
        order, _, comm = tail.partition("|")
        found.append(_GpuProcess(
            pid=int(fields[0]), uid=int(fields[1]), start_ticks=int(fields[2]),
            elapsed_seconds=int(fields[3]), visible_devices=fields[4], device_order=order, comm=comm,
        ))
    return boot, login_uid, found


def _whose(process: _GpuProcess, cards: list[Card]) -> tuple[str, str | None]:
    """("ours", None) when the process may use only this task's cards;
    ("other", None) when it names a card of somebody else's; ("unknown", why)
    when its environment cannot say."""

    names = [name.strip() for name in process.visible_devices.split(",") if name.strip()]
    if not names:
        return "unknown", "没有设置 CUDA_VISIBLE_DEVICES，看不出它属于哪个任务"
    indexes = {str(card.index) for card in cards}
    for name in names:
        if name.isdigit():
            if process.device_order != "PCI_BUS_ID":
                return "unknown", "CUDA_VISIBLE_DEVICES 用编号却没有设 CUDA_DEVICE_ORDER=PCI_BUS_ID，编号可能对不上"
            if name not in indexes:
                return "other", None
        elif not (name.startswith("GPU-") and any(card.uuid.startswith(name) for card in cards)):
            return "other", None
    return "ours", None


async def _ask(run: Runner, endpoint: EndpointConfig, command: str) -> str:
    result = await run(endpoint, command)
    if result.returncode != 0 or result.stdout_truncated:
        detail = result.stderr.strip().replace("\n", " ")[:200]
        raise ProcessStopError(detail or f"SSH 返回 {result.returncode}")
    return result.stdout


# Executed once per server. Keep the two signals in one process so a lost SSH
# response cannot cause escalation against a fresh incarnation of a PID. The
# interpreter closes the pidfds on exit. Only fixed code and identity data cross
# this boundary, never a process name or a task command.
_SIGNAL_PROGRAM = r"""
def has_gpu(pid):
    for fd in Path("/proc/%d/fd" % pid).iterdir():
        try:
            device = os.readlink(fd)
        except FileNotFoundError:
            continue
        if device.startswith("/dev/nvidia") and device[len("/dev/nvidia"):].isdigit():
            return True
    return False


def check(pid, started, ticks):
    fields = subprocess.check_output(
        ["ps", "-o", "uid=,lstart=", "-p", str(pid)],
        env=dict(os.environ, TZ="UTC", LC_ALL="C"),
    ).split()
    if int(fields[0]) != os.geteuid():
        return "foreign"
    if ticks is None:
        observed = time.strptime(b" ".join(fields[1:]).decode("ascii"), "%a %b %d %H:%M:%S %Y")
        if calendar.timegm(observed) != started:
            return "reused"
    else:
        stat = Path("/proc/%d/stat" % pid).read_bytes()
        if int(stat.rsplit(b") ", 1)[1].split()[19]) != ticks:
            return "reused"
        if not has_gpu(pid):
            return "detached"
    return None


def stop(targets, grace):
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    results = {}
    live = {}
    for pid, expected_boot, started, ticks in targets:
        if not boot or boot != expected_boot:
            results[pid] = "reboot"
            continue
        try:
            fd = _pidfd_open(pid)
        except ProcessLookupError:
            results[pid] = "already_gone"
        except (NotImplementedError, OSError):
            results[pid] = "unsafe"
        else:
            live[fd] = (pid, started, ticks)

    for sig, delay, outcome in ((signal.SIGTERM, grace, "stopped"), (signal.SIGKILL, 1, "killed")):
        poll = select.poll()
        for fd, (pid, started, ticks) in list(live.items()):
            try:
                reason = check(pid, started, ticks)
                if reason is None:
                    _pidfd_send_signal(fd, sig)
                    poll.register(fd, select.POLLIN)
                    continue
            except ProcessLookupError:
                reason = "already_gone" if sig == signal.SIGTERM else "stopped"
            except (subprocess.CalledProcessError, ValueError, IndexError, FileNotFoundError):
                reason = "unverified"
            except (NotImplementedError, OSError):
                reason = "unsafe"
            results[pid] = reason
            del live[fd]
        if not live:
            break
        time.sleep(delay)
        for fd, events in poll.poll(0):
            pid = live.pop(fd)[0]
            results[pid] = outcome if events & select.POLLIN else "unsafe"
    for pid, _, _ in live.values():
        results[pid] = "survived"
    return results
"""


@cache
def _remote_program() -> str:
    # Reuse the keepalive helper's native and pre-Python-3.9 pidfd paths without
    # requiring the helper or this package to be installed on a direct server.
    from serverpilot import server_keepalive as helper

    return "\n".join((
        "import calendar, ctypes, errno, json, os, select, signal, subprocess, sys, time",
        "from pathlib import Path",
        f"LINUX_PIDFD_SYSCALL_MACHINES = {sorted(helper.LINUX_PIDFD_SYSCALL_MACHINES)!r}",
        f"LINUX_PIDFD_OPEN_SYSCALL = {helper.LINUX_PIDFD_OPEN_SYSCALL}",
        f"LINUX_PIDFD_SEND_SIGNAL_SYSCALL = {helper.LINUX_PIDFD_SEND_SIGNAL_SYSCALL}",
        inspect.getsource(helper._pidfd_open),
        inspect.getsource(helper._pidfd_send_signal),
        _SIGNAL_PROGRAM,
        "print(json.dumps(stop(*json.loads(sys.argv[1]))))",
    ))


_OUTCOMES = {
    "already_gone": ("already_gone", None),
    "stopped": ("stopped", None),
    "killed": ("killed", None),
    "foreign": ("skipped", "不属于 ServerPilot 登录的账号"),
    "reused": ("skipped", "这个 PID 已属于另一个进程"),
    "reboot": ("skipped", "服务器重启过，这个 PID 已不是原来的进程"),
    "detached": ("skipped", "容器内进程已不再使用显卡"),
    "unverified": ("skipped", "无法确认进程身份"),
    "unsafe": ("failed", "服务器无法使用 pidfd 安全地向这个进程发送信号"),
    "survived": ("failed", "收到 SIGKILL 后仍在运行"),
}


async def _signal(
    endpoint: EndpointConfig,
    targets: list[tuple[int, str, int | None, int | None]],
    run: Runner,
) -> dict[int, tuple[str, str | None]]:
    payload = json.dumps([targets, TERM_GRACE_SECONDS], separators=(",", ":"))
    command = shlex.join(["python3", "-I", "-S", "-c", _remote_program(), payload])
    output = await _ask(run, endpoint, command)
    try:
        reply = json.loads(output)
        return {pid: _OUTCOMES[reply[str(pid)]] for pid, *_ in targets}
    except (ValueError, KeyError, TypeError) as exc:
        raise ProcessStopError("服务器没有按预期回答进程停止结果") from exc


def _container_targets(
    plan: StopPlan, login_uid: int, found: list[_GpuProcess],
) -> tuple[list[_GpuProcess], list[dict[str, Any]]]:
    """Find, by its cards, the work the driver PIDs stand for."""
    chosen: list[_GpuProcess] = []
    passed_over: list[dict[str, Any]] = []
    named = {target.pid for target in plan.seen}
    for process in found:
        if process.uid != login_uid or process.pid in named:
            continue
        verdict, why = _whose(process, plan.cards)
        if verdict == "other":
            continue
        if verdict == "unknown":
            # It might have been this task's, so it is named, and left alone.
            passed_over.append({"pid": process.pid, "executable": process.comm,
                                "result": "skipped", "detail": f"容器内进程：{why}"})
            continue
        if process.elapsed_seconds > plan.task_age_seconds + START_SLACK_SECONDS:
            passed_over.append({"pid": process.pid, "executable": process.comm, "result": "skipped",
                                "detail": "容器内进程：在这个任务开始之前就已运行"})
            continue
        chosen.append(process)
    if not chosen:
        passed_over += [
            {"pid": pid, "executable": executable, "result": "skipped",
             "detail": "服务器上看不到这个 PID（容器里 nvidia-smi 报的是宿主机 PID），也没有找到用这些卡的本账号进程"}
            for pid, executable in plan.unseen
        ]

    return chosen, passed_over


async def stop_processes(
    endpoint: EndpointConfig,
    plan: StopPlan,
    *,
    run: Runner,
) -> list[dict[str, Any]]:
    """Stop what this task runs on one server, and say what happened to each."""

    seen = {target.pid: target for target in plan.seen}
    targets: list[tuple[int, str, int | None, int | None]] = [
        (t.pid, t.boot_id, int(t.started_at.timestamp()), None) for t in seen.values()
    ]
    report: list[dict[str, Any]] = []
    chosen: list[_GpuProcess] = []
    try:
        if plan.unseen:
            boot, uid, found = _parse_gpu_processes(await _ask(run, endpoint, _GPU_PROCESSES_COMMAND))
            chosen, report = _container_targets(plan, uid, found)
            targets.extend((item.pid, boot, None, item.start_ticks) for item in chosen)
        if not targets:
            return report
        outcomes = await _signal(endpoint, targets, run)
        report += [
            {"pid": t.pid, "executable": t.executable, "result": outcomes[t.pid][0], "detail": outcomes[t.pid][1]}
            for t in seen.values()
        ]
        report += [
            {"pid": item.pid, "executable": item.comm, "result": outcomes[item.pid][0],
             "detail": outcomes[item.pid][1] or f"容器内进程，CUDA_VISIBLE_DEVICES={item.visible_devices}"}
            for item in chosen
        ]
    except (OSError, ProcessStopError) as exc:
        report += [
            {"pid": pid, "executable": executable, "result": "failed", "detail": f"未能在服务器上执行：{exc}"}
            for pid, executable in [(t.pid, t.executable) for t in seen.values()] + list(plan.unseen)
        ]
    return report
