<p align="center">
  <img src="desktop/assets/ServerPilot%20Icon.png" width="96" alt="ServerPilot icon">
</p>

<h1 align="center">ServerPilot</h1>

<p align="center">
  <strong>Agents take their own GPUs. You watch the whole fleet.</strong><br>
  MCP for agents · Native desktop app · Open source
</p>

<p align="center">
  <a href="https://github.com/JinPLu/ServerPilot/blob/master/README.zh-CN.md">中文</a> ·
  <a href="#-what-it-does">What it does</a> ·
  <a href="#-quick-start">Quick start</a> ·
  <a href="#-how-an-agent-uses-it">Agent usage</a> ·
  <a href="#-boundaries-and-security">Boundaries</a> ·
  <a href="#-documentation">Docs</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-2563EB?logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/macOS-native%20App-111827?logo=apple&logoColor=white" alt="Native macOS App">
  <img src="https://img.shields.io/badge/MCP-8%20tools-7C3AED" alt="Eight MCP tools">
  <a href="https://github.com/JinPLu/ServerPilot/blob/master/LICENSE"><img src="https://img.shields.io/badge/license-MIT-334155" alt="MIT License"></a>
</p>

<p align="center">
  <img src="docs/assets/serverpilot-workflow-cartoon.png" width="960" alt="ServerPilot gathers scattered GPUs into a pool agents can coordinate over, with a human watching">
</p>

<p align="center"><sub>Illustration only; not a real resource state or app screen.</sub></p>

> Your agents write code and run experiments on their own. Are you still handing
> them GPUs one card at a time?

To an agent, ServerPilot is an MCP server: inspect cards, take some, queue
unattended runs, and give them back. To you, it is a macOS app showing what
is free, what is busy, whose job is where, and what is failing
across every server you registered. There is no browser UI.

One local user, several servers, several agents. Resource state, requests, and
human correction all read the same committed snapshot from one local control
plane.

| What it gives you | How |
| --- | --- |
| One source of truth | The GUI, the CLI, and MCP all read the daemon's committed snapshot instead of each deriving state. |
| Agent workflows | Agents can register hosts with permission, start interactive work or submit unattended jobs within a shared project budget. |
| A view for humans | Servers, tasks, ownership, and failures, with bounded manual correction when something is wrong. |
| Per-card idle holding | Optional keepalive yields only the card being requested and restores the rest. |

## 🖼️ Desktop app preview

*All screenshots below are rendered from the native macOS app using sanitized demo data.*

### Servers — grouped hosts, per-card load and resource usage
<p align="center">
  <img src="docs/assets/screenshot-servers.png" width="960" alt="ServerPilot Servers table showing per-card load indicators and utilization bars">
</p>

### Tasks — per-server Gantt timeline, live job progress, and unattended queue
<p align="center">
  <img src="docs/assets/screenshot-tasks.png" width="960" alt="ServerPilot Tasks page showing server Gantt timeline, running job progress and queued jobs">
</p>

## ✨ What it does

### 🛰️ Compare servers side by side

The app opens on the Servers table. Server state refreshes on the collection interval you set. Free cards, busy
cards, which task owns what, and collector failures are all visible in the app.
A group has one editable name and a shared working directory. Individual
servers can override that directory. The optional description is for people.
Agents read verified environment and storage details through MCP.

### 🧩 Work across sessions

An agent can take an SSH destination and a group name, check for an existing
entry and register the host. If the server presents an unfamiliar key, verify
the host, port and fingerprint before approving it. A saved host can be
checked again without re-entering it. Removing it leaves remote files intact.

Tell your agent which groups a project may use, its GPU limit, whether it
may queue work and when the grant should expire. The agent sets that scope
for all sessions. In Settings you can review usage and revoke a grant.
Revocation leaves running jobs alone. A server that is offline may still run work it already received.
The App shows pending changes until that server acknowledges them.

Each server with queued work runs a small queue of its own, which ServerPilot
installs under `~/.serverpilot/queue/` and which runs only while there is work
(it needs `python3`). It starts the jobs in order as the SSH login account, with
`CUDA_VISIBLE_DEVICES` and `SERVERPILOT_GPU_COUNT` set and output in
`serverpilot-logs/` under the working directory, records success or failure from
the exit code and starts the next, also while your Mac sleeps or is off the
network; the Mac catches up, with the server's own times, when it is back.
A job can wait for others with `after` and rerun a failure with `retries`.
Independent single-card runs spread over every free card at once; a job
with `max_gpus` takes as many cards as one server has free; a server that runs
out of work takes a job still waiting on another server it may run.
The app's Tasks page draws each server as a Gantt chart, with progress on
running jobs and waiting jobs where the plan puts them. Search jobs that ended
in the last 24 hours by name or project and filter by outcome. Tasks fetches
15 results at a time. Expand an active job to check whether it can continue
offline. The agent manages queue order, commands and logs.

For interactive work the agent gets an SSH destination, working directory,
CUDA selectors and a run reference. Returning idle cards never stops a job.
A request to cancel a wait expires if the command has already started.

### 🛠️ You step in only when something is wrong

While agents work normally you only watch. When ownership looks wrong, a
connection fails, or a hold is left behind, you confirm and correct it: return
a task (ending its processes on those cards), cancel a queued job, or settle a
stale lease.

Stopping a task on a direct server requires `python3` and Linux pidfd support.
If the process cannot be identified safely, the app reports it and leaves it
alone. After an interrupted return, the app keeps the cards assigned until
fresh observations confirm they are idle. It never repeats the stop attempt.

### 🐶 Optional: hold idle GPUs so nobody else takes them

Per-card keepalive can keep confirmed-idle GPUs on standby. When an agent
requests one, only that card is yielded, and it returns to standby after
release. Other cards on the same machine are untouched.

Use it only on servers you administer. It never touches an unknown process or
someone else's running job.

Keepalive workers run detached from the control plane. If the control plane
stops, those GPUs stay occupied until it comes back and reconciles, or until
someone stops them. There is no automatic release on shutdown.

When the control plane is unreachable, these commands put things back. None of
them needs the daemon to be running. They act on the control plane's data
directory:

```bash
serverpilot keepalive inspect --endpoint <server-id>   # what is still holding cards
serverpilot keepalive stop --endpoint <server-id>      # stop it and free them
serverpilot daemon reclaim                             # take port 8787 back
```

`daemon reclaim` only resolves the case where a ServerPilot service answers on
8787 without launchd owning it; when the daemon is properly owned it does
nothing. The port-ownership error names the holding process and its command
line.

## 🚀 Quick start

### 1. 🧰 Start the local control plane

On macOS the CLI **is** the backend. `uv tool install` installs the control
plane the daemon will run; the desktop app is only the GUI. Opening the app
does not start or replace that process.

**macOS**, from source, with [Python 3.12+](https://www.python.org/) and
[uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/JinPLu/ServerPilot.git
cd ServerPilot
uv tool install --force .
serverpilot daemon install --source-root "$PWD"
serverpilot daemon status
```

`daemon install` registers a user LaunchAgent that starts the `uv tool`
install, and is macOS-only.

For later local updates, sync this checkout to the source you want to run, then
use the complete update entry. It also requires the macOS Swift toolchain:

```bash
zsh desktop/update-macos-app.sh
```

This replaces the root `ServerPilot.app` and the canonical backend together,
restarts both, and verifies the running code by content build ID as well as
version. It cleans verified old App copies and requires one freshly launched
root App; a failed restart or mismatch fails the update. Existing data and GPU
workloads are preserved. The script deploys the current checkout; Git syncing
and version/tag releases remain separate actions. See the
[upgrade checklist](https://github.com/JinPLu/ServerPilot/blob/master/docs/UPGRADE_CHECKLIST_zh.md)
(Chinese) for MCP-client and remote-helper follow-up.

Either way it listens on `http://127.0.0.1:8787`.

### 2. 🖥️ Register your GPU servers

Nothing is installed on the GPU servers. ServerPilot reads them with one fixed,
read-only SSH probe, so a server is ready as soon as you can reach it:

```bash
ssh user@host true          # must succeed without a prompt
```

The probe runs in a **non-interactive** SSH session, which is where `PATH`
differs from the one you get logging in by hand. On a GPU host it expects
`nvidia-smi` to be on that `PATH`; a host without it is registered as a CPU-only
machine rather than rejected.

```bash
ssh user@host nvidia-smi -L  # on a GPU host, must list the cards
```

Give your agent the SSH command and group name to register the server.
Your agent handles group creation, names, descriptions, login details and
working directories. Review group membership in the app and delete empty
groups there. Open a server to move it, manage keepalive or remove it. The
confirmation shows which directory the server will use after a move.

A GPU becomes allocatable only after a fresh collection succeeds. Bare metal
uses the built-in `linux` observation profile, a fixed read-only SSH probe;
nothing needs to be installed on the remote host. The full contract is in
[observation and keepalive](https://github.com/JinPLu/ServerPilot/blob/master/docs/OBSERVATION_zh.md) (Chinese).

Do not register a shared cluster (Slurm, LSF, PBS) as bare metal. A local
plugin takes over observation so only your own jobs are registered, and
requests go through that plugin's `apply` / `release`. The bundled
`slurm-immediate` plugin is the reference; there is no separate scheduler
submission surface. See
[observation and keepalive](https://github.com/JinPLu/ServerPilot/blob/master/docs/OBSERVATION_zh.md)
for the contract.

### 3. 🤖 Connect an agent

```bash
serverpilot mcp install --client codex     # or claude, cursor, antigravity, gemini, opencode
serverpilot mcp policy --install --client codex
```

For Claude Code, `mcp install` asks whether agents may call these tools without
stopping for approval, and `--allow-tools` answers yes. Without it, Claude Code
can pause or, in auto mode, refuse a GPU release, which stalls unattended work.
It adds only `mcp__serverpilot` to `~/.claude/settings.json`. Run it again on an
existing install to change your mind. Codex, Cursor, Antigravity, Gemini CLI, and
OpenCode keep their own approval settings, which ServerPilot does not touch.

`serverpilot mcp install` only writes the launch command: Codex and Claude Code
get their `mcp add`, Cursor is merged into `~/.cursor/mcp.json`, Antigravity is
merged into `~/.gemini/antigravity/mcp_config.json` (or
`~/.gemini/config/mcp_config.json` when present/symlinked), Gemini CLI is
merged into `~/.gemini/settings.json`, and OpenCode is merged into
`~/.config/opencode/opencode.json` (under `$XDG_CONFIG_HOME/opencode/opencode.json`
when set, using `mcp.servers`) without disturbing existing servers or other
settings. `serverpilot mcp policy --install` updates the managed block in
`~/.gemini/GEMINI.md` for both Antigravity and Gemini CLI and in
`~/.config/opencode/AGENTS.md` for OpenCode without touching unrelated rules.
Installing does not refresh a client's cached tool list — reconnect or reload the
server (Cursor: Disable → Enable or reload window; Antigravity: refresh/reconnect
in **MCP Servers** or reload; Gemini CLI: restart and check `/mcp`; OpenCode:
reloads live or run `/reload`) so it runs `tools/list` again.

Clients without MCP `roots` or a workspace `cwd` (such as Antigravity's single
global `serverpilot-mcp` running with `cwd=/`) resolve `project` on every call. Pass `project` explicitly in shared clients (each MCP
process gives each project its own session). Set `SERVERPILOT_PROJECT` only for
a single-project configuration.

To paste it yourself, `serverpilot mcp config --client all` prints the
registration without writing anything. The standard block is:

```json
{
  "mcpServers": {
    "serverpilot": {
      "command": "serverpilot-mcp",
      "env": { "SERVERPILOT_URL": "http://127.0.0.1:8787" }
    }
  }
}
```

Full per-client notes are in the
[Agent / MCP guide](https://github.com/JinPLu/ServerPilot/blob/master/docs/AGENT_MCP_zh.md).

## 🤖 How an agent uses it

Ask your agent to check whether a particular group can fit a job on one host.
It can check availability without holding any cards. For interactive work it
should finish preparing the environment before asking for GPUs. For unattended
work it can submit a batch, track delivery and review the server's exit code
and logs after reconnecting.

The [generated MCP contract](docs/AGENT_MCP_policy.en.md) lists the eight tools.
This is a breaking change. Upgrade the local service and MCP together, refresh
the installed rules and reconnect clients. Old tool names are unavailable.

## 🖥️ The desktop app

Review servers, move them between groups and manage keepalive in Servers.
Open a server to review a pending SSH fingerprint from an agent. Confirming it
triggers a fresh check. Use Tasks to follow progress, cancel a wait or stop a
run. Settings shows project usage and grants with a direct revoke action.
The only text inputs are optional searches. For MCP setup, use
`serverpilot mcp config --client all` to inspect client configuration.

### macOS

Install the CLI first — that is the backend. Then open the desktop app to
watch state, ownership, and failures. The app does not run its own control
plane.

```bash
open "./ServerPilot.app"
```

There is no browser UI.

## 🛡️ Boundaries and security

- The queue starts submitted commands under the SSH account. An explicitly
  authorized stop targets the selected attempt or the verified interactive
  processes on that run's cards. The App asks for confirmation. Keepalive starts and stops a per-GPU CUDA process on the remote
  host that keeps that card's GPU utilization and VRAM use, and its share of the
  server's CPU and host memory, at the targets set per server in the App (CPU 0%
  and the rest 85% by default; CPU and host memory are shared out per card and
  given back when other programs need them), and `allocate` stops it before handing the card over. A plugin that declares `apply` / `release` performs the
  matching cluster allocation on request and release.
- Server state comes from fixed collection: the built-in `linux` SSH probe (a
  fixed read-only query, nothing installed on the remote), or a local plugin's
  `observe`. The plugin calling contract is fixed v5 verbs — `info`,
  `observe`, `apply`, `release`, and optional `connect` / `disconnect`. Plugins receive no shell,
  password or private key. See [OBSERVATION_zh.md](https://github.com/JinPLu/ServerPilot/blob/master/docs/OBSERVATION_zh.md).
- Stale collection, connection errors, unknown processes, and resource conflicts
  all refuse allocation locally. That holds for what collection **reports**:
  the SSH user is trusted, and for a delegated cluster the plugin executable is
  trusted. A replaced or malicious plugin that omits compute processes will
  make a card look allocatable.
- The control plane listens on loopback by default. **There is no
  authentication.** `X-ServerPilot-Actor` is an audit label; any local process
  can send it, take the `allocator` role, create endpoints, change keepalive
  policy, claim GPUs, or name another actor and release that actor's leases.
  Local processes under the same user account are not isolated from each other.
  GPU UUID and endpoint are the resource identity boundary.

## 📚 Documentation

In English:

- [Agent operating rules](https://github.com/JinPLu/ServerPilot/blob/master/docs/AGENT_MCP_policy.en.md) — the short contract you
  can paste into an agent's global rules
- [Security](https://github.com/JinPLu/ServerPilot/blob/master/SECURITY.md) · [Contributing](https://github.com/JinPLu/ServerPilot/blob/master/CONTRIBUTING.md) · [Code of conduct](https://github.com/JinPLu/ServerPilot/blob/master/CODE_OF_CONDUCT.md) · [Changelog](https://github.com/JinPLu/ServerPilot/blob/master/CHANGELOG.en.md)

In Chinese:

- [Agent / MCP guide](https://github.com/JinPLu/ServerPilot/blob/master/docs/AGENT_MCP_zh.md)
- [Observation and keepalive](https://github.com/JinPLu/ServerPilot/blob/master/docs/OBSERVATION_zh.md)
- [Upgrade checklist](https://github.com/JinPLu/ServerPilot/blob/master/docs/UPGRADE_CHECKLIST_zh.md)
- [Implementation and verification status](https://github.com/JinPLu/ServerPilot/blob/master/docs/IMPLEMENTATION_STATUS_zh.md)

Reference documentation is currently written in Chinese, and so are the desktop
app and the descriptions an agent reads over MCP. This README, the changelog,
and the agent operating rules are the English surfaces today.

## License

[MIT](https://github.com/JinPLu/ServerPilot/blob/master/LICENSE)
