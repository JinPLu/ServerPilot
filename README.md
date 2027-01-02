<p align="center">
  <img src="desktop/assets/ServerPilot%20Icon.png" width="96" alt="ServerPilot icon">
</p>

<h1 align="center">ServerPilot</h1>

<p align="center">
  <strong>The server console built for AI agents — unify scattered GPUs, coordinate agents, queue overnight runs.</strong><br>
  Multi-Host & Spare GPUs · Agent Sync · Offline Task Queues · Per-Card Standby · Native macOS App
</p>

<p align="center">
  <a href="https://github.com/JinPLu/ServerPilot/blob/master/README.zh-CN.md">简体中文</a> ·
  <a href="#-preview">Preview</a> ·
  <a href="#-key-capabilities">Capabilities</a> ·
  <a href="#-quick-start">Quick Start</a> ·
  <a href="#-boundaries-and-security">Security</a> ·
  <a href="#-documentation">Docs</a>
</p>

<p align="center">
  <a href="https://github.com/JinPLu/ServerPilot/releases"><img src="https://img.shields.io/github/v/release/JinPLu/ServerPilot?label=Release&color=111827" alt="Latest Release"></a>
  <img src="https://img.shields.io/badge/Works%20with-Claude%20Code%20%C2%B7%20Codex%20%C2%B7%20Cursor%20%C2%B7%20Antigravity%20%C2%B7%20Gemini%20%C2%B7%20OpenCode-2563EB" alt="Supported AI Clients">
  <img src="https://img.shields.io/badge/MCP-8%20tools-7C3AED" alt="8 MCP tools">
  <img src="https://img.shields.io/badge/macOS-Native%20Swift%20App-0F172A?logo=apple&logoColor=white" alt="macOS Native App">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <a href="https://github.com/JinPLu/ServerPilot/blob/master/LICENSE"><img src="https://img.shields.io/badge/License-MIT-334155" alt="MIT License"></a>
</p>

<p align="center">
  <img src="docs/assets/serverpilot-workflow-en.png" width="960" alt="ServerPilot turns scattered GPU servers into a coordinated pool for AI agents with real-time human oversight">
</p>

<p align="center"><sub>Conceptual workflow illustration — not a live resource screenshot.</sub></p>

> **Your AI agents already write code and run experiments on their own. Why are you still SSH-hunting spare GPUs across servers and playing traffic cop by hand?**

When your compute is split across bare-metal boxes, spare GPUs, CPU workers, and Slurm clusters—and several coding agents are running in parallel—two headaches hit at once: hunting down which host still has free cards, and keeping parallel windows from colliding on the same GPU or stalling overnight.

**ServerPilot** is a **native macOS server console built for AI agents** (local-only, zero browser UI, zero config forms in the App) connecting the local control plane, an 8-tool MCP server, and a calm macOS desktop view to one committed snapshot:

| Core pillar | How ServerPilot solves it |
| --- | --- |
| **Multi-host & spare GPUs** | Pool bare-metal GPU hosts (zero remote install), CPU-only nodes, and Slurm clusters in one native table—see every free, busy, or standby card at a glance. |
| **Agent collaboration** | 6 major AI clients share one live snapshot and per-project GPU quota, claiming and returning cards cleanly with zero collisions and zero cross-window amnesia. |
| **Overnight task queues** | Submit batches with dependencies (`after`) and retries (`retries`); servers keep running after your Mac closes, and idle hosts automatically pick up waiting jobs. |
| **Per-card standby (keepalive)** | Optional bonus for servers you administer: hold idle cards warm per card, yield only the claimed cards in a blink, restore on release, and never touch outside jobs. |

---

## 🖼️ Preview

*Captured directly from the native macOS SwiftUI app using sanitized demo data (no browser UI).*

### Servers — Multi-host spare GPUs, per-card load & ownership at a glance

<p align="center">
  <img src="docs/assets/screenshot-servers.png" width="960" alt="ServerPilot Servers table showing bare-metal GPUs, spare cards, CPU node, Slurm cluster, per-card dots, and utilization bars">
</p>

- **Every card at a glance:** color-coded per-GPU dots, GPU / VRAM / CPU / RAM / temperature bars, standby indicators, and active task ownership (e.g. `Claude · vision-train`, `OpenCode · ablation-sweep`).
- **Heterogeneous fleets, zero config forms:** mix multi-GPU bare-metal servers (fixed read-only SSH probe, nothing installed remotely), CPU-only nodes, and shared clusters (via local v5 plugins such as `slurm-immediate`). Drop an SSH line in chat and your agent registers the host and saves group environment notes automatically.

### Tasks — Per-server Gantt timeline, live progress & unattended queues

<p align="center">
  <img src="docs/assets/screenshot-tasks.png" width="960" alt="ServerPilot Tasks view showing per-server Gantt timeline, live running progress, and queued jobs">
</p>

- **Offline-ready execution:** queued jobs run sequentially on each server (`~/.serverpilot/queue/`) with `CUDA_VISIBLE_DEVICES`, `SERVERPILOT_GPU_COUNT`, and `SERVERPILOT_PROGRESS_FILE` set automatically; when your Mac reconnects, real start/end times, progress, and exit codes sync back.
- **Human-in-the-loop override:** monitor live progress, inspect 24-hour history, and step in with a safe **Cancel** (never kills a job that already started) or `pidfd`-verified **Stop** only when needed.

---

## ✨ Key Capabilities

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🧩 Multi-Host &amp; Spare GPU Console</h3>
      Unify scattered A800 / RTX 4090 boxes, pure CPU containers, and Slurm clusters into one clean pool. Onboard new machines in one chat sentence with zero App forms and persistent group environment notes.
    </td>
    <td width="50%" valign="top">
      <h3>🤖 Native MCP for 6 AI Clients</h3>
      Works out of the box with <strong>Claude Code, Codex, Cursor, Antigravity, Gemini CLI, and OpenCode V2</strong>. Eight focused tools share one live snapshot and per-project GPU budget—zero collisions, zero cross-window amnesia.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🌙 Unattended Overnight Queues</h3>
      Fill every free card, chain stages with <code>after</code>, recover transient failures with <code>retries</code>, scale flexibly with <code>max_gpus</code>, and let idle servers pull waiting jobs—even while your MacBook is closed.
    </td>
    <td width="50%" valign="top">
      <h3>🐶 Per-Card Standby &amp; Safety Guardrails</h3>
      Hold idle GPUs warm on servers you administer—yielding only claimed cards and restoring on release. Stale telemetry or unmanaged outside processes block allocation automatically; SSH keys and <code>pidfd</code>-verified stops require your explicit confirmation.
    </td>
  </tr>
</table>

### What you actually say to your agent

```text
"Register ssh user@gpu-01 under the training group and verify the connection."
"Give project-a access to the training group, up to 4 GPUs, with overnight queuing enabled."
"Check if training has 2 free GPUs on one host; if busy, queue these 4 ablations overnight with retries=1."
```

---

## 🚀 Quick Start

Requires **macOS**, [Python 3.12+](https://www.python.org/), and [uv](https://docs.astral.sh/uv/).

### 1. Install and start the local backend

```bash
git clone https://github.com/JinPLu/ServerPilot.git
cd ServerPilot
uv tool install --force .
serverpilot daemon install --source-root "$PWD"
serverpilot daemon status
```

The LaunchAgent runs on `http://127.0.0.1:8787`. On macOS, the CLI **is** the backend; the desktop app connects to it.

### 2. Connect your AI agent

Pick your client (`claude`, `codex`, `cursor`, `antigravity`, `gemini`, or `opencode`):

```bash
serverpilot mcp install --client opencode
serverpilot mcp policy --install --client opencode
```

| Client | MCP setup & global rules |
| --- | --- |
| **Claude Code** | `mcp install --client claude` (optional `--allow-tools` to avoid unattended prompts) + `mcp policy --install --client claude` (`~/.claude/CLAUDE.md`) |
| **Codex** | `mcp install --client codex` (`codex mcp add`) + `mcp policy --install --client codex` (`~/.codex/AGENTS.md`) |
| **OpenCode V2** | `mcp install --client opencode` (`~/.config/opencode/opencode.json`, live reload) + `mcp policy --install --client opencode` (`~/.config/opencode/AGENTS.md`) |
| **Cursor** | `mcp install --client cursor` (`~/.cursor/mcp.json`) + `mcp policy --print --client cursor` (paste into User Rules) |
| **Antigravity / Gemini CLI** | `mcp install --client antigravity\|gemini` + `mcp policy --install --client antigravity\|gemini` (shared `~/.gemini/GEMINI.md`) |

### 3. Open the macOS app & register servers

```bash
open "./ServerPilot.app"
```

Hand an SSH address and group name to your agent to register your first host (bare-metal servers only need passwordless `ssh user@host nvidia-smi -L`—nothing to install remotely), approve the SSH fingerprint in chat or the App, and start running.

<details>
<summary><strong>Updating locally, manual MCP config & cluster setup</strong></summary>

- **Full local update (backend + root `ServerPilot.app`, requires Swift toolchain):**
  ```bash
  zsh desktop/update-macos-app.sh
  ```
  Replaces the root `ServerPilot.app` and canonical `uv tool` backend together, restarts both, and verifies running build IDs. See the [upgrade checklist](https://github.com/JinPLu/ServerPilot/blob/master/docs/UPGRADE_CHECKLIST_zh.md) for client reconnect & remote helper steps.
- **Inspect or paste MCP config manually:** run `serverpilot mcp config --client all` (prints exact config/commands without writing files). Reconnect or reload clients after schema upgrades (`Cursor`: Disable → Enable; `Antigravity`: reconnect in **MCP Servers**; `Gemini CLI`: restart & check `/mcp`; `OpenCode`: reloads live or `/reload`).
- **Shared clients without workspace `cwd` / MCP `roots`** (e.g. Antigravity's global MCP running at `/`): pass `project` explicitly on each call rather than hardcoding `SERVERPILOT_PROJECT` globally.
- **Shared clusters (Slurm / LSF / PBS):** do not register as bare metal; attach a local v5 plugin (bundled reference: `slurm-immediate`). See [observation and keepalive](https://github.com/JinPLu/ServerPilot/blob/master/docs/OBSERVATION_zh.md).

</details>

<details>
<summary><strong>Optional keepalive & offline recovery commands</strong></summary>

Keepalive workers run detached from the daemon (`start_new_session=True`), so stopping the daemon leaves them running until reconciled or stopped. When the daemon is down, these recovery commands operate directly without needing the daemon online:

```bash
serverpilot keepalive inspect --endpoint <server-id>   # inspect active keepalive workers
serverpilot keepalive stop --endpoint <server-id>      # stop them and free the cards
serverpilot daemon reclaim                             # reclaim port 8787 if unowned by launchd
```

</details>

---

## 🛡️ Boundaries and Security

- **Single-user loopback trust model:** listens on `127.0.0.1:8787` with **no authentication** (`X-ServerPilot-Actor` is an audit label). Any local process under the same OS user acts as the operator; GPU UUID + endpoint are the resource identity boundaries.
- **Credentials stay local:** ServerPilot reuses your existing SSH credentials and never hands shells, passwords, or private keys to plugins or agents.
- **Fail-closed observations:** bare-metal state comes from a fixed read-only SSH probe, and cluster state from sealed v5 plugins (`info`, `observe`, `apply`, `release`, optional `connect`/`disconnect`). Stale data, errors, or unmanaged processes block allocation locally (assuming a trusted SSH user and trusted local plugin).
- **Explicit human authority:** SSH host-key trust, destructive process stops (`pidfd`-verified), project grants, and revocations always require explicit confirmation.

---

## 📚 Documentation

- **English:** [Agent Operating Contract](https://github.com/JinPLu/ServerPilot/blob/master/docs/AGENT_MCP_policy.en.md) · [Changelog](https://github.com/JinPLu/ServerPilot/blob/master/CHANGELOG.en.md) · [Security](https://github.com/JinPLu/ServerPilot/blob/master/SECURITY.md) · [Contributing](https://github.com/JinPLu/ServerPilot/blob/master/CONTRIBUTING.md) · [Code of Conduct](https://github.com/JinPLu/ServerPilot/blob/master/CODE_OF_CONDUCT.md)
- **中文参考文档：** [Agent / MCP 接入指南](https://github.com/JinPLu/ServerPilot/blob/master/docs/AGENT_MCP_zh.md) · [观测、集群插件与占卡](https://github.com/JinPLu/ServerPilot/blob/master/docs/OBSERVATION_zh.md) · [升级检查清单](https://github.com/JinPLu/ServerPilot/blob/master/docs/UPGRADE_CHECKLIST_zh.md) · [实现与验证状态](https://github.com/JinPLu/ServerPilot/blob/master/docs/IMPLEMENTATION_STATUS_zh.md)

## License

[MIT](https://github.com/JinPLu/ServerPilot/blob/master/LICENSE)
