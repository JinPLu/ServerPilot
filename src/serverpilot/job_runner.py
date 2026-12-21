"""How the Mac talks to a server's job queue.

The queue on a server is ``queue_runner.py``: ServerPilot installs it under
``~/.serverpilot/queue/<server>/`` and the server runs it with its own
``python3``. It starts the queue's jobs one after another by itself, so the
queue goes on while this Mac sleeps or is away. While the Mac can reach the
server it syncs every few seconds over the sealed SSH connection, with one
fixed shell text built here, as the SSH login account:

* **sync** hands the runner what changed (new jobs and their order, jobs moved
  elsewhere, jobs to stop, the cards the queue may use) and reads back what
  happened since the last sync, with the server's own times.
* **install** writes the runner when the server has none or an older one; the
  sync says so rather than running something it does not know.

These are still the only commands ServerPilot runs on a user's behalf, and
only for jobs handed to its queue. A job's command travels inside the base64
payload, so no shell here or there parses it; on the server it runs with
``bash -l`` in its working directory.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shlex
import zlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from serverpilot.adapters import RawSSHResult, run_sealed_ssh
from serverpilot.config import SSH_BUDGETS, EndpointConfig
from serverpilot.timeutil import json_dump

Runner = Callable[[EndpointConfig, str], Awaitable[RawSSHResult]]

RUNNER_SOURCE = Path(__file__).with_name("queue_runner.py").read_text(encoding="utf-8")
#: Which runner a server has, so an older one is replaced before it is used.
RUNNER_VERSION = hashlib.sha256(RUNNER_SOURCE.encode()).hexdigest()[:16]
QUEUE_ROOT = "$HOME/.serverpilot/queue"
LOG_DIRECTORY = "serverpilot-logs"
#: A remote command is one argument, which Linux caps at 128 KiB; new jobs
#: past this much JSON wait for the next sync.
PAYLOAD_BUDGET_BYTES = 60_000

_PYTHON = (
    'PY=""; for c in python3 /usr/bin/python3 /usr/local/bin/python3; do '
    'if command -v "$c" >/dev/null 2>&1; then PY=$(command -v "$c"); break; fi; done'
)


class JobRunnerError(RuntimeError):
    """The server did not do what was asked, in words a person can act on."""


def queue_directory(server_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", server_id).strip("-.") or "server"
    return f'"{QUEUE_ROOT}/{safe}"'


def log_name(job_id: str, task: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", task).strip("-.")[:80] or "job"
    return f"{safe}-{job_id[:8]}.log"


def install_command(server_id: str) -> str:
    encoded = base64.b64encode(RUNNER_SOURCE.encode()).decode()
    return "\n".join((
        "set -e",
        f"d={queue_directory(server_id)}",
        'mkdir -p "$d"',
        f"printf '%s' {encoded} | base64 -d > \"$d/runner.py.tmp\"",
        'mv "$d/runner.py.tmp" "$d/runner.py"',
        f"printf '%s' {RUNNER_VERSION} > \"$d/version\"",
        "echo installed",
    ))


def sync_command(server_id: str, payload: dict[str, Any]) -> str:
    # Every pass carries the full order as well as the bounded batch of specs.
    # Compress both together, including the repeated job IDs, before base64.
    encoded = base64.b64encode(zlib.compress(json_dump(payload).encode())).decode()
    command = "\n".join((
        f"d={queue_directory(server_id)}",
        'mkdir -p "$d"',
        _PYTHON,
        """if [ -z "$PY" ]; then printf '{"error": "no_python3"}'; exit 0; fi""",
        f'if [ "$(cat "$d/version" 2>/dev/null)" != {RUNNER_VERSION} ]; then '
        """printf '{"error": "needs_install"}'; exit 0; fi""",
        f'exec "$PY" "$d/runner.py" sync "$d" {shlex.quote(encoded)}',
    ))
    if len(command.encode()) >= 128 * 1024:
        raise JobRunnerError("the encoded queue update exceeds the remote command limit")
    return command


def parse_reply(stdout: str) -> dict[str, Any]:
    try:
        reply = json.loads(stdout.strip().splitlines()[-1])
    except (IndexError, ValueError) as exc:
        raise JobRunnerError("the server's queue did not answer") from exc
    if not isinstance(reply, dict):
        raise JobRunnerError("the server's queue did not answer")
    return reply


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
            what="job queue",
        )

    return run


async def _run(run: Runner, endpoint: EndpointConfig, command: str, what: str) -> str:
    result = await run(endpoint, command)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise JobRunnerError(f"{what} failed on the server: {detail[-1] if detail else f'exit {result.returncode}'}")
    return result.stdout


async def sync(run: Runner, endpoint: EndpointConfig, server_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """One sync with a server's queue, installing the runner first when it has none."""

    reply = parse_reply(await _run(run, endpoint, sync_command(server_id, payload), "syncing the queue"))
    if reply.get("error") == "needs_install":
        await _run(run, endpoint, install_command(server_id), "installing the queue")
        reply = parse_reply(await _run(run, endpoint, sync_command(server_id, payload), "syncing the queue"))
    if reply.get("error") == "no_python3":
        raise JobRunnerError("the server has no python3 to run its queue")
    if reply.get("error"):
        raise JobRunnerError(f"the server's queue answered {reply['error']}")
    return reply
