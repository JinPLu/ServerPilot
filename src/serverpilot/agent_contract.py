"""The one source for the contract every agent-facing surface states.

The MCP server's instructions, the block installed into an agent client's
global rules, ``docs/AGENT_MCP_policy.en.md`` and ``.cursor/rules/serverpilot.mdc``
are all rendered from the tuples below.  They used to be six hand-kept copies
of the same paragraphs, and a copy is a thing that drifts: substring tests can
only notice afterwards, while a renderer cannot produce a disagreement at all.
"""

from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

# The generated files are tracked in the source checkout. An installed copy of
# the package has no checkout around it, and `parents[2]` there is a directory
# inside the tool's virtualenv -- so this is only a repository root when it
# actually looks like one. `source_checkout_root()` is what callers should ask.
_PACKAGE_PARENT = Path(__file__).resolve().parents[2]
REPOSITORY_ROOT = _PACKAGE_PARENT


def source_checkout_root(root: Path = _PACKAGE_PARENT) -> Path | None:
    """The checkout this package was imported from, or None if there is none.

    Drift between the contract and the files generated from it is a question
    only a checkout can answer. Asked from an installed copy it used to name
    two paths inside the virtualenv and report them missing, which reads as a
    broken installation rather than as a question that does not apply.
    """

    if (root / "pyproject.toml").is_file() and (root / "src" / "serverpilot").is_dir():
        return root
    return None


@dataclass(frozen=True)
class AgentTool:
    """One tool of the agent surface.

    ``purpose`` is the gloss the opening sentence gives the tool.  gpu_status
    and gpu_release carry none: the standing rules below spend whole lines on
    both, and glossing them again would buy nothing and cost the budget twice.
    """

    name: str
    parameters: tuple[str, ...]
    purpose: str = ""

    @property
    def signature(self) -> str:
        return f"{self.name}({', '.join(self.parameters)})"

    @property
    def parameter_names(self) -> tuple[str, ...]:
        return tuple(
            name
            for token in self.parameters
            if token != "..."
            for name in token.split("=", 1)[0].rstrip("?").split("|")
        )


AGENT_TOOLS: tuple[AgentTool, ...] = (
    AgentTool("gpu_status", ("task?", "server_id?", "telemetry?", "project?")),
    AgentTool(
        "gpu_apply",
        (
            "task",
            "gpu_count=1",
            "server_group_id?",
            "server_id?",
            "duration_seconds?",
            "min_available_cpu_cores?",
            "min_available_memory_mib?",
            "change?",
            "take_over?",
            "project?",
        ),
        "declares what a task needs once its job is ready to start (task=what this work is, stable across restarts)",
    ),
    AgentTool(
        "gpu_queue",
        ("jobs", "replace?", "project?"),
        "hands over commands to run unattended, each when its cards are free",
    ),
    AgentTool("gpu_release", ("task|lease_id", "gpu_ids?", "outcome=completed", "project?")),
)

@dataclass(frozen=True)
class CardStatus:
    """One word for a card's state, the same for agents and for the App."""

    token: str
    label: str
    states: tuple[str, ...]


# Every internal state lands in exactly one row, and both surfaces read this
# table. A card once had five names across the App and MCP, and an agent read
# an unexplained KEEPALIVE as somebody's job. Whatever is exposed here is
# contract: a token nobody defined is a token somebody will misread.
CARD_STATUSES: tuple[CardStatus, ...] = (
    CardStatus("free", "空闲", ("AVAILABLE", "KEEPALIVE")),
    CardStatus("in_use", "运行中", ("RUNNING_MANAGED",)),
    CardStatus("held_idle", "已分配未运行", ("HELD", "LEASED_IDLE")),
    CardStatus("foreign", "外部进程", ("BUSY_UNMANAGED",)),
    CardStatus("conflict", "归属冲突", ("CONFLICT", "ORPHANED_BUSY")),
    CardStatus("unknown", "数据过期", ("UNKNOWN_STALE", "UNKNOWN_RECOVERING")),
    CardStatus("fault", "异常", ("UNHEALTHY", "ERROR", "MAINTENANCE")),
    CardStatus("provider", "调度器管理", ("SCHEDULER_MANAGED",)),
)
CARD_STATUS_BY_STATE = {
    state: status.token for status in CARD_STATUSES for state in status.states
}

# Prose names the size of the surface in words, so the word is derived instead
# of typed: a sixth tool has to change this sentence rather than survive it.
_COUNT_WORDS = ("", "One", "Two", "Three", "Four", "Five", "Six", "Seven")

STANDING_RULES: tuple[str, ...] = (
    "Work in this order: prepare code, data and environment first, which needs no cards; gpu_status(); gpu_apply(task, gpu_count) when the GPU job is ready to launch; enter servers[] and start it at once; while it runs, gpu_status(task) within heartbeat_within_seconds; gpu_release(task, outcome) when it ends.",
    "Every reply has ok. ok=false carries error{code,message,retryable,retry_after_seconds?,next?,details?}: an answer to act on. Follow error.next when present; next.human is a step only a person can take, so tell the user and stop retrying. Pass project (your workspace or repo name) on every call when your client gives no project root.",
    "Apply only to start a GPU job now, never to reserve cards while coding, setting up or debugging: cards that run nothing are kept from everyone else. If your next run will not start soon, gpu_release and apply again when it is ready. gpu_apply gives cards now or says why; it never waits. gpu_count comes from your launch config, never from free capacity. Choose server_group_id for grouped hosts; add server_id only when the work must run on that one server (its data or container lives there): only its cards are given, so no_capacity until it has them. Pass min_available_cpu_cores or min_available_memory_mib when host headroom matters. To wait, repeat it after retry_after_seconds; eta=null means no honest estimate. Repeating it is always safe: it returns your entry after a restart (and keeps idle cards where keepalive is off). change=true grows or shrinks the task, and a running process cannot see added cards. Sessions of one project share its tasks; take_over=true takes one from before sessions, never another project's. duration_seconds is required on clusters, whose jobs end at that limit.",
    "Use gpu_queue for runs nobody will watch: each job {task, command, gpu_count, max_gpus?, duration_seconds?, after?, retries?, server_group_id?, server_id?, cwd?} waits its turn, runs under bash -l in cwd with CUDA_VISIBLE_DEVICES, SERVERPILOT_GPU_COUNT and SERVERPILOT_PROGRESS_FILE set (activate conda in the command itself; write done/total or 0..1 to $SERVERPILOT_PROGRESS_FILE to report progress), logs to serverpilot-logs/ there, and returns its cards when it exits. Queue independent runs together, not one after another, so they spread over free cards; max_gpus takes up to that many on one server; after names tasks that must succeed first, or the job is skipped; retries reruns a failure. Each server starts its queued jobs itself, in order, so they go on while this machine sleeps or is offline; duration_seconds only estimates start times. Cards a server's queued jobs wait for are kept for them, from gpu_apply too. Before queueing new work or after code/plan changes, check gpu_status() (jobs.active shows each job's command summary) and update stale queued jobs in place with gpu_queue(..., replace=True) or cancel superseded ones with gpu_release(task) — never stack duplicates under new names. gpu_status(task) shows a job's state, command and progress; gpu_release(task) cancels or stops it.",
    "Enter each server in servers[]: ssh, cwd, then set env. cwd is a working directory, never a code repository. Allocation entries require entering the existing provider allocation first: entry.argv opens a terminal; without one, prefix commands with entry.exec_prefix. verified=false means probe before use. Never guess a selector.",
    "gpu_release ends the task, with outcome, when it finishes or fails; gpu_ids returns only some cards. Zero running GPUs alone does not mean a task is finished. On servers with keepalive enabled, idle cards are reclaimed after 10 minutes with no running process and cannot be held by gpu_status or repeating gpu_apply; elsewhere, idle cards beside working ones are reclaimed after 30 minutes, and a wholly idle task after an hour unless you call gpu_status(task); changes reports what happened.",
    "gpu_status() lists free cards, VRAM and host CPU/memory/shm/disk per group, largest_block (one apply's maximum), direct CPU nodes in cpu_nodes (with ssh, cwd and CPU/memory/shm/disk/arch; no lease needed), your tasks in mine, recoverable tasks, and abandoned: other projects' tasks whose holder went quiet with nothing running, which gpu_release(lease_id) frees. Read group notes before first use. gpu_status(server_id) shows one server's host specs, storage, cards and processes. Card status: free (includes ServerPilot's own keepalive hold, stopped before allocation), in_use, held_idle (held, nothing computing), foreign (a process ServerPilot does not own), conflict, unknown (stale data; fails closed), fault, provider.",
    "ServerPilot only coordinates GPUs. Do not use SSH, SQLite, inventory or nvidia-smi to work around it. Non-GPU remote work such as syncing a repository needs no lease.",
)

# What the contract costs an agent is paid every turn, so it stays bounded.
# The bound has moved fifteen times, always because a caller that is not told
# something re-derives it wrongly: per-GPU idle reclaim (or it over-claims),
# lease-scoped telemetry and state=KEEPALIVE named as the token a caller
# actually reads (or it reads a free card's load -- ServerPilot's own hold --
# as taken), grouped capacity and server_group_id (or two 4-GPU hosts
# read as one 8-GPU menu), the five-tool surface, largest_allocatable_block as
# one apply's ceiling, open_leases (a caller that cannot name its lease cannot
# release it, so reclaim read as the mechanism), the busy_gpus status
# vocabulary (or a held card reads as a running one), gpu_status(lease_id=...)
# as the heartbeat (or a quiet phase settles a live claim), and release on
# success rather than only on failure.  One move was not a rule at all: the
# text became English, longer in characters and cheaper in tokens.  Contract
# sentences are never cut to fit this bound; when the contract needs more
# words, this number moves and the reason is written here.
# 4.0 moved it down for the first time, and 4.0.1 again: three tools, and the
# system now does what rules used to ask of agents.
# Then up again for weaker agents, which skipped what the rules only implied:
# the order of calls is written out, next.human names a step only a person can
# take (or such an agent retries a refusal forever), and abandoned tasks are
# named so a new window clears another project's leftovers instead of asking.
# 5.7 moved it up once more: agents applied at the start of a session and then
# spent the hour editing code, so the rules now say to apply only when a job
# is ready to launch and to release between runs that are not about to start.
# Keepalive idle-reclaim hardening moved it to 3200: keepalive servers now
# reclaim idle cards after 10 minutes regardless of heartbeats or repeat applies,
# and callers must be told that upfront instead of assuming heartbeats hold them.
# 5.8 moved it for the job queue, the first tool that waits: an agent not told
# what a queued job gets (its cards in env, its log, its cards back on exit) or
# that independent runs belong in one call would queue a sweep one job at a
# time, the serial use of an eight-card server the queue exists to end.
# Then once more the same day, when the user asked for the queue to be usable
# unattended: a job that must wait for another (after), reruns (retries), the
# login shell its command runs in, and the cards kept for queued jobs, which
# an agent applying without a duration would otherwise read as a broken pool.
# The queue and the ten-minute keepalive reclaim landed together, so the bound
# carries both: 4200. Then 4300 for when a server may be named inside its
# group: told only "server_id must not pin a grouped host", an agent whose data
# lived on one machine took a sibling, gave it back and asked again, eighty
# times over twenty-five hours. Then 4400 for explicit project passing on
# shared rootless MCP processes: without it an agent deadlocked on gpu_status()
# or assumed a cached project across workspaces. Then 4500 for naming
# SERVERPILOT_PROGRESS_FILE so queued jobs can report done/total or 0..1
# progress cleanly without being drowned out by verbose stdout logs. Then 4800
# after live sessions stacked outdated/duplicate queued jobs across code
# revisions: agents now check jobs.active command summaries before queueing and
# update stale queued jobs in place with replace=True or cancel them first.
# Then 5050 to name cpu_nodes, host compute/storage facts (CPU/memory/shm/disk/
# arch/VRAM) in gpu_status(), and optional CPU/memory filters on gpu_apply, so
# agents know direct CPU nodes need no lease and can filter GPU hosts by headroom.
MCP_INSTRUCTION_BUDGET_CHARS = 5050

POLICY_TITLE = "# ServerPilot — Agent MCP Rules"
POLICY_INTRO = "Use the local `serverpilot` MCP."
# The one sentence the installed rules say and the runtime instructions do
# not.  Installed rules are read where a client is being set up, so they can
# afford to say where the work this surface does not cover happens; the
# runtime text pays for every word in every turn.
POLICY_SURFACE_NOTE = (
    "tools are the whole MCP surface; server deletion and other lifecycle work "
    "happen in the app or through REST."
)

CURSOR_RULE_FRONTMATTER = (
    "---\ndescription: ServerPilot MCP usage — routine GPU allocation\nalwaysApply: true\n---\n"
)
POLICY_BLOCK_MARKERS = ("<!-- SERVERPILOT_GLOBAL_START -->", "<!-- SERVERPILOT_GLOBAL_END -->")


def render_mcp_instructions() -> str:
    """The text the MCP server hands an agent when it connects."""

    surface = "; ".join(f"{tool.name} {tool.purpose}".strip() for tool in AGENT_TOOLS)
    opening = f"{_COUNT_WORDS[len(AGENT_TOOLS)]} tools cover GPU work: {surface}."
    return "\n".join((opening, *STANDING_RULES))


def render_agent_policy() -> str:
    """The same contract as Markdown, for a client's global rules."""

    lines = [POLICY_TITLE, "", POLICY_INTRO, ""]
    for number, tool in enumerate(AGENT_TOOLS, start=1):
        gloss = f" — {tool.purpose}" if tool.purpose else ""
        lines.append(f"{number}. `{tool.signature}`{gloss}")
    surface_word = _COUNT_WORDS[len(AGENT_TOOLS)].lower()
    lines += ["", f"These {surface_word} {POLICY_SURFACE_NOTE}"]
    for rule in STANDING_RULES:
        lines += ["", rule]
    return "\n".join(lines) + "\n"


def render_policy_block(policy: str) -> str:
    start, end = POLICY_BLOCK_MARKERS
    return f"{start}\n{policy.rstrip()}\n{end}\n"


def render_swift_vocabulary() -> str:
    """The card status table for the App, so it cannot name a state differently."""

    lines = [
        "// Generated from src/serverpilot/agent_contract.py. Do not edit.",
        "// `serverpilot mcp policy --check` fails if this drifts from it.",
        "",
        "public enum CardVocabulary {",
        "    public static let labelByState: [String: String] = [",
    ]
    for status in CARD_STATUSES:
        lines += [f'        "{state}": "{status.label}",' for state in status.states]
    lines += [
        "    ]",
        "",
        "    public static func label(forState state: String) -> String {",
        '        labelByState[state] ?? "数据过期"',
        "    }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def generated_agent_files(root: Path = REPOSITORY_ROOT) -> dict[Path, str]:
    """The tracked files that are renderings of this contract, not sources."""

    policy = render_agent_policy()
    return {
        root / "docs" / "AGENT_MCP_policy.en.md": policy,
        root / ".cursor" / "rules" / "serverpilot.mdc": (
            CURSOR_RULE_FRONTMATTER + render_policy_block(policy)
        ),
        root / "desktop" / "ServerPilotCore" / "Sources" / "ServerPilotCore"
        / "CardVocabulary.generated.swift": render_swift_vocabulary(),
    }


def policy_destination(client: str) -> Path | None:
    """The global rule file to edit, or None where the client owns no file."""

    if client == "codex":
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "AGENTS.md"
    if client == "claude":
        return Path.home() / ".claude" / "CLAUDE.md"
    if client in {"antigravity", "gemini"}:
        return Path.home() / ".gemini" / "GEMINI.md"
    return None


def merge_policy_block(existing: str, block: str) -> str:
    """Replace this contract's own block, leaving the rest of the file alone."""

    start, end = POLICY_BLOCK_MARKERS
    count = existing.count(start)
    if count != existing.count(end):
        raise ValueError("existing ServerPilot policy markers are incomplete")
    if count > 1:
        raise ValueError("existing ServerPilot policy markers are duplicated")

    if count:
        begin = existing.find(start)
        finish = existing.find(end)
        if finish < begin:
            raise ValueError("existing ServerPilot policy markers are malformed")
        finish += len(end)
        return existing[:begin].rstrip() + "\n\n" + block.rstrip() + "\n" + existing[finish:].lstrip()
    if not existing.strip():
        return block
    return existing.rstrip() + "\n\n" + block


def install_policy(client: str, policy: str) -> Path:
    """Write this contract's block into one client's global rule file."""

    path = policy_destination(client)
    if path is None:
        raise ValueError(
            f"{client} keeps its rules in its own settings UI; "
            f"use --print --client {client} and paste them there"
        )
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink: {path}")

    mode: int | None = None
    if path.exists():
        path_stat = path.stat()
        if not stat.S_ISREG(path_stat.st_mode):
            raise ValueError(f"refusing to replace non-regular file: {path}")
        mode = stat.S_IMODE(path_stat.st_mode)
        existing = path.read_text(encoding="utf-8")
    else:
        existing = ""
    updated = merge_policy_block(existing, render_policy_block(policy))
    path.parent.mkdir(parents=True, exist_ok=True)
    staged: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            handle.write(updated)
            staged = Path(handle.name)
        if mode is not None:
            staged.chmod(mode)
        if path.is_symlink():
            raise ValueError(f"refusing to replace symlink: {path}")
        os.replace(staged, path)
        staged = None
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    return path

