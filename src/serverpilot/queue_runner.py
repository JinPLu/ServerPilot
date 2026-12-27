"""ServerPilot's job queue on one server, run by that server itself.

ServerPilot copies this file to ``~/.serverpilot/queue/<server>/runner.py`` and
runs it with the server's own ``python3``. It imports nothing from ServerPilot
and keeps to Python 3.6, so any GPU server can run it as it is.

The queue lives in that directory as plain files:

* ``v2/cards.json`` -- the cards ServerPilot gave this queue, ``[{uuid, ordinal}]``.
* ``v2/limits.json`` -- project limits that apply even when the Mac is away.
* ``v2/pending/<job>.json`` -- jobs waiting their turn, each with its place in line.
* ``v2/running/<job>.json`` -- jobs started here, with the process that runs them.
* ``done/<job>.json`` -- how each job ended, which jobs waiting on it read.
* ``events.jsonl`` -- what happened, in order, until the Mac has read it.

Two commands work on it, always under one file lock:

* ``sync DIR`` reads one JSON update on stdin over SSH. The Mac hands over
  new jobs and their order, takes back jobs moved to
  another server, stops cancelled ones, says which cards the queue may use, and
  reads back the events. It then takes one step of the queue itself and makes
  sure the loop below runs while there is work.
* ``run DIR`` is that loop. Every few seconds it notes the jobs that ended and
  starts the next ones, so the queue goes on while the Mac sleeps or is away.
  It exits once nothing waits or runs.

A step goes in order. A project out of budget cannot hold up another project.
Each job runs as before: ``bash -l run.sh`` in its working directory, in its own
process group, with ``CUDA_VISIBLE_DEVICES`` and the other variables set, output
to ``serverpilot-logs/`` there, and a small ``sh`` around it that writes the exit
code and the time it ended.
"""

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import traceback

TICK_SECONDS = 5
#: How long a stopped job gets to save and exit before it is killed.
TERM_GRACE_SECONDS = 10
#: How long a finished job is remembered for the jobs that wait on it.
DONE_KEEP_SECONDS = 7 * 24 * 3600
LOG_DIRECTORY = "serverpilot-logs"
PROGRESS_CHARS = 120
RUNNER_LOG_LIMIT_BYTES = 1024 * 1024

#: The fields of a job the Mac hands over; a running record adds its process.
SPEC_KEYS = ("job", "task", "command", "cwd", "log", "gpu_min", "gpu_max", "attempt", "retries", "after", "order")

WRAPPER = (
    'bash -l "$1/run.sh"; code=$?; '
    'printf "%s %s\\n" "$code" "$(date +%s)" > "$1/exit.tmp" && mv "$1/exit.tmp" "$1/exit"'
)


class Host:
    """What the queue asks of the machine it runs on; tests replace it."""

    def now(self):
        return time.time()

    def home(self):
        return os.path.expanduser("~")

    def boot_id(self):
        with open("/proc/sys/kernel/random/boot_id") as handle:
            return handle.read().strip()

    def start_ticks(self, pid):
        """Return ticks, None for a dead process, or raise if we cannot tell."""

        try:
            with open(f"/proc/{int(pid)}/stat") as handle:
                raw = handle.read()
        except (FileNotFoundError, ProcessLookupError):
            return None
        # The name in parentheses may hold spaces; the fields after it start
        # with the state (field 3) and reach the start time (field 22).
        fields = raw.rpartition(")")[2].split()
        if len(fields) <= 19 or ")" not in raw:
            raise ValueError("incomplete process stat")
        if fields[0] in ("Z", "X"):
            return None
        return int(fields[19])

    def spawn(self, argv, cwd, env, log_path):
        with open(log_path, "ab") as log:
            process = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
            )
        return process.pid

    def signal_group(self, pid, name):
        try:
            os.killpg(int(pid), getattr(signal, "SIG" + name))
        except (OSError, ValueError):
            return False
        return True

    def reap(self):
        while True:
            try:
                pid, _status = os.waitpid(-1, os.WNOHANG)
            except OSError:
                return
            if pid == 0:
                return

    def start_runner(self, root):
        log_path = os.path.join(root, "runner.log")
        try:
            if os.path.getsize(log_path) > RUNNER_LOG_LIMIT_BYTES:
                os.remove(log_path)
        except OSError:
            pass
        script = os.path.abspath(__file__)
        self.spawn([sys.executable, script, "run", root], root, dict(os.environ), log_path)


class FileLock:
    def __init__(self, path, blocking=True):
        self.path = path
        self.blocking = blocking
        self.handle = None

    def acquire(self):
        # Held open for as long as the lock is: a with-block would let go of it.
        self.handle = open(self.path, "a")  # noqa: SIM115
        flags = fcntl.LOCK_EX if self.blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        try:
            fcntl.flock(self.handle, flags)
        except OSError:
            self.handle.close()
            self.handle = None
            return False
        return True

    def release(self):
        if self.handle is not None:
            fcntl.flock(self.handle, fcntl.LOCK_UN)
            self.handle.close()
            self.handle = None

    def __enter__(self):
        if not self.acquire():
            raise OSError("could not acquire queue lock")
        return self

    def __exit__(self, *exc):
        self.release()


def _read_json(path, default=None):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _write_json(path, value):
    temporary = path + ".tmp"
    with open(temporary, "w") as handle:
        json.dump(value, handle, sort_keys=True)
    os.replace(temporary, path)


def _remove(path):
    with contextlib.suppress(OSError):
        os.remove(path)


class Queue:
    def __init__(self, root, host):
        self.root = root
        self.host = host
        self._seq = None
        for name in ("pending", "running", "done"):
            os.makedirs(self.path(name), exist_ok=True)

    def path(self, *parts):
        if parts and parts[0] in ("pending", "running", "cards.json", "limits.json", "runner.pid", "runner.lock"):
            return os.path.join(self.root, "v2", *parts)
        return os.path.join(self.root, *parts)

    def take_over(self):
        """Under the common lock, leave an earlier runner with no cards or work.

        Replacing runner.py does not update an already executing Python process.
        Transfer its records once, without touching running commands or journals.
        """

        old_cards = os.path.join(self.root, "cards.json")
        if os.path.isfile(old_cards):
            os.replace(old_cards, self.path("cards.json"))
        for folder in ("running", "pending"):
            old = os.path.join(self.root, folder)
            if os.path.isdir(old):
                for name in os.listdir(old):
                    if name.endswith(".json"):
                        os.replace(os.path.join(old, name), self.path(folder, name))

    @contextlib.contextmanager
    def lock(self):
        with FileLock(self.path("lock")):
            # The loop and sync share the journal. Recover its sequence at most
            # once per lock, even when one update ends thousands of jobs.
            self._seq = None
            yield

    def run_dir(self, run):
        return os.path.join(self.host.home(), ".serverpilot", "jobs", run)

    # ---- the files -------------------------------------------------------------

    def _records(self, folder):
        records = {}
        for name in sorted(os.listdir(self.path(folder))):
            if name.endswith(".json"):
                record = _read_json(self.path(folder, name))
                if not isinstance(record, dict) or record.get("job") != name[:-5]:
                    raise ValueError(f"unreadable {folder} record; cannot verify card ownership")
                records[name[:-5]] = record
        return records

    def pending(self):
        return self._records("pending")

    def running(self):
        return self._records("running")

    def cards(self):
        cards = _read_json(self.path("cards.json"), [])
        return sorted(cards, key=lambda card: (card.get("ordinal", 0), card.get("uuid", "")))

    def done_state(self, job):
        record = _read_json(self.path("done", job + ".json"))
        return record.get("state") if isinstance(record, dict) else None

    def _last_seq(self, events):
        last = 0
        try:
            with open(self.path("seq")) as handle:
                last = int(handle.read().strip() or 0)
        except (OSError, ValueError):
            pass
        for event in events:
            last = max(last, int(event.get("seq", 0)))
        return last

    def emit(self, kind, job, **fields):
        if self._seq is None:
            self._seq = self._last_seq(self.events())
        self._seq += 1
        event = dict(fields)
        event.update(seq=self._seq, kind=kind, job=job)
        with open(self.path("events.jsonl"), "a") as handle:
            handle.write(json.dumps(event, sort_keys=True) + "\n")
        with open(self.path("seq"), "w") as handle:
            handle.write(str(event["seq"]))

    def events(self):
        events = []
        try:
            with open(self.path("events.jsonl")) as handle:
                for line in handle:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        events.append(event)
        except OSError:
            pass
        return events

    def ack(self, upto):
        """Forget the events the Mac has read, keeping the count going."""

        events = self.events()
        self._seq = self._last_seq(events)
        kept = [event for event in events if int(event.get("seq", 0)) > upto]
        temporary = self.path("events.jsonl.tmp")
        with open(temporary, "w") as handle:
            for event in kept:
                handle.write(json.dumps(event, sort_keys=True) + "\n")
        os.replace(temporary, self.path("events.jsonl"))
        with open(self.path("seq"), "w") as handle:
            handle.write(str(self._seq))

    # ---- one step ----------------------------------------------------------------

    def tick(self):
        self.watch()
        self.advance()

    def watch(self):
        """Note the jobs that ended, and stop the ones past their grace."""

        now = self.host.now()
        boot = self.host.boot_id()
        for job, record in sorted(self.running().items(), key=lambda item: (item[1].get("order", 0), item[0])):
            self._announce(job, record)
            self._watch(job, record, boot, now)

    def advance(self):
        """Start the jobs whose turn has come."""

        now = self.host.now()
        self._start_ready(self.host.boot_id(), now)
        self._forget_old(now)

    def _announce(self, job, record):
        if record.get("announced"):
            return
        self.emit(
            "started", job, attempt=record["attempt"], run=record["run"], pid=record.get("pid"),
            boot=record.get("boot"), ticks=record.get("ticks"), cards=record.get("cards", []),
            log=record.get("log"), at=record.get("started"),
        )
        record["announced"] = True
        _write_json(self.path("running", job + ".json"), record)

    def _process_state(self, record, boot):
        """Only a match permits a signal. Only a known exit frees the cards."""

        if boot and record.get("boot") and record["boot"] != boot:
            return "gone"
        pid = record.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            return "unknown"
        try:
            ticks = self.host.start_ticks(pid)
        except (OSError, ValueError):
            return "unknown"
        if ticks is None:
            return "gone"
        if not boot or not record.get("boot") or record.get("ticks") is None:
            # Never learn a missing launch identity from a possibly reused PID.
            return "unknown"
        return "match" if ticks == record["ticks"] else "gone"

    def _watch(self, job, record, boot, now):
        exit_path = os.path.join(self.run_dir(record["run"]), "exit")
        if not os.path.exists(exit_path):
            identity = self._process_state(record, boot)
            stop = record.get("stop")
            if identity == "match" and stop is None and record.get("cancel_requested"):
                if self.host.signal_group(record["pid"], "TERM") is False:
                    return
                record["stop"] = now
                _write_json(self.path("running", job + ".json"), record)
                identity = self._process_state(record, boot)
            if identity == "match" and stop is not None and not record.get("killed") and now - stop >= TERM_GRACE_SECONDS:
                if self.host.signal_group(record["pid"], "KILL") is False:
                    return
                record["killed"] = True
                _write_json(self.path("running", job + ".json"), record)
            if identity != "gone":
                return
        # Looked at again after the process, which writes it just before it exits.
        code = None
        ended = now
        if os.path.exists(exit_path):
            try:
                with open(exit_path) as handle:
                    parts = handle.read().split()
                code = int(parts[0])
                ended = float(parts[1]) if len(parts) > 1 else os.path.getmtime(exit_path)
            except (OSError, ValueError, IndexError):
                code = None
            reason = f"exited with code {code}"
        elif record.get("boot") != boot:
            reason = "the server restarted while it ran"
        else:
            reason = "its process ended without leaving an exit code"
        if record.get("stop") is not None:
            state, reason = "cancelled", "stopped on request"
        elif code == 0:
            state = "succeeded"
        elif code is not None:
            state = "failed"
        else:
            state = "lost"
        self._end(job, record, state, code, min(ended, now), reason)

    def _end(self, job, record, state, code, ended, reason):
        retry = state in ("failed", "lost") and int(record["attempt"]) <= int(record.get("retries", 0))
        if retry:
            spec = {key: record[key] for key in SPEC_KEYS if key in record}
            spec["attempt"] = int(record["attempt"]) + 1
            _write_json(self.path("pending", job + ".json"), spec)
        else:
            _write_json(self.path("done", job + ".json"), {"state": state, "at": ended})
        self.emit(
            "ended", job, attempt=record["attempt"], state=state, code=code, at=ended,
            reason=reason, retry=retry,
        )
        _remove(self.path("running", job + ".json"))

    def _start_ready(self, boot, now):
        running = self.running()
        used = {uuid for record in running.values() for uuid in record.get("cards", [])}
        free = [card for card in self.cards() if card.get("uuid") not in used]
        budgets = self.budgets(now, running)
        blocked = set()
        pending = sorted(self.pending().items(), key=lambda item: (item[1].get("order", 0), item[0]))
        for job, spec in pending:
            if job in running:
                # Started, but stopped short of taking it out of line.
                _remove(self.path("pending", job + ".json"))
                continue
            budget = budgets.get(job)
            if (budget is not None and (job in budget["blocked"] or budget["left"] < int(spec["gpu_min"]))) or any(
                before["job"] in blocked for before in spec.get("after", [])
            ):
                blocked.add(job)
                continue
            if spec.get("frozen"):
                return
            waiting = False
            broken = None
            for before in spec.get("after", []):
                state = self.done_state(before["job"])
                if state is None:
                    waiting = True
                elif state != "succeeded":
                    broken = before
                    break
            if broken is not None:
                reason = "{} did not succeed".format(broken.get("task", broken["job"]))
                _write_json(self.path("done", job + ".json"), {"state": "skipped", "at": now})
                self.emit("ended", job, attempt=spec["attempt"], state="skipped", code=None, at=now,
                          reason=reason, retry=False)
                _remove(self.path("pending", job + ".json"))
                continue
            if waiting:
                return
            count = min(int(spec["gpu_max"]), len(free))
            if budget is not None:
                count = min(count, budget["left"])
            if count < int(spec["gpu_min"]):
                return
            started, retry = self._launch(job, spec, free[:count], boot, now)
            if started:
                free = free[count:]
                if budget is not None:
                    budget["left"] -= count
            elif retry:
                # Back in line in its own place: nothing behind it goes first.
                return

    def budgets(self, now, running):
        """All jobs of a project share a counter, including retries."""

        path = self.path("limits.json")
        policies = _read_json(path) if os.path.exists(path) else {}
        if not isinstance(policies, dict):
            raise ValueError("unreadable project limits; waiting for the next sync")
        budgets = {}
        for policy in policies.values():
            jobs = set(policy["jobs"])
            expires = policy.get("expires_at")
            limit = 0 if expires is not None and now >= expires else int(policy["max_gpus"])
            busy = sum(len(running[job].get("cards", [])) for job in jobs if job in running)
            budget = {"left": limit - busy, "max": limit, "blocked": set(policy.get("blocked", []))}
            for job in jobs:
                budgets[job] = budget
        return budgets

    def offline_ready(self, running, pending):
        """Jobs this server can carry on with using only the cards it has."""

        ready = set(running)
        capacity = len(self.cards())
        budgets = self.budgets(self.host.now(), running)
        blocked = set()
        for job, spec in sorted(pending.items(), key=lambda item: (item[1].get("order", 0), item[0])):
            budget = budgets.get(job)
            if (budget is not None and (job in budget["blocked"] or budget["max"] < spec["gpu_min"])) or any(
                before["job"] in blocked for before in spec.get("after", [])
            ):
                blocked.add(job)
                continue
            if spec.get("frozen"):
                break
            if capacity < spec["gpu_min"] or any(
                before["job"] not in ready and self.done_state(before["job"]) != "succeeded"
                for before in spec.get("after", [])
            ):
                break
            ready.add(job)
        return sorted(ready)

    def _launch(self, job, spec, cards, boot, now):
        """Start a job on these cards; say whether it started, or else whether it waits to retry."""

        run = "{}-{}".format(job, spec["attempt"])
        run_dir = self.run_dir(run)
        try:
            os.makedirs(run_dir, exist_ok=True)
            for name in ("exit", "exit.tmp", "progress"):
                _remove(os.path.join(run_dir, name))
            with open(os.path.join(run_dir, "run.sh"), "w") as handle:
                handle.write(spec["command"])
            cwd = spec.get("cwd") or self.host.home()
            logs = os.path.join(cwd, LOG_DIRECTORY)
            os.makedirs(logs, exist_ok=True)
            log_path = os.path.join(logs, spec["log"])
            with open(os.path.join(run_dir, "log"), "w") as handle:
                handle.write(log_path)
            ordinals = ",".join(str(card["ordinal"]) for card in cards)
            env = dict(os.environ)
            env.update({
                "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
                "CUDA_VISIBLE_DEVICES": ordinals,
                "SERVERPILOT_GPU_COUNT": str(len(cards)),
                "SERVERPILOT_JOB": spec.get("task", job),
                "SERVERPILOT_PROGRESS_FILE": os.path.join(run_dir, "progress"),
            })
            pid = self.host.spawn(["sh", "-c", WRAPPER, "sh", run_dir], cwd, env, log_path)
        except OSError as exc:
            record = dict(spec)
            record.update(run=run, cards=[])
            _remove(self.path("pending", job + ".json"))
            self._end(job, record, "failed", None, now, f"it could not be started: {exc}")
            return False, os.path.exists(self.path("pending", job + ".json"))
        # Once spawned, even a process we cannot inspect needs a running record.
        try:
            ticks = self.host.start_ticks(pid)
        except (OSError, ValueError):
            ticks = None
        record = dict(spec)
        record.update(
            run=run, pid=pid, boot=boot, ticks=ticks,
            cards=[card["uuid"] for card in cards], log=log_path, started=now, stop=None,
        )
        _write_json(self.path("running", job + ".json"), record)
        _remove(self.path("pending", job + ".json"))
        self._announce(job, record)
        return True, False

    def _forget_old(self, now):
        for name in os.listdir(self.path("done")):
            record = _read_json(self.path("done", name))
            if isinstance(record, dict) and now - float(record.get("at", now)) > DONE_KEEP_SECONDS:
                _remove(self.path("done", name))

    # ---- what the Mac reads -----------------------------------------------------

    def progress(self, running):
        lines = {}
        for job, record in running.items():
            try:
                with open(os.path.join(self.run_dir(record["run"]), "progress")) as handle:
                    tail = handle.read().splitlines()
            except OSError:
                continue
            if tail:
                lines[job] = " ".join(tail[-1].split())[:PROGRESS_CHARS]
        return lines


def _runner_running(root):
    probe = FileLock(os.path.join(root, "v2", "runner.lock"), blocking=False)
    if probe.acquire():
        probe.release()
        return False
    return True


def sync(root, payload, host):
    """Apply what the Mac sends, take one step, and report, all under the lock."""

    queue = Queue(root, host)
    removed = []
    kept = []
    unknown = []
    changed = []
    frozen = []
    with queue.lock():
        queue.take_over()
        now = host.now()
        boot = host.boot_id()
        if "limits" in payload:
            _write_json(queue.path("limits.json"), payload["limits"])
        if payload.get("ack"):
            queue.ack(int(payload["ack"]))
        running = queue.running()
        pending = queue.pending()
        for record in payload.get("adopt", []):
            job = record["job"]
            if job not in running and job not in pending and queue.done_state(job) is None:
                record = dict(record)
                record.setdefault("stop", None)
                record["announced"] = True
                _write_json(queue.path("running", job + ".json"), record)
                running[job] = record
        for spec in payload.get("put", []):
            job = spec["job"]
            if job in running or queue.done_state(job) is not None:
                # It started or ended here already; the events say how.
                continue
            update = {key: spec[key] for key in SPEC_KEYS if key in spec}
            if job in pending and pending[job]["attempt"] != update["attempt"]:
                # A lost reply can replay an older attempt after a local retry.
                continue
            if pending.get(job) != update:
                _write_json(queue.path("pending", job + ".json"), update)
                pending[job] = update
        for job, attempt in payload.get("freeze", {}).items():
            if job in running or queue.done_state(job) is not None:
                changed.append(job)
            elif job not in pending:
                unknown.append(job)
            elif pending[job]["attempt"] != attempt:
                changed.append(job)
            else:
                frozen.append(job)
                pending[job]["frozen"] = True
                _write_json(queue.path("pending", job + ".json"), pending[job])
        for job, order in payload.get("order", {}).items():
            if job in pending and (pending[job].get("order") != order or pending[job].get("frozen")):
                pending[job].pop("frozen", None)
                pending[job]["order"] = order
                _write_json(queue.path("pending", job + ".json"), pending[job])
        for job in payload.get("remove", []):
            if job in running or queue.done_state(job) is not None:
                kept.append(job)
            else:
                _remove(queue.path("pending", job + ".json"))
                pending.pop(job, None)
                removed.append(job)
        for control in payload.get("controls", []):
            job, attempt, action = control["job"], control["attempt"], control["action"]
            # Running wins if a crash left both files. A cancellation can never
            # become a stop, even when the Mac's snapshot is already out of date.
            if job in running:
                record = running[job]
                if action != "stop_running" or record["attempt"] != attempt:
                    changed.append(job)
                    continue
                if os.path.exists(os.path.join(queue.run_dir(record["run"]), "exit")):
                    changed.append(job)
                    continue
                if record.get("stop") is None and not record.get("cancel_requested"):
                    record["cancel_requested"] = True
                    _write_json(queue.path("running", job + ".json"), record)
            elif job in pending:
                if action != "cancel_waiting" or pending[job]["attempt"] != attempt:
                    changed.append(job)
                    continue
                _write_json(queue.path("done", job + ".json"), {"state": "cancelled", "at": now})
                queue.emit("ended", job, attempt=pending[job].get("attempt"), state="cancelled", code=None,
                           at=now, reason="cancelled before it started", retry=False)
                _remove(queue.path("pending", job + ".json"))
                del pending[job]
            elif queue.done_state(job) is None:
                # Never handed over, or taken back: there is nothing here to stop.
                unknown.append(job)
                if action == "cancel_waiting":
                    _write_json(queue.path("done", job + ".json"), {"state": "cancelled", "at": now})
                    queue.emit("ended", job, attempt=attempt, state="cancelled", code=None, at=now,
                               reason="cancelled before it started", retry=False)
            elif queue.done_state(job) != "cancelled":
                changed.append(job)
        for job, reason in payload.get("skip", {}).items():
            # A job it waits for ended on another server, where this one cannot see.
            if job in pending:
                _write_json(queue.path("done", job + ".json"), {"state": "skipped", "at": now})
                queue.emit("ended", job, attempt=pending[job].get("attempt"), state="skipped", code=None,
                           at=now, reason=reason, retry=False)
                _remove(queue.path("pending", job + ".json"))
        # Ended jobs first, so the cards they free can be taken back at once.
        queue.watch()
        if payload.get("cards") is not None:
            wanted = {card["uuid"]: card for card in payload["cards"]}
            in_use = {uuid for record in queue.running().values() for uuid in record.get("cards", [])}
            for card in queue.cards():
                if card["uuid"] in in_use and card["uuid"] not in wanted:
                    wanted[card["uuid"]] = card
            _write_json(queue.path("cards.json"), sorted(wanted.values(), key=lambda card: card["ordinal"]))
        queue.advance()
        running = queue.running()
        pending = queue.pending()
        reply = {
            "boot": boot,
            "events": queue.events(),
            "pending": sorted(pending),
            "running": sorted(running),
            "removed": removed,
            "kept": kept,
            "unknown": unknown,
            "changed": changed,
            "unverified": sorted(job for job, record in running.items()
                                 if record.get("cancel_requested") and record.get("stop") is None),
            "frozen": frozen,
            "offline_ready": queue.offline_ready(running, pending),
            "limits_ack": payload.get("limits_version") if "limits" in payload else None,
            "cards": [card["uuid"] for card in queue.cards()],
            "progress": queue.progress(running),
        }
        if pending or running:
            if _runner_running(root):
                reply["runner"] = "running"
            else:
                host.start_runner(root)
                reply["runner"] = "started"
        else:
            reply["runner"] = "idle"
    return reply


def run(root, host):
    """Keep the queue going until nothing waits or runs."""

    queue = Queue(root, host)
    alone = FileLock(queue.path("runner.lock"), blocking=False)
    if not alone.acquire():
        return 0
    with open(queue.path("runner.pid"), "w") as handle:
        handle.write(str(os.getpid()))
    while True:
        with queue.lock():
            try:
                queue.tick()
            except Exception:
                traceback.print_exc()
                sys.stdout.flush()
            if not queue.pending() and not queue.running():
                # Let go while still holding the queue's lock, so a sync that
                # adds work right after sees no loop and starts a new one.
                alone.release()
                return 0
        host.reap()
        time.sleep(TICK_SECONDS)


def main(argv):
    if len(argv) == 3 and argv[1] == "sync":
        # Read the complete document before taking the lock or consuming an ack.
        try:
            payload = json.load(sys.stdin.buffer)
        except ValueError:
            sys.stderr.write("incomplete or invalid queue update\n")
            return 2
        json.dump(sync(argv[2], payload, Host()), sys.stdout, separators=(",", ":"))
        return 0
    if len(argv) == 3 and argv[1] == "run":
        return run(argv[2], Host())
    sys.stderr.write("usage: runner.py sync DIR | run DIR\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
