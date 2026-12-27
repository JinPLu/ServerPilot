# Project Records

Process records for this project. They ship with the repository, so strip internal addresses, accounts, local paths, personal network setup and workload details before writing. Personal network troubleshooting stays local (`.gitignore` excludes it).

Read this index and its links on demand, using `MAINLINE.md` and `DECISIONS.md` if a major direction reopens. Update records only when product decisions or settled boundaries change, and fold live conclusions into the records that rely on them before deleting unused documents.

## Current state

- **Personal agents and the desktop (2026-12-27).** [Mainline](MAINLINE.md) covers one-time instructions, project delegation, the new tool contract and independent agent and native App acceptance. [Current checks](../IMPLEMENTATION_STATUS_zh.md).

- **Desktop and core workflows (2026-12-21, 6.2.2).** Servers is the default. See the [review](records/core-workflow-review.md) for navigation, interrupted returns, history pagination and queue transport.

- **Tasks page (2026-12-21, 6.2.2).** Large queues made the page slow to open and refresh. See the [display decision](plans/task-queue-and-lanes.md) and [measurements](../IMPLEMENTATION_STATUS_zh.md).
- **Language (2026-12-20).** The user asked that everything not meant for people be native English, and agent-facing text clean and concise: "当前项目除了给人类看的，其他部分都要保证用native English，特别是给agent看的要保证上下文干净简洁". The rule is in `AGENTS.md`. REST and MCP messages are English. The App turns error codes into Chinese in `localizedAPIError`. Text only the App shows, such as card status labels, return outcomes and plugin connection status, stays Chinese.
- **Server-side queue (2026-12-20, 6.2.0).** The user was away for about three hours and the Mac was asleep and off the internal network. The queue stalled for that time, and job end times were recorded as the moment the Mac reconnected. The user asked that queueing work offline: "本地可以定时同步信息，但不能依赖". They also asked twice for something simpler.
  - Each server now runs a small loop that starts its jobs in order, and only while it has work. The Mac only places jobs, claims cards and syncs.
  - Backfill and sleep prevention are gone. While the Mac is online, an idle server can take a job that is waiting elsewhere.
  - Not yet tried on a real server. See [plan](plans/server-side-queue.md).
- **6.1.x (12-04 to 12-12).**
  - 6.1.4 makes direct CPU nodes visible and reports the host resources agents schedule against (`cpu_nodes`, `arch`/`shm`/`disk`/`topo` probes, CPU and memory filters on `gpu_apply`).
  - 6.1.3 stops agents stacking queued jobs instead of updating them (`replace=True`, duplicate-command refusal).
  - 6.1.1 applies feedback from a 27-job queue run.
  - 6.1.0 adds an explicit `project` on every MCP tool, plus Antigravity and Gemini CLI installs.
- **6.0.0 (11-29).** Task queue (`gpu_queue`) and per-server lanes. This overturned 4.0's "no queue". See [plan](plans/task-queue-and-lanes.md).
  - Dispatch investigation: `server_id` inside a group was ignored, so tasks whose data lives on one server kept landing on others. The user chose to allow pinning to one server. Evidence is in [status](../IMPLEMENTATION_STATUS_zh.md).
- **5.4–5.7 (11-10 to 11-29).**
  - Returning a task in the App ends its processes, inside containers too, and agents may return tasks other projects abandoned. See [record](records/return-ends-processes-and-agent-cleanup.md).
  - Per-server keepalive targets for GPU, VRAM, memory and CPU. See [record](records/keepalive-target-utilization.md).
  - Keepalive servers reclaim cards that stay idle for 10 minutes. See [record](records/idle-lease-reclaim.md).
  - Alerts were removed at the user's request.
- **4.0–5.3 (10-31 to 11-07).**
  - Agent and App redesign. See [plan](plans/v4-agent-and-app-redesign.md) and [DESIGN_SYSTEM](../DESIGN_SYSTEM.md).
  - UI rounds modeled on Beszel and cc-switch; the second cc-switch round is deferred. See [Beszel](discussions/beszel-reference.md) and [cc-switch](discussions/cc-switch-reference.md).
  - Server groups can be built in the App.
  - The backend LaunchAgent runs at `Standard` priority, because `Background` made updates report it not ready.
- **Allocation providers (from 09-08).** Plugin protocol v5 and shared node observation. See [plugin plan](plans/server-plugin-mechanism.md).
  - Real apply, enter and release flows, and password/TOTP re-authentication, still need a live test allocation. Compute-node login is currently rejected (`auth_failed`).
  - The cluster's "three cards" turned out to be stale observation from an `IDX:N/A` parse error, now fixed.
- **Observation layer.** "Connection failed", often on six servers at once, came from one timeout serving both as the connect timeout and as the budget for the whole probe. Transport moved to SSH connections multiplexed by the daemon. See [plan](plans/observation-layer-and-consolidation.md).
- **Settled boundaries.**
  - Reachability is judged only by the age of `last_success_at`. See [axis split](records/endpoint-monitor-status-axis-split.md) and [single criterion](records/endpoint-reachability-axes-and-single-criterion.md).
  - Container CPU and memory come from the cgroup quota, through `_host_capacity`. See [record](records/endpoint-capacity-authority.md).
  - `_lease_liveness_age_seconds` is the one liveness primitive, and `gpu_status(task)` counts as a heartbeat. Process absence is timed by `absent_since`. App release and automatic reclaim share `_manual_release_verdict`. See [p8908](records/keepalive-workload-collision-p8908.md).
  - The card-status vocabulary and `KEEPALIVE` are defined in `agent_contract.py`. See [record](records/mcp-projection-and-macos-gui-optimization.md).
  - Reviews accepted: [server groups and GPU demand](records/server-groups-and-gpu-demand-review.md) and [scope reduction](records/scope-reduction-review.md), candidate 2 in both.
- **Folded history.** Early `/api/v1`, the `gpu-broker` rename and the 1.x reviews are superseded by `/api/v2`, [DESIGN_SYSTEM](../DESIGN_SYSTEM.md) (which defines the user's term 占卡 for keepalive) and [per-GPU keepalive](records/per-gpu-keepalive-scope.md). One conclusion from them stands: run `build-macos-app.sh` and `verify-macos-app.sh` one after the other, never at the same time on the root `ServerPilot.app`.

## Document index

### discussions/

- [cc-switch reference](discussions/cc-switch-reference.md): why the capacity ring was hard to read and what to borrow. Round one shipped in 5.2.0; round two is deferred.
- [Beszel reference](discussions/beszel-reference.md): where Beszel's calm comes from and which features fit. Shipped in 5.0.0.

### experiments/

- [Impostor daemon holds 8787](experiments/impostor-daemon-holds-8787.md): distinguishing an impostor on port 8787 from a daemon that never started, using `launchctl list`, `lsof` and `/health/ready`.

### plans/

- [Server-side queue](plans/server-side-queue.md): queued jobs keep running while the Mac sleeps or is offline. Chosen 2026-12-20.
- [Task queue and lanes](plans/task-queue-and-lanes.md): ServerPilot starts queued jobs, which spread over free cards. Chosen 2026-11-29.
- [4.0 Agent and App redesign](plans/v4-agent-and-app-redesign.md): decision table, P0 measurements and phases. Merged.
- [Server plugin mechanism](plans/server-plugin-mechanism.md): plugin protocol, the first cluster plugin, and shared node observation.
- [Server groups and GPU demand](plans/server-groups-and-gpu-demand.md): first-class groups, and tasks declaring the GPUs they need. Accepted.
- [Observation layer and consolidation](plans/observation-layer-and-consolidation.md): root cause of "connection failed", SSH multiplexing, and the dead paths removed.
- [Open-source readiness](plans/open-source-readiness-overhaul.md): turning a personal tool into a maintainable open-source project.

### records/

- [Core workflow review](records/core-workflow-review.md) covers server data, task ownership, queue dispatch and safe returns.

- [Keepalive targets per server](records/keepalive-target-utilization.md): user-set GPU, VRAM, memory and CPU targets.
- [Return ends processes](records/return-ends-processes-and-agent-cleanup.md): the user decisions that let ServerPilot stop processes.
- [Idle lease reclaim](records/idle-lease-reclaim.md): two-stage reclaim and keepalive visibility.
- [Keepalive vs workload, p8908](records/keepalive-workload-collision-p8908.md): the liveness primitive, absence timing and the start cooldown.
- [Per-GPU keepalive](records/per-gpu-keepalive-scope.md): keepalive moved from whole servers to single GPUs.
- [Keepalive recovery](records/keepalive-recovery-not-lease-ttl.md): freeing keepalive-held GPUs by explicit command while the control plane is down.
- [Endpoint capacity authority](records/endpoint-capacity-authority.md): `_host_capacity` owns capacity and fails closed.
- [Monitor status axis split](records/endpoint-monitor-status-axis-split.md): reachability separated from operator settings.
- [Reachability criterion](records/endpoint-reachability-axes-and-single-criterion.md): the age of `last_success_at` is the only test.
- [Four core features](records/four-core-product-scope.md): product scope.
- [Scope reduction review](records/scope-reduction-review.md) and [server groups review](records/server-groups-and-gpu-demand-review.md): verdicts.
- [MCP projection and macOS GUI](records/mcp-projection-and-macos-gui-optimization.md): response trimming, the status vocabulary and contrast fixes.
- [macOS design contract audit](records/macos-design-contract-audit.md): accessibility and consistency baseline.
- [1.8.0 open-source review](records/open-source-readiness-review.md).

### guides/

None yet.
