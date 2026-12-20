# ServerPilot (`serverpilot` package)

- A loopback GPU coordination control plane on this Mac; the GUI, CLI and MCP share one REST and domain layer. ServerPilot runs its own keepalive processes and plugin allocations, and never starts, moves or preempts user workloads, with two exceptions:
  - Queued jobs (approved 2026-11-29; started by the server itself since 2026-12-20). `job_runner.py` hands each job to `queue_runner.py`, a small loop ServerPilot installs on that server under `~/.serverpilot/queue/<server>/`. It runs only while it has work and keeps going while the Mac is away. It starts commands in order, as the SSH login user in a new session, only on the cards given to that server's queue, and records the real end time and exit code. Cancelling sends TERM to the job's own process group and KILL 10 s later, and leaves alone any PID whose boot id or kernel start time differs from launch.
  - When a person returns a task in the App and confirms, `process_stop.py` ends the SSH login user's processes on that task's cards: SIGTERM after an identity check, SIGKILL 10 s later. Inside containers nvidia-smi reports host PIDs, so it matches processes whose `CUDA_VISIBLE_DEVICES` names only that task's cards and that started after the task; anything it cannot identify is left alone.
- `README.md` is the user entry point. Current delivery and gates are recorded only in `docs/IMPLEMENTATION_STATUS_zh.md`. Global MCP setup is in `docs/AGENT_MCP_zh.md`; the MCP instructions are the runtime contract for external agents.
- Source lives in `src/serverpilot/`. `build/`, `dist/`, `*.egg-info/` and `state/` are build output or runtime state. `inventory.yaml` lists static assets and never proves a GPU is available.

## Language

- Language follows the reader. Text only people read is Chinese: the App UI, the Chinese docs (`README.zh-CN.md`, `CHANGELOG.md`, `docs/*_zh.md`) and server text only the App shows, such as card status labels, return outcomes and plugin connection status.
- Everything else is concise, native English: code, comments, logs, CLI output, REST and MCP messages, the agent contract and these instructions. Keep agent-facing text short and exact. REST errors reach agents and the App alike, so they are English; the App maps each error `code` to Chinese in `localizedAPIError` (`BrokerStore.swift`), so add a case there when the App can hit a new code.

## Boundaries

- `service.py` owns scheduling, leases, queues, state and audit; `api.py` composes the interfaces; the persistence contract is `database.py`, `models.py` and `src/serverpilot/migrations/`. CLI operational commands and MCP go through REST. Only local maintenance entry points (`init`, `serve`, `backup`, `restore`, `collect once`) may compose domain services directly, and none may open SQLite directly or copy domain rules.
- `daemon reclaim`, `keepalive inspect` and `keepalive stop` are manual recovery paths for when the control plane is down. They read its database only for endpoint connection facts and do everything else through sealed adapters and read-only collection. They never write the database or copy domain rules, and run only when a person or agent calls them, never as background policy.
- The collector runs only fixed read-only SSH probes on built-in profiles and calls only `observe` on discovered plugins. Plugin protocol v5 verbs by caller: discovery calls `info`; the collector calls `observe`; `service.py` calls `apply` and `release` on allocation and return, when the plugin declares them; the daemon's single connection coordinator calls the optional `connect` and `disconnect`, which manage connections only and never touch allocations or user programs. Plugins never receive a shell, private keys, full commands or the environment. A plugin is a local executable: the call contract is sealed, not its origin.
- GPU UUID and endpoint `id` are identity boundaries; the same IP on different ports never merges. Telemetry or collection errors, unmanaged processes, maintenance and conflicts all fail closed. This is a local check of what collection reports; the SSH user and remote collection entry points are trusted.
- `project_id + task_ref` is a task's stable identity. The agent tool contract and card-status vocabulary have one source, `src/serverpilot/agent_contract.py`. It renders the MCP instructions, `docs/AGENT_MCP_policy.en.md`, `.cursor/rules/serverpilot.mdc` and `CardVocabulary.generated.swift`; the last three are generated, and `serverpilot mcp policy --check` verifies them. Change the contract there and regenerate; never restate it elsewhere. ServerPilot has no browser GUI.
- The control plane has no authentication: `X-ServerPilot-Actor` is an audit label, and every local process of the same user acts as the operator. Non-loopback access, access control, remote runtimes and automatic allocators each need separate approval. The job queue is the one approved, limited to queued commands on direct servers and the loop that starts them.
- Tests and migrations use temporary databases and fake providers and never touch the live `state/`; a migration never overwrites the active database.

## Changes and verification

- Only macOS is maintained: Windows is not in CI and does not gate releases. Existing cross-platform code is not removed proactively.
- Python 3.12; dependency changes update `uv.lock`. Persistence or public-behavior changes update migrations, docs and tests together.
- Run the tests and Ruff closest to the change. Never connect to real GPUs unless the user asks for read-only shadow collection.
- The only desktop app is `ServerPilot.app` at the repository root. Never create, copy or keep a second `ServerPilot*.app` in `dist/`, `build/`, `~/Applications` or anywhere else, and never use numbered copies to avoid overwriting.
- After every desktop change run `zsh desktop/build-macos-app.sh`, which replaces the root `ServerPilot.app` in place, then `zsh desktop/verify-macos-app.sh`, one after the other. Review and launch only that root copy, never an old path or cached copy.
- When the user asks to update the local runtime, run `zsh desktop/update-macos-app.sh`: it replaces the root App and the canonical backend, restarts both and verifies the running build ids and new processes. Building, installing a wrapper or pushing commits alone does not count as an update. `build-macos-app.sh` remains for standalone builds and CI.

## Releases

- Before pushing user-visible changes, note them briefly, by outcome, under `Unreleased` in both `CHANGELOG.md` and `CHANGELOG.en.md`. Tests, internal gates and commit history are not release notes.
- Pushing commits is not a release. Release only when the user explicitly asks and the required checks pass: bump `__version__` in `src/serverpilot/__init__.py` (packaging and the desktop version derive from it), fold both changelogs' `Unreleased` into that version's entry, commit to the approved branch, then create and push the `v{version}` tag. Pushing the tag publishes: `release.yml` checks that the tag matches the version and creates the GitHub Release from the `CHANGELOG.en.md` entry.
- Approved releases go to `master` by default; any other workflow, branch, PR or target needs the user's explicit choice.

<!-- TEAMWORK_PROJECT_START -->
## Teamwork Project Instructions

- Project label: `ServerPilot`.
- Teamwork adds no required project-local workflow or state. It creates no empty directory, schema, or mandatory stage chain. Native host modes stay in charge. Follow this project's normal instructions and invoke a named Skill only when its trigger matches.
- This project's Teamwork context lives under `docs/teamwork/` at the repository root, with `docs/teamwork/README.md` as the reading-side entry point; the global policy's project-context contract owns it, and this block only adds project-specific detail.
<!-- TEAMWORK_PROJECT_END -->
