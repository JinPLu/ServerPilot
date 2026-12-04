"""Starting, watching and stopping a queued job's command on one server.

These are the only commands ServerPilot runs on a user's behalf, and only for
a job that was handed to its queue. Each is a fixed shell text built here, run
as the SSH login account over the sealed connection:

* **launch** writes the command to ``~/.serverpilot/jobs/<run>/run.sh``, one
  directory per attempt, and starts it under ``setsid``, so its PID is also its
  process group, with
  ``CUDA_DEVICE_ORDER``, ``CUDA_VISIBLE_DEVICES`` and ``SERVERPILOT_GPU_COUNT``
  set. Output goes to ``serverpilot-logs/`` under the working directory. A
  small ``sh`` around it records the PID and, when the command ends, its exit
  code, so an exit is read back rather than guessed.
* **observe** reports, for every job it is asked about, the exit code if one
  was written, or whether that PID is still the process that was started
  (same boot, same kernel start time), or that it is gone without one.
* **signal** sends TERM or KILL to the job's process group, and only while
  the PID is still the one that was started.

* **recover** reads back what a launch left behind, for a daemon that stopped
  between claiming a job's cards and hearing that it started.

The command itself is carried as base64, so nothing in it is ever parsed by a
shell here; it runs with ``bash -l`` in the working directory, so the login
profile's ``PATH`` applies. Most ``~/.bashrc`` files stop early outside an
interactive shell, so a command that needs conda activates it itself.
"""

from __future__ import annotations

import asyncio
import base64
import re
import shlex
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from serverpilot.adapters import RawSSHResult, run_sealed_ssh
from serverpilot.config import SSH_BUDGETS, EndpointConfig

Runner = Callable[[EndpointConfig, str], Awaitable[RawSSHResult]]

#: How long a stopped job gets to save and exit before it is killed.
TERM_GRACE_SECONDS = 10.0
JOB_ROOT = "$HOME/.serverpilot/jobs"
LOG_DIRECTORY = "serverpilot-logs"
_BOOT = "$(cat /proc/sys/kernel/random/boot_id)"


class JobRunnerError(RuntimeError):
    """The server did not do what was asked, in words a person can act on."""


@dataclass(frozen=True)
class Launched:
    pid: int
    boot_id: str
    start_ticks: int | None
    log_path: str


@dataclass(frozen=True)
class Seen:
    #: "exit" with the exit code, "alive" with the process start ticks, or "gone".
    kind: str
    value: int | None


@dataclass(frozen=True)
class Observed:
    boot_id: str
    jobs: dict[str, Seen]
    progress: dict[str, tuple[float, str | None]] = field(default_factory=dict)


_RATIO_RE = re.compile(r"^([0-9][0-9,]*(?:\.[0-9]+)?)\s*/\s*([0-9][0-9,]*(?:\.[0-9]+)?)(?:\s+(.*))?$")
_PERCENT_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)%(?:\s+(.*))?$")
_FLOAT_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(?:\s+(.*))?$")


def parse_progress(raw: str) -> tuple[float, str | None] | None:
    """Parse one line from ``$SERVERPILOT_PROGRESS_FILE`` into ``(0..1, optional label)``.

    Accepts ``done/total`` (e.g. ``1893/2000`` or ``1893/2000 episodes``),
    a percentage (``94.7%``), or a fraction in ``[0, 1]`` (``0.947``),
    with an optional ``SERVERPILOT_PROGRESS=`` prefix.
    """

    text = raw.strip()
    if not text:
        return None
    if text.upper().startswith("SERVERPILOT_PROGRESS="):
        text = text.split("=", 1)[1].strip()
    if not text:
        return None
    if match := _RATIO_RE.match(text):
        done_raw, total_raw, note = match.groups()
        done = float(done_raw.replace(",", ""))
        total = float(total_raw.replace(",", ""))
        if total <= 0 or done < 0:
            return None
        fraction = min(max(done / total, 0.0), 1.0)
        label = f"{done_raw}/{total_raw}"
        if note and note.strip():
            label = f"{label} {note.strip()}"
        return round(fraction, 4), label[:64]
    if match := _PERCENT_RE.match(text):
        pct_raw, note = match.groups()
        pct = float(pct_raw)
        if pct < 0:
            return None
        fraction = min(max(pct / 100.0, 0.0), 1.0)
        label = note.strip()[:64] if note and note.strip() else None
        return round(fraction, 4), label
    if match := _FLOAT_RE.match(text):
        val_raw, note = match.groups()
        val = float(val_raw)
        if not (0.0 <= val <= 1.0):
            return None
        label = note.strip()[:64] if note and note.strip() else None
        return round(val, 4), label
    return None


def sealed_runner(control_dir: Path) -> Runner:
    async def run(endpoint: EndpointConfig, command: str) -> RawSSHResult:
        return await run_sealed_ssh(
            endpoint,
            remote_command=command,
            control_dir=control_dir,
            deadline_seconds=SSH_BUDGETS.probe_deadline_seconds,
            what="queued job",
        )

    return run


def log_name(job_id: str, task: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", task).strip("-.")[:80] or "job"
    return f"{safe}-{job_id[:8]}.log"


def _start_ticks(pid: str) -> str:
    # Field 22 of /proc/<pid>/stat, counted after the parenthesised name,
    # which may itself contain spaces.
    return f"$(sed 's/^.*) //' /proc/{pid}/stat 2>/dev/null | cut -d' ' -f20)"


def launch_command(
    *,
    job_id: str,
    task: str,
    command: str,
    cwd: str | None,
    visible_devices: str,
    gpu_count: int,
) -> str:
    """The launch, run in ``cwd``, or in the login account's home when it is None."""

    directory = f'"{JOB_ROOT}/{job_id}"'
    encoded = base64.b64encode(command.encode()).decode()
    wrapper = (
        'echo $$ > "$1/pid.tmp" && mv "$1/pid.tmp" "$1/pid"; '
        'bash -l "$1/run.sh"; code=$?; '
        'echo "$code" > "$1/exit.tmp" && mv "$1/exit.tmp" "$1/exit"'
    )
    environment = " ".join(
        f"{name}={shlex.quote(value)}"
        for name, value in (
            ("CUDA_DEVICE_ORDER", "PCI_BUS_ID"),
            ("CUDA_VISIBLE_DEVICES", visible_devices),
            ("SERVERPILOT_GPU_COUNT", str(gpu_count)),
            ("SERVERPILOT_JOB", task),
        )
    )
    return "\n".join((
        "set -e",
        f"d={directory}",
        'mkdir -p "$d"',
        f"cd -- {shlex.quote(cwd)}" if cwd else "cd",
        f"mkdir -p {LOG_DIRECTORY}",
        f'log="$PWD/{LOG_DIRECTORY}/{log_name(job_id, task)}"',
        'printf \'%s\' "$log" > "$d/log"',
        f"printf '%s' {encoded} | base64 -d > \"$d/run.sh\"",
        'rm -f "$d/pid" "$d/exit" "$d/progress"',
        f"export {environment} SERVERPILOT_PROGRESS_FILE=\"$d/progress\"",
        f"setsid nohup sh -c {shlex.quote(wrapper)} sh \"$d\" >> \"$log\" 2>&1 < /dev/null &",
        "i=0",
        'while [ ! -s "$d/pid" ] && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i + 1)); done',
        'pid=$(cat "$d/pid")',
        "printf 'pid %s\\n' \"$pid\"",
        f"printf 'boot %s\\n' \"{_BOOT}\"",
        f"printf 'start %s\\n' \"{_start_ticks('$pid')}\"",
        "printf 'log %s\\n' \"$log\"",
    ))


def parse_launch(stdout: str) -> Launched:
    fields = dict(line.split(" ", 1) for line in stdout.splitlines() if " " in line)
    try:
        ticks = fields.get("start", "").strip()
        return Launched(
            pid=int(fields["pid"]),
            boot_id=fields["boot"].strip(),
            start_ticks=int(ticks) if ticks.isdigit() else None,
            log_path=fields["log"].strip(),
        )
    except (KeyError, ValueError) as exc:
        raise JobRunnerError("the server did not report the started process") from exc


def observe_command(jobs: Sequence[tuple[str, int]]) -> str:
    lines = [f"printf 'boot %s\\n' \"{_BOOT}\""]
    for job_id, pid in jobs:
        directory = f'"{JOB_ROOT}/{job_id}"'
        lines.append(
            f'if [ -s {directory}/exit ]; then printf \'exit {job_id} %s\\n\' "$(cat {directory}/exit)"; '
            f"elif [ -r /proc/{int(pid)}/stat ]; then printf 'alive {job_id} %s\\n' \"{_start_ticks(str(int(pid)))}\"; "
            f"else printf 'gone {job_id}\\n'; fi; "
            f'if [ -s {directory}/progress ]; then printf \'progress {job_id} %s\\n\' "$(tail -n 1 {directory}/progress | tr \'\\r\\n\' \'  \' | head -c 120)"; fi'
        )
    return "\n".join(lines)


def parse_observe(stdout: str) -> Observed:
    boot_id = ""
    jobs: dict[str, Seen] = {}
    progress: dict[str, tuple[float, str | None]] = {}
    for line in stdout.splitlines():
        if line.startswith("progress "):
            parts = line.split(" ", 2)
            if len(parts) == 3:
                parsed = parse_progress(parts[2])
                if parsed is not None:
                    progress[parts[1]] = parsed
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "boot":
            boot_id = parts[1]
        elif len(parts) >= 2 and parts[0] in {"exit", "alive", "gone"}:
            value = parts[2] if len(parts) > 2 else ""
            jobs[parts[1]] = Seen(parts[0], int(value) if value.lstrip("-").isdigit() else None)
    if not boot_id:
        raise JobRunnerError("the server did not report its boot id")
    return Observed(boot_id, jobs, progress)


def recover_command(job_id: str) -> str:
    directory = f'"{JOB_ROOT}/{job_id}"'
    return "\n".join((
        f"printf 'boot %s\\n' \"{_BOOT}\"",
        f'if [ -s {directory}/pid ]; then',
        f'pid=$(cat {directory}/pid)',
        "printf 'pid %s\\n' \"$pid\"",
        f"printf 'start %s\\n' \"{_start_ticks('$pid')}\"",
        f"printf 'log %s\\n' \"$(cat {directory}/log 2>/dev/null)\"",
        "fi",
    ))


def parse_recover(stdout: str) -> Launched | None:
    """What a launch left on the server, or None if it never got that far."""

    if not any(line.startswith("pid ") for line in stdout.splitlines()):
        return None
    return parse_launch(stdout)


def signal_command(*, pid: int, boot_id: str, start_ticks: int | None, signal: str) -> str:
    if signal not in {"TERM", "KILL"}:
        raise ValueError(signal)
    same_process = f'[ "{_BOOT}" = {shlex.quote(boot_id)} ]'
    if start_ticks is not None:
        same_process += f' && [ "{_start_ticks(str(int(pid)))}" = {int(start_ticks)} ]'
    return (
        f"if {same_process}; then kill -{signal} -- -{int(pid)} 2>/dev/null && echo sent || echo gone; "
        "else echo gone; fi"
    )


async def _run(run: Runner, endpoint: EndpointConfig, command: str, what: str) -> str:
    result = await run(endpoint, command)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise JobRunnerError(f"{what} failed on the server: {detail[-1] if detail else f'exit {result.returncode}'}")
    return result.stdout


async def launch(run: Runner, endpoint: EndpointConfig, **job: Any) -> Launched:
    return parse_launch(await _run(run, endpoint, launch_command(**job), "starting the job"))


async def recover(run: Runner, endpoint: EndpointConfig, job_id: str) -> Launched | None:
    return parse_recover(await _run(run, endpoint, recover_command(job_id), "checking a started job"))


async def observe(run: Runner, endpoint: EndpointConfig, jobs: Sequence[tuple[str, int]]) -> Observed:
    return parse_observe(await _run(run, endpoint, observe_command(jobs), "checking jobs"))


async def stop(
    run: Runner,
    endpoint: EndpointConfig,
    *,
    pid: int,
    boot_id: str,
    start_ticks: int | None,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> None:
    """TERM the job's process group, then KILL whatever is left after the grace."""

    identity = {"pid": pid, "boot_id": boot_id, "start_ticks": start_ticks}
    if (await _run(run, endpoint, signal_command(signal="TERM", **identity), "stopping the job")).strip() != "sent":
        return
    await sleep(TERM_GRACE_SECONDS)
    await _run(run, endpoint, signal_command(signal="KILL", **identity), "stopping the job")
