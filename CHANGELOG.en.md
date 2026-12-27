# Changelog

[中文](CHANGELOG.md)

This changelog records user-visible changes; implementation details belong in Git history.

## 6.2.3 - 2026-12-27

**Upgrade**  This release removes the old MCP tool names. Update the backend and MCP together, run `serverpilot mcp policy --install` and reconnect clients. Use `status` to check existing runs before taking action. Do not resubmit running jobs.

- Agents now handle server and group setup, including descriptions. The app lets you review groups, move servers, manage keepalive and confirm removal without filling out forms.
- Settings shows usage and grants inline. Cluster details focus on tasks and resources. CPU-only hosts omit empty GPU charts.
- Review pending SSH fingerprints directly in server details. Failed rechecks and key changes invalidate the old decision. Switching address formats cannot bypass a stale server or group check.
- Opening job history, changing pages and retrying now load results even if the window's visibility hasn't updated yet.
- Agents can register and verify servers by group name. The App and agents share one host key decision. Renaming a group preserves the target of existing tasks.
- Set allowed groups, concurrent GPUs, queue permission and expiry per project. Sessions share a budget and can resume the same run.
- Reading status no longer renews a lease. Returning idle cards, cancelling a wait and stopping a run are distinct actions. The new eight-tool MCP interface requires refreshing client tools and rules.
- The App keeps its server table and task timeline. Review and revoke grants in Settings. Agents handle queue order and logs. Human notes and agent guides are stored separately.

## 6.2.2 - 2026-12-21

- Tasks loads one page of results at a time. Opening the page, searching and refreshing no longer download a full day of job details. Failed requests can be retried in place.
- If a manual return is interrupted, ServerPilot keeps the cards assigned until the server confirms they are idle. It never repeats the stop attempt. Both stop signals target the same process, and the app explains when identity cannot be verified.
- Large queues and long commands sync without hitting the SSH argument limit. Interrupted transfers can be retried, and cancellations take effect before jobs in the same update can start.

## 6.2.1 - 2026-12-21

- The Tasks page opens and refreshes faster when many jobs have finished. Browse results from the last 24 hours, 15 at a time. Filter by outcome or search by job or project name. Expand a row to see the exit code, command and log path.
- ServerPilot opens on Servers. The separate Overview page is gone. Search, filters and totals cover the same servers, with clearer labels for offline hosts and on-demand clusters. Settings load on demand and can be retried in place.
- The sidebar and menu bar now agree on task counts. The timeline shows all running jobs and previews up to five scheduled starts per server. The full queue remains below. Overdue jobs no longer show an estimated 100%.
- Cancelling a job requires confirmation and targets its ID, so a stale window cannot stop a newer job with the same name. The app checks returns before stopping processes. The queue withholds stop signals when it cannot verify process identity.
- Single-host capacity now accounts for cards reserved for the queue. Pending cluster allocations are visible again. Large queues take less work to query and sync.

## 6.2.0 - 2026-12-20

**Upgrade notes:** Restart each MCP client and run `serverpilot mcp policy --install` after upgrading; the daemon applies the database migration automatically on startup. Servers need `python3` (3.6 or later); jobs the previous version started and that are still running are handed to the server's queue automatically.

- **Servers start their own queued jobs, so the queue keeps going while the Mac sleeps or is off the network.** Each server with queued work runs a small loop that exists only while there is work, starts jobs in order and starts the next when one exits. The Mac syncs progress when it can reach the server, and job start and end times come from the server rather than from when the Mac reconnected. The Tasks page shows when the Mac last heard from a queue.
- **Simpler queue rules.** No more gap filling by declared duration: each server starts its jobs strictly in order, and free cards a server's queued jobs wait for are not given to `gpu_apply`, even with `duration_seconds`, which now only estimates start times. Jobs are placed on a server when submitted; while the Mac is online, a server that runs out of work takes a job still waiting on another server it may run.
- **No more keeping the Mac awake.** The queue no longer depends on the Mac, so `caffeinate` is gone.
- **Agents see why a request failed.** REST and MCP errors now carry their English message instead of a generic "operation not completed"; the App still shows Chinese. `serverpilot doctor` prints in English.

## 6.1.4 - 2026-12-12

**Upgrade notes:** Restart each MCP client and run `serverpilot mcp policy --install` after upgrading to refresh global rule files; the daemon applies the database migration automatically on startup.

- **List direct-connect CPU nodes in MCP, surface host compute/storage specs, and support CPU/memory headroom filtering.** `gpu_status()` now returns `cpu_nodes` for direct CPU-only hosts (with `ssh`, `cwd`, status, CPU/memory totals and availability, container scope, CPU architecture, `/dev/shm`, and workspace/`/tmp` disk availability — no GPU lease required, failing closed when stale). `groups` reports single-host maximum CPU/memory/disk/`/dev/shm` capacity, per-card VRAM, interconnect (`nvlink`/`pcie`), keepalive notice, and delegated `cpu_cores_per_gpu` / `memory_mib_per_gpu`. `gpu_status(server_id)`, `gpu_apply` (`servers[]`), and `gpu_status(task, telemetry=True)` expose host compute/storage facts and GPU `compute_capability` / driver metadata. `gpu_apply` accepts optional `min_available_cpu_cores` and `min_available_memory_mib` filters, and the macOS app now distinguishes direct CPU-only nodes on registration.

## 6.1.3 - 2026-12-11

**Upgrade notes:** Restart each MCP client and run `serverpilot mcp policy --install` after upgrading to refresh global rule files.

- **In-place queued job replacement, cross-call duplicate-command protection, and existing-queue reminders.** `gpu_queue` now accepts `replace=True` to update matching `queued` jobs in place (preserving queue position and downstream `after` chains while refusing to silently kill `running` jobs). Submitting an active project's identical command and target scope under a new task name is refused with `duplicate_command` pointing to the existing job, and queueing new runs surfaces `existing_queued` when earlier queued jobs are still waiting.
- **Visible job commands in `gpu_status` and `outcome="cancelled"` support in `gpu_release`.** `gpu_status()` now includes a single-line command summary, `cwd`, and `duration_seconds` for each entry in `jobs.active`, while `gpu_status(task)` returns the full `command`, `cwd`, `after`, and `retries`. `gpu_release` now accepts `outcome="cancelled"` (avoiding validation failures when cancelling jobs alongside re-queueing), and both `task_already_held` guidance and agent rules now direct agents to inspect, replace in place, or cancel stale queued jobs instead of stacking renamed duplicates.

## 6.1.2 - 2026-12-07

- **Accurate `reserved_for_queue` reporting on keepalive hosts and non-blocking replanning for unpinned queued jobs.** When `gpu_apply` cannot claim a keepalive host because its cards are reserved for queued jobs, it now reports `reserved_for_queue` (with guidance to pass `duration_seconds` to backfill) instead of a misleading `keepalive` exclusion. Explicitly requesting a host that only held an unpinned queued job by tie-breaker now succeeds when another equally free host absorbs the queued job without delay.
- **Visible keepalive cooldown in the desktop App and immediate manual start.** Servers and GPUs in post-release keepalive cooldown now display their remaining cooldown instead of a silent green Idle dot, and explicitly enabling keepalive (or clicking "Start Now") bypasses the automatic 10-minute cooldown immediately.
- **Settle in-flight queued jobs whose server was deleted.** Deleting an unreachable server or checking an in-flight job on a removed server now settles the job cleanly instead of retrying and spamming `daemon.log`.

## 6.1.1 - 2026-12-04

**Upgrade notes:** Run `serverpilot mcp policy --install` after upgrading to refresh global rule files. The database migrates automatically on daemon startup without interrupting running or queued jobs.

- **Honest queued card ranges and unassigned server display.** Queued jobs with `max_gpus > gpu_count` now expose `max_gpus` in MCP responses and display their full range (such as `4–8`) until they claim cards. When `expected_start` is unknown because earlier work declared no duration, speculative placeholder hosts are no longer shown as assigned servers; the UI displays the server group and unassigned state instead (explicitly pinned `server_id` hosts still appear).
- **Accurate Gantt tails for open-ended jobs.** Running jobs without `duration_seconds` now terminate just past "now" with a short fading dashed tail and an undeclared-duration (or live progress) label instead of stretching across the entire 7-hour future horizon; the timeline subtitle notes how many unscheduled queued jobs wait below.
- **Completed-today summary with quick jump and elapsed durations.** The Tasks header now shows today's completed count and batch ratio with a one-click jump to the completed list, ended rows include actual elapsed duration, and the sidebar Tasks badge counts both running and queued jobs.
- **Noise-resistant progress reporting via `$SERVERPILOT_PROGRESS_FILE`.** Jobs launched by `gpu_queue` now receive `SERVERPILOT_PROGRESS_FILE`; writing a single `done/total` (e.g. `1893/2000`), percentage, or `0..1` line updates real-time progress in `gpu_status(task)` and the desktop progress bars without being drowned out by stdout logs.
- **Clearer sidebar group capacity (`free/total`) and status dots.** Server groups in the sidebar now show `free/total` (e.g. `0/20` with a blue busy dot when full, green when cards are free, and red when offline) so full groups no longer look offline or empty.

## 6.1.0 - 2026-12-04

**Upgrade notes:** Restart each MCP client and run `serverpilot mcp policy --install` after upgrading to refresh global rule files.

- **Fixed `project_required` deadlocks and isolated multi-project MCP sessions.** All four MCP tools (`gpu_status`, `gpu_apply`, `gpu_queue`, `gpu_release`) now accept `project` and scope sessions per `(MCP process, project)` — unblocking clients without MCP roots or workspace cwd (such as Antigravity), preventing cross-workspace leakage on shared MCP processes, and returning actionable `error.next` hints.
- **First-class Antigravity and Gemini CLI support.** `serverpilot mcp install`, `mcp config`, and `mcp policy` now configure Antigravity and Gemini CLI directly, safely merging into `~/.gemini/antigravity/mcp_config.json`, `~/.gemini/config/mcp_config.json`, and `~/.gemini/settings.json`, syncing deduplicated rules to `~/.gemini/GEMINI.md`, with updated README and MCP guides.
- **Focused App and CLI surface cleanup.**
  - Removed unused manual GPU claim and manual GPU reassignment UI from the App (keeping overview, server pool, single-server history charts, menu bar popover, task Gantt/release/cancel, keepalive, and Slurm/plugin views), and stripped bundled test fixtures from production `ServerPilot.app`.
  - Removed redundant manual CLI subcommands and legacy `import-servers` / `gpu-broker` compatibility shims, and dropped the unused `prometheus-client` dependency and `UserNotifications` framework link.

## 6.0.0 - 2026-11-29

**Upgrade notes:** This release adds an unattended job queue (expanding MCP to four tools) and makes `server_id` pin a specific host inside a group. Restart each MCP client and run `serverpilot mcp policy --install` after upgrading; the database migrates automatically on daemon startup. ServerPilot runs commands submitted via `gpu_queue` and still touches no other user processes.

- **Unattended job queue (`gpu_queue`).** Submit batches of background jobs to direct servers with `after` dependencies, `retries`, and optional `max_gpus` bounds; jobs run under `bash -l`, write logs to `serverpilot-logs/`, return leases automatically on exit, and recover cleanly across daemon restarts.
- **Server-aware lane scheduling and queue reservation.** Independent jobs spread across free cards with fair project turns and conservative gap filling for duration-declared short jobs; cards needed by queued jobs are reserved so interactive `gpu_apply` requests that cannot finish in time receive `reserved_for_queue`.
- **Tasks Gantt chart and unified typography.** Groups tasks by server with card rings, solid/projected progress bars, dashed queued windows, and one-click stop/cancel controls; unifies type sizes across the Tasks page and keeps bar labels inside chart bounds.
- **Pin a specific server inside a group.** `server_id` now restricts claims and queued jobs to that exact grouped host (ideal when data or containers live on one machine) instead of silently falling back to peers, and rejects mismatched group/server pairs explicitly.
- **Actionable SSH diagnostics and offline probe backoff.** Captures and surfaces real SSH error messages instead of bare exit code 255; servers unreachable for over 30 minutes back off to 5-minute probe intervals and resume normal polling immediately upon recovery.
- **Keep Mac awake while jobs are active.** Holds off idle sleep with `caffeinate` while jobs are queued or running and releases it once the queue drains (closing the lid or shutting down still pauses until wake).

## 5.7.1 - 2026-11-29

- **Keepalive servers no longer let idle leases hold cards at 0% load.** Claiming a GPU stops ServerPilot's keepalive worker on that card; if the lease runs nothing, the host can be shut down for low utilization. On servers with idle keepalive enabled, cards with no observed compute process for 10 minutes (`keepalive_idle_reclaim_seconds`) are now reclaimed unconditionally — neither `gpu_status(task)` heartbeats nor repeating `gpu_apply` can extend them — and `gpu_apply` and the MCP rules state this limit upfront. Servers without keepalive keep the existing 30/60-minute windows and postponement behavior.
- **Keepalive failures are now visible in the App.** Previously, when keepalive was enabled but the remote helper failed to start (for example, after its Python environment was removed), the overview tile and server table still read as idle ("空闲 / —"). The overview, server table row, and server details now call out "占卡异常" in red with the reason, and repeated identical reconcile failures are throttled in the daemon log instead of flooding it every collection cycle.
- **One-command, multi-user keepalive helper installation.** Added `serverpilot keepalive install --endpoint <id> [--python <path>]` and `serverpilot keepalive wrapper`, deploying an ~80 KB helper bundle plus a path-independent POSIX wrapper into each server/group's own `workspace_path` without duplicating virtual environments. If a pinned project venv is deleted, the wrapper falls through automatically and discovers a host Python with a CUDA PyTorch build compatible with the NVIDIA driver.

## 5.7.0 - 2026-11-21

- **Reminders are gone.** The reminders page in the sidebar, the overview's "需要处理" card, the count beside the menu bar icon and system notifications have been removed; the overview's top row now holds capacity and utilization only. The `/api/v2/alerts` routes and the `alerts` field of the state snapshot are removed too, and existing reminder records are deleted on upgrade.
- **Keepalive can keep CPU busy too.** The "占卡目标" menu in a server's details gains "CPU 负载" (0% to 90%), read the way the server table's CPU column is: against the container's CPU quota where there is one, otherwise the whole host. Like memory it is shared out per card, reaching its target when every card on the server is held; a card handed to a task takes its share with it, held cards give way when other programs need the CPU, and nothing is burned while CPU usage cannot be read. It defaults to 0%, so servers keep their current behavior until you raise it on one.
- **GPU utilization no longer drops to 0 while keepalive starts.** Filling host memory used to stall the held card's computing for the 30 seconds to a minute a large memory target took; it no longer does.
- **Agents are told to apply just before using cards.** The MCP rules and `gpu_apply` now say: prepare code, data and environment first, which needs no cards; apply when the job is ready and start it at once; never hold cards while coding or debugging; release when the next run will not start soon, and apply again when it is ready.

## 5.6.0 - 2026-11-15

- **Each server sets the GPU utilization, VRAM use and host memory use its held cards keep up.** A "占卡目标" menu next to the keepalive button in a server's details sets the three separately, 85% each by default. The keepalive pace used to be fixed in code (about 65% on an A800 and only about 43% on a B20Z), VRAM was fixed at 80%, and host memory was not held at all. Now utilization follows its target, corrected every period from the busy time measured; each held card's VRAM is filled to its target, counting what the keepalive process itself uses; and host memory is shared out per card, reaching its target when every card on the server is held. A card handed to a task takes its share with it, held cards give memory back when other programs grow, the kernel ends a keepalive process first when memory runs short, and 0% holds none. On a container server memory is counted against the container's limit, as the App's memory reading is. Changing a target while cards are held stops them, confirms, and holds them again at the new targets. The server's keepalive helper must be upgraded to this release for the settings to apply; an older helper keeps holding cards and ignores them.
- **An agent can see which cards it was given.** Each card `gpu_apply` returns names its model (`name`, as nvidia-smi reports it, such as A800 or RTX 3090) and its total VRAM (`vram_mib`), so on a server with two kinds of card each selector says which it is; `gpu_status(task)` gains `gpus`, one line per model with its count. A cluster's cards have no model until their node has been observed. A cluster task's `gpu_status(task)` used to report 0 cards; it now reports the cards it was given.

## 5.5.0 - 2026-11-11

- **Returning a task also ends its processes on container servers.** There the GPU driver reports the host's PIDs, which the container cannot see, so ServerPilot used to report them as already gone while they kept running. It now ends the login account's processes whose `CUDA_VISIBLE_DEVICES` names only this task's cards and which started after the task did; a process it cannot place is left alone and named with the reason, never reported as gone.
- **An agent can tell "wait" from "never".** Asking for more cards than any server has (when growing, more than the task's own server has left) used to answer "nothing free, try again later", and agents retried it every minute; it now says the most any server can give and is not retryable: a new claim asks a person to change the count, a growing task is told to name another server. A misspelt server id is answered "no such server" by both apply and status instead of reading as a busy fleet.
- **`take_over` no longer opens fresh cards for another project's task of the same name.** It used to fall back to a new claim, handing the agent new cards while the task it meant kept its own; it now refuses, names the project, and hands it to a person. The rules now say take_over reaches only tasks from before sessions.
- **Shrinking a task no longer asks for a restart**; only added cards do. Returning a card by index instead of `gpu_id` now lists the cards the task holds.
- **App actions that wait on a server no longer report failure early.** A claim, the keepalive switch, a reassignment or a release-empty used to get ten seconds, so the app said "提交失败" while the server was still working, and a second click could claim twice; each now waits as long as the server can take. A task being returned cannot be returned a second time.
- **Confirmations say only what will happen.** Returning a task counts only the processes it will end, and lists another account's apart as left running; on a server that stopped answering, release-empty is called settling the record and says the cards cannot be proven empty; deleting such a server says its running tasks are settled with it.
- **Deleting a server that is holding cards asks you to stop keepalive first**, instead of sending you to the tasks page for a lease that is not there. A group's Delete button is greyed out, with the reason, while it still has servers.
- **A server's details show only that server's errors.** A failure elsewhere used to sit in red under the current server until something else succeeded.
- **Smaller fixes:** the history chart no longer flashes "loading" at every minute's refresh; connection management shows "connecting" and its outcome, including a failure; confirming more than 200 reminders at once is sent in batches and a failed confirm is reported; clicking a "task ended" reminder opens the reminders page instead of the tasks page the task has left.

## 5.4.0 - 2026-11-10

- **Returning a task in the App ends its processes.** The confirmation lists the processes running on that task's cards; once confirmed, ServerPilot checks each one is still the process it observed and belongs to the SSH login account, sends SIGTERM, sends SIGKILL to whatever is still running ten seconds later, and reports each result. Other accounts' processes are never ended.
- **Agents can clear tasks another project abandoned.** A task whose holder has gone quiet (ten minutes by default) with nothing running on its cards appears under `abandoned` in `gpu_status()`, and any agent can return it with `gpu_release(lease_id)`; a task still in use, or on a server that does not answer, is handed to a person in the App.
- **The MCP guides weaker agents more clearly.** The rules spell out the order of calls, more refusals carry a next step, a step only a person can take is marked `next.human`, a granted apply says what to do next, and every parameter is described.
- **Server page load is now a 30-second average.** Bars, sorting and each card's square read the same average, so one collection that caught a job mid-step no longer makes a row jump.
- **Squares and bars share one palette.** Green below 80%, yellow from 80% and orange from 95%; the legend gains "full".
- **A tighter server page.** The server column narrows to its addresses, and the room left is shared by the task column and the four metrics, whose bars lengthen, instead of opening a field of blank between two columns; the cards, free and metric columns centre their headers over their values. The task column's hover no longer competes with a whole-row tooltip and appears sooner.
- **A reminder when an agent's task ends or is returned.** Completed, failed, abandoned, run out of time, or cleared by another agent as abandoned: each leaves a "task ended" reminder naming the task, project and cards returned, until you confirm it. A task you return yourself in the App does not.
- **Confirming reminders clears the sidebar count at once,** instead of at the next background check a few seconds later.
- **The menu bar popover is readable in Dark Mode again.**

## 5.3.0 - 2026-11-07

- **Server groups can now be made and filled in the App.** The + beside the server groups heading in the sidebar opens a form where you name the group, tick its servers and confirm its working path; the group's id is generated from its name instead of being typed. Editing a group ticks members in or out, a server in another group moves over, and a server that cannot move, such as one holding a keepalive, is named with the reason while the rest still move. Right-clicking a group in the sidebar edits it or opens group management, and a group with no servers yet is listed too.
- **Clicking a column header, a server row or a button no longer leaves a large blue ring.** The focus ring appears only when moving with Tab while the system's Keyboard navigation setting is on, as in other Mac apps.
- Cluster requests that time out waiting for immediate capacity now report no capacity. Requests that end before their holder starts can be reconciled, allowing the same task to try again instead of remaining unconfirmed indefinitely.

## 5.2.3 - 2026-11-06

- **Keepalive left behind by a failed start is now reclaimed on its own.** When the network was slow, a keepalive could start on the server while ServerPilot believed the start had failed and could not clean it up either, so the card showed as held by a foreign process until someone stepped in. ServerPilot now retries on later collections until it is stopped. It only ever stops a keepalive ServerPilot itself recorded, so other people's jobs are not affected.

## 5.2.2 - 2026-11-05

- **Free cards held by keepalive can be claimed on a slow network.** Stopping keepalive now uses the same established SSH connection as observation, with the same time limit for its preflight, so a slow new connection no longer makes the claim fail.
- **An unreachable keepalive helper no longer asks you to upgrade it.** The error now says the helper could not be reached, that no keepalive was changed, and tells the Agent when to retry. You are asked to upgrade only when the helper actually answers as incompatible.

## 5.2.1 - 2026-11-04

- **Bars on the server page now have colour.** Green below 80%, yellow from 80% and orange from 95%, while red still only means an error. Keepalive and offline readings stay grey. Figures are always dark, so the bar alone carries the colour. CPU now counts as under pressure from 80%, down from 90%.
- **Alerts name the server by its address.** "Unreachable" and "needs signing in again" no longer use an internal ID, so they match the address on the page, and alerts already open update too.

## 5.2.0 - 2026-11-04

- **The interface is now white with hairline edges.** Pages and cards are both white, separated by thin lines, with smaller corner radii and buttons that are no longer capsules, across the App.
- **A tidier page header.** Each page has a slim bar running to the top of the window, which gives the content more room. Page titles drop from 26 to 17, so the large figures outrank them.
- **Free GPUs are now a green ring.** The green arc is what is free, the number sits inside it, and in-use, offline and largest-request counts are written beside it, so no colour needs decoding.
- **Fixed the overview's three cards stacking.** One long alert used to push them into three rows that took most of the window. They now always sit side by side, and a long alert truncates, with the full text on hover.
- **More restrained colour.** Trend lines are now teal, so blue only means low utilization or running and no longer competes with the squares. Status words are grey with a coloured dot, and turn red only on an error.
- **The server page's filter is now a segmented control,** a white block on a grey track that slides when you switch.
- **Type sizes are consistent across the App.** The 10-point size is gone, so small text in charts and sheets is slightly larger.

## 5.1.1 - 2026-11-04

- **Updates no longer falsely report that the daemon did not become ready.** The daemon ran at the lowest priority, so on a busy Mac its first start after an install took 17 seconds, past the 15 seconds the updater waits, even though it came up moments later. App launch and MCP connection use the same wait. It now runs at normal priority and is ready in about 2 seconds in the same test.

## 5.1.0 - 2026-11-04

- **Status and GPU model are back where they were in the server table.**
  - The server column has two lines again: the address, then a coloured dot and a status word, which also says how old the readings are when a host stops answering.
  - The card column names the model under the squares, without the NVIDIA or GeForce prefix; the full name is in the tooltip, and group titles no longer carry it.
  - The task column is back to two lines: the task, then its holder and project.
- **The table header is now a white band.** Every column has an icon and a sort arrow, and the sorted column is tinted and shows its direction.
- **The overview, server and task pages use four type sizes:** 26, 15, 13 and 11. The overview's large figures shrink from 34 to 26 to match the page title, and button text grows from 12 to 13 across the App.

## 5.0.0 - 2026-11-04

- **The server page is calmer and easier to read.**
  - Each server takes one line. The GPU model moves to the group title, and appears after the address only when a group mixes models.
  - Figures sit beside thicker bars, and status joins the task column, so you can see at a glance what each machine is doing.
- **Colours now depend on the metric.**
  - A busy GPU no longer changes colour, since full is what it is for. Memory, host memory and CPU turn yellow or red only near their limits.
  - The main button is dark, and the blue for low utilization is fixed rather than following the system accent colour.
- **Held and offline machines stop demanding attention.** An idle keepalive's readings are pale grey. A server that cannot be reached no longer turns its tile red, and keeps its last readings with how old they are.
- **A new View panel.** Columns, sorting, grouping and bulk removal live here. You can hide columns you do not need and turn on a new GPU temperature column.
- **A simpler overview.** Server tiles keep only the address, the task, each card and a grey trend line. Needs Attention lists only what needs acting on; cards coming free are told by notification and on the alerts page.
- **Waking the Mac no longer reclaims a task.** A card idle when the lid closed could cost its task on the first look after waking, and a cluster allocation could be released the same way. The idle clock now starts over after sleep or a long outage, and only pauses for a brief blip.
- **Reminders are more trustworthy and quieter.**
  - Not knowing no longer counts as recovery.
  - A long-offline server no longer silences its group when other servers free up cards.
  - Offline notices that never fired leave no record.
  - The same reminder notifies at most once in 30 minutes.
- **The App stops claiming what it cannot know.** A failed action no longer reads as a lost connection. When the connection really is down, the overview shows "—" for free cards and utilization, and no longer says there is nothing to handle.
- **The App refreshes less.** Full state is fetched at most every 12 seconds while visible and once a minute while minimized or covered, with an immediate update on return.
- **Standard Mac shortcuts.** Adds ⌘W, ⌘M, ⌘H and ⌘,, and cluster node rows now work from the keyboard.
- **A complete local update command.** It replaces the App and the backend together, restarts both, confirms the new code is running and removes duplicate Apps. Building or installing alone no longer counts as updating.

## 4.2.0 - 2026-11-02

- Fix per-server GPU utilization trends to average all samples in each time interval instead of showing only the last reading.
- **Fixes an issue from 4.1.2: a task's last-seen process time could be wrong.** When a server's clock differed from this machine's, a process started soon after handover might not count as the task's, so the task card's time without a process and the release confirmation could mislead. The check now uses when ServerPilot first saw the process. The value is display only and never affected release or reclaim.
- **A card's square now says how full the card is.** Hollow is free (including keepalive), blue is low utilization, yellow is nearly full (current utilization or memory at 80% or more), and red is an error. A card in use with no reading, such as on a cluster that reports allocation counts but whose compute nodes cannot be observed yet, is grey rather than passing for low. The overview's status chips and a legend at the foot of the server page use the same colours.
- **Server groups are easier to tell apart.** On the server page each group is its own card, and on the overview each group has a divider above it.
- **The overview's GPU utilization chart no longer crowds its text.** Gap durations are summed in the title row, leaving only the line and its scale in the plot.

## 4.1.2 - 2026-11-02

- **Held cards are no longer falsely reported as an ownership conflict.** A probe two seconds or more slower than usual, such as the first connection after a daemon restart, made the same keepalive process look new, turning its card red and unclaimable for a minute or two. The start time was calculated as local time minus the process's age, so the probe's own duration counted against it. It now comes straight from the server, so probe speed no longer matters. A few cards may flash once more on the first collection after upgrading.
- **For plugin authors:** a plugin that emits raw probe output must take process details from `TZ=UTC LC_ALL=C ps -o pid=,user=,lstart=,comm=`, or its processes lose their username and start time. The bundled slurm plugin is updated.

## 4.1.1 - 2026-11-02

- **The sidebar is now the system's own**, so macOS draws its floating, translucent look instead of a flat grey panel.
- **The GPU utilization chart shows a gap for what it is.** While the Mac sleeps or collection stops there are no readings: a grey dashed line joins the two sides and says "未采集 N 小时" (not collected for N hours), with no invented data and no look of a broken chart.

## 4.1.0 - 2026-11-02

- **The App is reorganized the macOS way: quieter and easier to read.** The sidebar is a translucent floating panel that lists server groups directly; page titles sit on a neutral ground and white is kept for cards and tables; a free card is an outline and pressure bars stay grey, so colour only appears where something needs a look.
  - **Overview**: status chips double as filters, above free capacity, the 24-hour utilization of all GPUs, what needs handling, and server tiles by group with per-card state and a one-hour line.
  - **Servers**: a group shows every server rather than four rows; each row has two lines, per-card squares and a GPU line; totals move to the foot of the table; Slurm node states read in Chinese.
  - **Tasks**: one card per task, with those running nothing first, showing who holds it, for how long, and how long it has had no process.
  - **Menu bar**: the icon opens a small overview, and can start a GPU claim.
- Add `GET /api/v2/utilization-trends`, which returns all GPUs over 24 hours and each server over one hour in one read; a collection outage stays empty rather than reading as zero.
- Agent sessions of one project now share its tasks: a coordinator, the sessions it starts, and a restarted session can act directly without taking over, and git worktrees count as the same project.
- `gpu_release` accepts `lease_id` again.
- Several agents connecting at once no longer restart ServerPilot over and over and time out: connecting no longer kills a running background service.
- `serverpilot mcp install --client claude` no longer fails with `missing required argument`.
- `serverpilot mcp install --client claude` can pre-approve ServerPilot's tools, so Claude Code no longer stops to ask or blocks them in auto mode. It stays off unless you choose it.

## 4.0.1 - 2026-10-31

**Before upgrading:** the MCP surface drops from seven tools to three; `gpu_lease`, `gpu_resize`, `gpu_take_over` and `gpu_server` are gone. Restart the daemon and every MCP client after upgrading.

- MCP is now `gpu_status`, `gpu_apply` and `gpu_release`: an agent declares what a task needs, and the same call repeats, recovers, resizes or takes over a task.
- Idle cards beside working ones on a server now return after 30 minutes instead of an hour, without relying on agents to remember.
- Direct servers no longer require a duration; clusters still do.
- Register and update servers with `serverpilot endpoint add` / `update` or the app.
- Only macOS is maintained for now: Windows is no longer supported or tested in CI.

## 4.0.0 - 2026-10-31

**Before upgrading:** the MCP tools are redesigned and the old ones are gone. After upgrading, restart the daemon, restart each MCP client, and run `serverpilot mcp policy --install`. Existing leases are kept, and agents claim them with `gpu_take_over`.

- Routine agent calls are far lighter: a heartbeat went from about 70,000 characters to about 150.
- Each agent session has its own identity and can no longer release another's lease; after a restart it can recover its lease and device selector.
- A running task can add or return cards on its lease, including onto another server. Slurm allocations cannot resize yet.
- When only some cards are busy, an agent can keep the idle ones for up to three reclaim windows; if cards are reclaimed, its next heartbeat says so.
- When cards run out, the answer gives the reason, alternatives, a retry time and an estimate, and says plainly when it has no reliable estimate.
- Closing the window keeps the App in the menu bar with a reminder count, and there is a new reminders page plus system notifications for impacted tasks, server trouble, idle resources and free cards.
- A failed action no longer shows as success, its result stays until dismissed, and one slow response no longer disables everything.
- A card now has one status word across the App and MCP.
- The App has a cleaner layout with larger text, overview cards grouped by server group, and task rows summarised per server.
- The App opens on an overview of what needs attention; the task page shows who holds each task and which cards it uses; clicking a GPU shows its processes and holder.
- `serverpilot lease activate`, `renew`, `bind` and `bind-observed` are gone, and `lease release` takes `--outcome`. The control plane API is now `/api/v2` throughout.

## 3.1.0 - 2026-10-30

**Before upgrading:**
- **Agents must pass `duration_seconds` to `gpu_apply`** (expected task length in seconds); a call without it is rejected. Reconnecting the MCP refreshes the tool description.
- **Local plugins must upgrade to plugin protocol v5**; a plugin still on an older protocol is listed as a discovery failure and is no longer loaded.

- **The desktop app no longer keeps reporting "resource refresh timed out / connection interrupted · showing last data".**
  - Cause: the app reads the resource state every 12 seconds and waits at most 6, but the control plane periodically froze for several seconds up to twenty. Only one thread at a time runs Python in the control plane, and two kinds of waste competed with state reads for that lock. A state read looked up a profile's plugin per server, per GPU and per connection, and every lookup rescanned the local plugin folder and resolved every path -- about 2,500 filesystem calls per read -- so whenever anything else was running, a 0.05-second read took more than 10 seconds. And the keepalive reconciliation after every collection computed a full keepalive summary that collection never read, about a third of the control plane's processing time.
  - Fix: one read or write scans the plugin folder once; outside an operation every lookup still scans live, so a plugin added while the daemon runs is still found. Plugin files are recognised from a single file-status call instead of resolving every path component, and an edited plugin or a retargeted link is still re-probed. Keepalive reconciliation no longer computes the summary; only turning keepalive on or off reads it, after reconciling. Plugin discovery, claims, releases, collection and MCP behaviour are unchanged.
  - Result: filesystem calls per state read went from about 2,500 to 23. Measured locally (one read every 2 seconds, about six times the app's normal load, for 5 minutes): median read time fell from 1.30 s to 0.39 s, reads over 6 s from about 13-15% to none, and the longest from 19.6 s to 5.7 s.
- Add bulk removal to the server list: tick several servers (for example filter to connection failures and select all), confirm once, and they are all removed from ServerPilot; any that fail are named with their reason and stay selected.
- Ordinary servers and plugin compute nodes share GPU, CPU, memory and process observations. Node tables show current resource usage; job accounting stays separate and missing samples include a reason.

- Allocation results now include task ownership, node/device locations, provider deadlines and entry instructions. Unconfirmed releases retain ownership; explicitly enabled connections are maintained automatically. Plugins must upgrade to protocol v5.

- Show host:port in the connection column; sort rows by displayed values, keep missing metrics last, and return each group to the top when sorting changes.
- Show all GPU-partition nodes for Slurm server groups in the existing table, with four visible rows per group and vertical scrolling for additional rows.
- Fix Slurm collection failures on `IDX:N/A`; stale cluster capacity is no longer presented as currently allocatable GPUs.
- The agent contract now says what `state=KEEPALIVE` on a node GPU means: it is ServerPilot's own idle hold, the card counts as available capacity, the hold steps aside when you apply, and its processes and memory are not another caller's work. Agents previously saw only the bare state and a high memory reading, and skipped allocatable cards as if somebody else held them.

## 3.0.0 - 2026-09-03

- **Installing the agent rules is now `serverpilot mcp policy`** instead of a script in the repository. The rule text is rendered from one source inside the package rather than hand-copied into six places. `--check` only means something inside a source checkout, and says so plainly when run from an installed copy.
- **Nothing needs to be installed on a GPU server any more.** The published `serverpilot-collect` command is gone. Observation had already become one fixed read-only SSH probe, and no configuration could make ServerPilot invoke a collector on the remote host, so the command shipped but could never be called. Hosts that already have it can uninstall it, and upgrading the control plane no longer means matching versions on every server.
- **The database no longer only grows.** Beyond collection history, audit records, replay keys, resolved alerts and process sightings accumulated for the life of the install. Each kind now has a retention window (telemetry and replay keys one day, audit records 30 days, resolved alerts and process sightings seven), applied by the hourly pass that already ran, and freed space is returned to the disk once enough of the file is unused. **Audit history is therefore kept for 30 days.**
- **Servers no longer report a connection failure at the slightest disturbance, and no longer fail six at a time.** One timeout was serving as both the SSH connect limit and the limit for the whole observation. A successful observation measured 2.3-2.9 seconds on average and up to 12.8 at the tail, against a budget of 8, so any network wobble pushed every host over the same line at once. Connecting and running the remote command now have separate budgets, collection reuses a persistent SSH connection (nothing is installed on the servers), and each server is probed on its own schedule. Measured on the same machine: one observation went from 2.3-2.9 seconds to 0.5-0.9, and the worst case from 12.8 seconds to 1.0.
- **A server that recovers is shown as online immediately, instead of a minute later.** Three consecutive failures used to stop probing that server for 60 seconds, during which it kept reporting a connection failure even after it was fixed.
- **One server's trouble no longer becomes every server's trouble.** All servers shared one collection pass and one deadline, so a stall anywhere failed all of them together. Each server now has its own clock. A server whose settings cannot be read is likewise only its own problem, instead of silently stopping the whole collection pass.
- **A failed connection now says what actually failed** - authentication, a changed host key, a refused connection, an unreachable network, a name that does not resolve, a remote command that ran too long, a plugin failure - rather than one undifferentiated "connection failed".
- **One way to observe a server, instead of three.** `linux-nvidia`, `linux-host` and `server-script-v1` are replaced by `linux`. The probe already worked out for itself whether a machine has NVIDIA cards, so the choice only gave people a way to register a server that connects but reports no GPUs. Registered servers migrate automatically, and plugins for shared clusters are unaffected.
- **The log can be read.** The daemon log now carries a UTC timestamp, the process id and the server it is about, and rotates. It used to be one ever-growing file with no timestamps at all.
- **Only one daemon can run on a machine.** Two installations could claim the same port and restart each other indefinitely, and a retired startup item was only unloaded rather than removed, so it came back at the next login to claim the port again.
- **A server can no longer be "disabled" or "paused".** Nothing could put a server into either state — the methods that wrote them were gone — yet the app and MCP still carried the vocabulary. `monitor.status` and `gpu.state` no longer include `DISABLED` or `DRAINING`, and the three database columns that never changed are dropped. Nothing on screen looks different, because neither state was reachable.
- **One claim, one record.** Claiming used to write a request row first and issue a lease from it, so one act had two identities. That row existed for a queue, and across every request row this install ever wrote, not one was ever queued. The task name, purpose, constraints and duration now live on the lease itself, and the request table goes, taking `GET/POST /api/v1/requests`, `POST /api/v1/requests/{id}/cancel`, the `serverpilot request` command group, and the `GET /metrics` endpoint nobody read with it. The audit history is kept.
- **`no_capacity` now says what stood in the way.** It used to be one sentence. It now carries a count per reason — held by another lease, held by occupancy, telemetry too old, and so on.
- **The Usage page loses a tile that was always zero.** "Requested" counted queued requests, and nothing was ever queued.
- **The Windows desktop app is gone.** It lagged the macOS app (no reassignment, no clearing an idle hold) and never managed the daemon's lifecycle; the CLI and MCP keep working on Windows.

## 2.4.0 - 2026-08-31

- A card that is running a job is no longer read as empty because one collection failed to list its processes. On a containerized server nvidia-smi sometimes cannot see its own compute processes, and that single reading used to be enough.
- A staged job's gap between two batches of work no longer costs it its cards. gpu_status(lease_id=…) now doubles as the holder's heartbeat, so agents need change nothing. While something in the claim is still running, cards it does not use are returned one by one as before; when nothing is running anywhere, its cards are returned only once the holder has also gone quiet.
- A claim that declared a duration (the CLI and App paths) used to be exempt from observed-idle reclaim entirely. It is now treated like any other claim: cards that stay idle while the holder stays silent past the reclaim window are returned. The declared duration still decides when the lease expires.
- A card does not become claimable the instant its process ends: it waits until a minute of unbroken, healthy collections have all left the process out. A server outage does not count toward that minute — it restarts it, rather than waiting the process out on its behalf.
- Clearing an idle hold by hand no longer releases a lease whose holder was working moments ago: while a process or heartbeat has been seen recently the request is refused and says how long to wait, or to let the holder release it. ServerPilot's own occupancy holds, and leases on a server that stopped answering, are still reclaimable at once.
- The macOS app now reads releasability from the control plane instead of inferring it from GPU states, and no longer offers a button that would be refused.
- A card gets a ten-minute cooldown after its workload lease is released before occupancy can claim it again.
- The occupancy stop confirmation now says it is a whole-server switch, how many cards it stops together, and that claiming GPUs already frees the cards an agent needs.

## 2.3.0 - 2026-08-31

**The numbers you see are the numbers you can claim, and a card's state reads at a glance.**

- **CPU and memory now show what the machine actually gives this endpoint.** A containerized server reports the whole node's cores and memory, so the interface read "128 cores, 974 GB, 121 free" for an endpoint that only owns 60 cores and 480 GB — sizing parallelism off that number oversubscribes the job. The GUI, MCP, and the allocator now read one resolved figure, labelled as a container quota where it comes from a cgroup budget; CPU and memory requests are admitted against that same budget instead of the node's core count.
- **A network blip no longer makes a healthy server show as unreachable.** A single failed SSH probe used to turn a server red immediately, even one that had reported in seconds earlier; it now takes a sustained silence to call it unreachable. A disabled or draining server is also no longer shown as a connection failure.
- **An agent can now tell "held but idle" apart from "actually running a job."** The MCP status values existed in code but were never explained in words, so an agent could see a card was held but not whether anything was computing on it.

## 2.2.0 - 2026-08-29

**Cards can be claimed, released, and deleted, and the interface stops stalling.**

- **A server that stopped answering no longer blocks an apply.** The cards it held itself still counted as reclaimable capacity, so an apply picked that host, spent its whole budget on an SSH timeout and failed, while other machines in the group had free cards all along.
- **A server you can no longer reach can now be deleted, and the cards it holds released.** Releasing required a successful collection and deleting required the leases released first — both asking a machine that no longer exists for proof, so the cards stayed locked in the ledger forever. The release is recorded as "server unreachable; operator settled the ledger". A host that still answers is refused exactly as before.
- **The interface and the CLI no longer stall on a cycle.** Every collection cycle restarted a batch of subprocesses to ask each plugin what it was, enough to stop the whole service for a second or two. The server list went from 1.7s to 0.05s.
- **A multi-card apply is no longer killed by a 20-second timeout.** The wait is now the server's real budget rather than a guess from the card count, and applies pinned to different hosts or groups no longer block each other.
- **Registering a server now connects to it on the spot and tells you what happened.** Registration used to be a database write that answered "added", so a host that can never connect was first reported as a new server and then became an unexplained red row. It now says plainly: connected and how many cards were found, or not connected and why.
- **An agent can now register a server into a group, and pick the right observation profile.** `gpu_add_server` / `gpu_update_server` did not accept `server_group_id`, so a server registered through them could never be selected; the default profile also named the most special case, which connects to an ordinary machine and reports no cards.
- **The state page no longer claims occupancy is running when it cannot see the card.** It used to replay the last recorded "running"; it now says that a card it cannot see cannot confirm what is on it.
- **Clearing an "idle" hold now tells you when those cards last ran a compute process.** A job between two batches looks exactly like one that has ended, and clearing the wrong lease wedges its cards. Only processes started after you took the cards count; the judgement stays yours.
- **A lease's telemetry reflects only the load during your own hold.** The ten-minute average used to start before the claim, so sizing a batch from it meant sizing it against someone else's work.
- **Deleted servers and released tasks no longer leave warnings behind.** 21 of the 23 live warnings pointed at resources that no longer existed, burying the ones that mattered.
- **Re-registering a machine on a new port no longer lets two registrations hold the same card.** The registration that can still see the card keeps it; the old one steps aside.
- **The two server-management tools can finally be called the way they are documented.** They demanded three parameters the instructions never mention, so following the documentation could only fail. The CLI also receives the structured detail behind a failure now, such as the list of groups to choose from.

## 2.1.0 - 2026-08-28

**Upgrading once now finishes the job: macOS carries a single backend, a reinstall moves the running control plane onto it, and a release is one pushed tag.**

- **The macOS app no longer carries a second backend; installing the CLI is installing the backend.** The app used to bundle a whole Python runtime, and opening it pinned the background service to that copy. `uv tool install --force .` then replaced the package on disk while the running process stayed on the app's older code, so a backend change survived any number of reinstalls. The app is now only the interface. **If you never installed the CLI separately**, the app names the command to run rather than quietly failing to start. Building the app also drops from minutes to seconds.
- **A reinstall now moves the running control plane onto the new version.** Deciding whether a process was stale relied on a hand-maintained capability list, so the same version number could sit in front of an older process indefinitely with nothing to show for it. A version or capability mismatch now restarts it.
- **MCP says so when it reaches a control plane that has not been restarted.** A new tool hitting an older API used to return an ordinary HTTP error that gave no hint an upgrade was pending. It now names both versions, the missing capabilities, and the restart.
- **Releasing is one pushed tag.** Pushing the tag creates the GitHub Release, and the Windows archive is uploaded as before. If the version has been bumped and the changelog entry sealed but the tag is missing, CI now fails and names the next step — `2.0.0` sat in exactly that state: commits pushed, CI green, no tag and no release, with nothing to catch it.
- **`serverpilot doctor` lists the versions in play.** Control plane, local CLI, MCP entry point, and each server's collector, and it names the next step — restart the control plane, or reinstall the collector on a specific machine — when they disagree. That was previously a per-machine guess.
- **The server collection entry point reports its own version.** An older script that omits the field keeps working, so a partially upgraded fleet does not start refusing allocations.
- **A local plugin on the wrong contract no longer disappears without a word.** A plugin still on the old protocol was skipped during discovery and looked simply absent; it now surfaces as an explicit error in `doctor`.
- **History charts stop drawing the same card twice.** A server whose GPUs changed — a rebuilt container, for instance — leaves the old cards in the database, and history returned them too, so an eight-card machine drew sixteen lines and every card appeared twice in the legend. History now returns only the cards currently on the machine, and a line with no data in the selected window no longer takes a legend slot.
- **The server detail sheet is no longer sparse and over-tall.** The group card stacked every field into one column and left most of the width empty; it now fills the width with the same layout the host card uses, with long paths and notes on their own rows.
- **Two easily confused card counts were renamed.** "At most 4 cards" and "per-lease ceiling 8 cards" used to sit side by side and read as a contradiction. They are now the number available on this machine right now (which moves) and the ceiling one apply can reach (which does not); when they agree only one is shown, and an unknown ceiling is left blank rather than invented.
- **An upgrade checklist collects the steps that cannot be automated.** Confirming the control-plane process actually changed version, reconnecting MCP in the client so the tool list refreshes, reinstalling the agent policy, and upgrading the collection entry point and occupancy helper on each server.
- **When the local control plane is up, `serverpilot daemon status` reports it live instead of following a system proxy or `HTTP_PROXY` into a false dead state.** CLI, MCP, and the Windows desktop bridge no longer send 127.0.0.1 through an environment or OS HTTP proxy. On macOS, Python still reads the System Configuration proxy when the process has no proxy variables; those probes used to go through it, so curl could succeed while the CLI said the service was down.
- **`gpu_status(server_id=…)` no longer includes groups you did not ask about, and no longer reports those groups as a 0-card ceiling.** The rule that a group without per-card inventory must still appear was also matching groups that were only out of scope for this call; an empty member set then aggregated the one-apply limit to 0, so an agent or the desktop would treat a cluster with free cards as empty. A delegated cluster still appears when the query is not narrowed — it has a member, just not per-card rows. A direct group that is genuinely full still reports `largest_allocatable_block` 0.

## 2.0.0 - 2026-08-28

**Source is now the daily product: a local daemon, the desktop apps, and five MCP tools. The browser UI and the scheduler/planning surfaces are gone; the claim loop you were using is not. And there is one kind of cluster — a plugin-adapted cluster is no longer a parallel concept, so the same experiment can finally be compared across both.**

- **Routine MCP apply is `gpu_apply(server_group_id?, server_id?, gpu_count=1, task?)`.** `gpu_count` is exact job parallelism from the launch script or config. The safe default is 1. It is never inferred from free capacity — a one-card job on an eight-card machine therefore takes one card.
- **`gpu_status` projects allocatable capacity group → server → SKU (`name` / `vram_mib` / `total_count` / `available_count`), not one row per free card.**
- **A group carries a workspace plus environment and data/weight notes.** A member inherits that workspace or overrides it. Environment notes are descriptive only — they are not executed or injected.
- **A plugin-adapted cluster (Slurm, for example) appears in `gpu_status` as an ordinary group.** It has its name, shared workspace, GPU model, and SSH, in the same shape as a bare-metal group. There is no parallel `scheduler_servers` bucket. Such a cluster used to be one flat row that dropped the name and workspace you set in the app, so an agent could not even tell what it was called.
- **Every cluster carries the same apply constraints.** Whether a lease ends on release or is killed at a time limit, how long it may run, how many cards one apply can take, how much CPU and memory each card comes with, how long an apply may block, and whether it queues. These used to live only inside plugin source, invisible to the agent — a three-hour training run placed on a cluster with a one-hour limit died at minute 60.
- **The largest block one apply can take and what is left in the pool are two different numbers.** A partition with 27 free cards spread across nodes may not open a single 8-card job when the job must land on one node. When the one-apply ceiling is unknown, the number is withheld rather than filled in from the remaining total.
- **A routine claim selects a group first, then the scheduler best-fits one host inside it.** A plugin-adapted group can be claimed by group as well. `server_id` remains available for ungrouped hosts.
- **External scheduler submission (targets, jobs, transfers, and their MCP tools), generic resource planning, workload-profile presets, and every `/ui` browser page are gone.** Those were never the path an agent used to take cards; `gpu_status → gpu_apply → gpu_release` remains. A Slurm-style cluster is adapted through a local plugin (bundled `slurm-immediate`) instead of a parallel scheduler codebase.
- **Routine MCP is exactly five tools.** The three above, plus `gpu_add_server` and `gpu_update_server`. Deleting a server stays in the app and REST; it is not an MCP tool, and it refuses while that server holds active leases.
- **There is no browser UI.** Humans watch state, correct ownership, and remove servers in the macOS or Windows app, still from the same local snapshot.
- **The desktop app no longer shows a plugin cluster as a CPU node, and its group heading no longer reads "no GPU".** It reads as on-demand with the one-apply ceiling, and the detail sheet shows the apply constraints, including the lease time limit.
- **The desktop detail sheet stopped repeating itself.** The host card keeps only facts the table row leaves out, group name and workspace each appear once, and the history panel draws a single shared GPU colour legend instead of one per chart.
- **Plugin authors: the plugin contract is `schema_version 3`, and a plugin still on v2 is not discovered.** `info` must declare `limits`. The bundled `slurm-immediate` is on v3.

## 1.9.1 - 2026-08-27

**ServerPilot 1.9.1 makes the new MCP entry panel work on an ordinary installation.**

- **The Settings page finds the MCP entry after `uv tool install`.** That is the ordinary macOS layout. The lookup followed the interpreter symlink before looking beside it, which walks out of the directory that holds `serverpilot-mcp` and into the base interpreter's own. The daemon runs from launchd with no PATH of its own, so nothing else could find it either.
- **Backing up the database works on Windows.** Each SQLite connection is now closed before the finished copy is published, instead of being left open by a context manager that only ends the transaction — Windows refuses to replace a file that still has a handle. The copy is flushed through a writable handle: Windows cannot fsync a file opened only for reading, so after the connections were closed the backup still failed there while working everywhere else.
- **A Slurm submission that really went through is no longer reported as a failure.** `sbatch` does not drain its stdin on the paths where it exits early, which killed the process feeding it the script and turned that signal into the pipeline's exit status. Its own verdict was lost: a quota refusal or a bad partition arrived as a meaningless 141, and a job that had actually been accepted was left running with nothing here pointing at it.
- **The `mcpServers` block you copy out of the App shows the executable path as it is.** It no longer escapes every slash into `\/`.
- **A GPU row that marks itself unavailable while its own status text still claims the card is free is rejected again.** Keying that check on the state code alone let the contradiction through whenever the state was something other than allocatable.

## 1.9.0 - 2026-08-27

**ServerPilot 1.9.0 lets an agent reach it from a Windows machine and read everything it says, and stops the allocator breaking up your fleet one card at a time.**

- **Connecting an agent is one command.** `serverpilot mcp install --client codex|claude|cursor` registers through each client's own mechanism, and merges into `~/.cursor/mcp.json` without disturbing servers already there. `serverpilot mcp config` prints the registration instead of writing it, and the README and agent guide now carry the standard `mcpServers` block.
- **The desktop app Settings page now shows this installation's MCP entry as an absolute path and a pasteable `mcpServers` block.** You can copy them into Codex, Claude, or Cursor without reconstructing the command. If the executable is missing, the same panel says so and tells you how to install it.
- **The Windows archive ships `serverpilot-mcp.exe` next to the app.** The download previously contained only the GUI, so there was no MCP entry point on the machine at all and the documented registration commands only ever worked from a source install.
- **The MCP instructions, the three tool descriptions, and every value ServerPilot sends back are English.** An allocatable card reports `available`; a busy one reports why in a stable code such as `running`, `held_idle`, or `busy_unmanaged`. The desktop app stays in Chinese — the two are separate surfaces now, so changing one no longer disturbs the other.
- **`gpu_apply` takes the server with the fewest free GPUs that can still serve the whole request, and one lease always lands on a single machine.** This is the difference between a fleet that keeps working and one that fills with holes: cards used to be taken in alphabetical server order, so a single-card request landed on the first eight-GPU machine, and a few of those left nothing able to start an eight-GPU run. An eight-GPU request could also come back as 5+3 across two machines — useless for a single-node job, while holding all eight away from someone who could use them.
- **`no_capacity` comes back as data rather than an error string.** An agent can tell a full fleet from a broken connection instead of retrying an answer. Releasing a lease that is already released confirms it instead of failing.
- **Shared scheduler clusters register through a local plugin instead of as bare metal.** The plugin registers only the cards in your own jobs; `gpu_status` reports cluster headroom as `scheduler_servers` before you request anything, real GPU identities appear after, and idle reclaim cancels the job. A Slurm reference plugin, `slurm-immediate`, ships with the package.
- **A cluster that refused you no longer looks like a cluster that is merely full.** A quota refusal, an unreachable scheduler, or a broken plugin reaches you as a failure with its reason, instead of `no_capacity` for an agent to wait out.
- **Two ways a cluster job could be left running are fixed.** ServerPilot no longer asks a plugin to allocate again after the cards are already assigned, and on a lease spanning several machines every job is now recorded, so releasing leaves nothing behind. Requesting or releasing cluster resources also no longer blocks everything else — other local work previously waited up to a minute.
- **A cluster job ServerPilot could not cancel while reclaiming an idle lease is now recorded in the audit trail.** It used to vanish silently, leaving the job running against your quota with nothing here pointing at it. Releasing a lease yourself still refuses outright rather than reporting a success it did not achieve.
- **When the control plane is unreachable, `serverpilot keepalive inspect` and `serverpilot keepalive stop` report and stop the workers still holding cards, and `serverpilot daemon reclaim` takes the port back.** None of them needs the daemon running. The port-ownership error now names the process holding it and its command line instead of only saying the port is foreign.
- **The MCP handshake reports ServerPilot's own version rather than the MCP SDK's.** Each tool declares its effect, so a client can tell a read from a lease mutation instead of gating all three the same way.
- **The standalone Windows app can create its database again.** The packaged build was dropping the migration scripts, which left a source deployment as the only working option.
- **A release stops a wheel that installs cleanly and only breaks on first use.** The build fails when the tag and the package version disagree, or when the wheel is missing its migration scripts or arrives with a bundled plugin that is not executable — a plugin without that bit is invisible to discovery rather than failing loudly.
- **`serverpilot --version` exists.**
- **The security documentation matches the implementation.** The control plane has no authentication, ServerPilot manages its own occupancy processes and plugin-side allocations but never your workloads, and fail-closed admission trusts the SSH user and the remote collector. Keepalive workers keep holding GPUs after the control plane stops, until it returns and reconciles or someone stops them on the server.
- **A slow or hanging local daemon call no longer stalls every other MCP tool on the same connection.** Each tool now advertises a real input schema instead of free-form arguments.

## 1.8.0 - 2026-08-24

**ServerPilot 1.8.0 publishes telemetry only where the occupancy belongs to the caller: a free card reports capacity, and your own lease reports per-GPU utilisation and the card lagging behind.**

- **`gpu_status` now answers three questions in three groups.** An allocatable card reports capacity only (model, VRAM, available), a busy card reports who holds it, and telemetry appears only on cards the caller holds. Free cards used to carry telemetry too — and every bit of load observable on a free card comes from ServerPilot's own keepalive hold (80% of VRAM, released only when the card is actually allocated), so a machine with eight free cards read as eight-tenths full and an agent that checked availability against it concluded there was nothing to claim.
- **New `gpu_status(lease_id=…)` returns your own lease.** Per-GPU rolling ten-minute averages and the latest sample, plus a lease summary — average utilisation, the smallest free VRAM across the lease, and on multi-GPU leases the utilisation spread and the card lagging behind. These are the numbers behind "is my job using these cards well, can I raise the batch size, is one card holding the rest back"; a card you held previously fell into the compact `busy_gpus` list with nothing but its task name.
- **`gpu_status` no longer takes `include_busy`.** Busy cards always come back in `busy_gpus` with their task, and your own cards come from `lease_id`. Allocatable cards report a single status instead of exposing keepalive's internal variants. A `gpu_status` response for an eight-GPU machine went from 5,957 to 1,749 bytes.

## 1.7.0 - 2026-08-23

**ServerPilot 1.7.0 turns the servers page back into a table you can compare down a column, with a pressure bar on all four metrics, and makes idle reclaim per GPU.**

- **The servers page is a table again, one 44pt row per machine.** GPU utilisation, VRAM, CPU load and memory are all drawn the same way — a percentage and a bar, equal width, equal weight — so the eye can compare them straight down a column. CPU and memory previously carried a number with no bar, while the sort control still offered to sort by CPU load, which left the resulting order with nothing visible behind it.
- **Narrow windows fold columns from the right instead of switching to a different layout.** The full SSH command is never truncated at any width, and none of the four bars ever folds. `GPU model` drops at 1280 and `project / task` below that; both stay in the row's tooltip and in the detail sheet.
- **Column headers are the sort controls.** Click one to sort by it, click again to reverse, and the active column darkens and carries an arrow. The headers now have accessibility names too, so screen readers no longer meet a row of unnamed buttons.
- **Rows no longer print the absence of a task.** A host with no GPUs shows its core count and total memory where a GPU model would go — that is what that machine actually is.
- **Idle reclaim is now per GPU.** A claim that takes eight cards and uses one returns the other seven individually as each idle window elapses, while the working card keeps its claim. Previously a single running process protected every other GPU in the same claim.
- **CPU cores, total memory, peak temperature, absolute VRAM and the full remote workspace path move into a new "host" card in the detail sheet.** The workspace path could only ever render as `…workspace/tmp/user` in a row, which carries no information; all of it also stays in the row's tooltip.
- **The usage and settings pages now speak the same card language as the servers page.** A group of facts sits in one white card, rows are separated by hairlines instead of each carrying its own fill and border. Usage detail gains a "resource total" card, and settings gains a "data state" card (connection, snapshot freshness and revision, server / GPU / lease counts, and whether resource changes can run).
- **The server detail sheet drops its translucent material for the same plane as every other page.** The per-GPU grid's minimum column width now fits its whole contents, so mid-word truncations like `4 / 8…`, `32 / …` and `task: …` are gone.
- **Turning on the system Increase Contrast setting now actually changes the interface.** Cards gain an outline, hairlines deepen, status colours re-solve to 7:1, and bar tracks darken — applied immediately, with no restart.
- **Settings cards align to the left margin instead of centring in a wide window.** The connection fact no longer claims a live local service while the read-only test fixture is in use.
- **The usage page and the server detail sheet are now readable item by item.** They used to collapse into a single element, leaving screen reader users with one summary sentence and no access to any button or value inside.
- **Status colour is rebuilt as two tiers.** A deep mark tier (`#00832F` / `#B05A00` / `#E40021`) for dots, bars and status words, and a luminous area tier (`#E7F8EB` / `#FFF1E5` / `#FFE7E8`) that carries the brightness. Darkening the whole palette so a small dot could clear contrast on its own had left the green muddy and the amber mustard.
- **The interface drops from three background planes to two (white content over `#E9ECF1`).** The old three differed by only 1.06-1.09 each, which reads as a rendering fault rather than as depth.
- **The type ramp gains a 26pt display step so something can finally lead.** The largest-to-smallest ratio lifts from 1.70 to 2.60, and every numeral is now tabular so columns stop twitching on refresh.
- **Every font size across the interface now comes from a six-step Apple semantic ramp.** Previously 19 sizes including half-pixel steps, so the interface follows the system text size.
- **Settings drops a third "Settings" heading that repeated the sidebar and page title.** The filter control's duplicate label no longer stacks vertically in wide windows.

## 1.6.0 - 2026-08-21

**ServerPilot 1.6.0 cuts about seventy percent of the context an agent spends reading GPU status, and returns idle-but-claimed GPUs to the pool on their own.**

- **Agents spend far less context reading GPU status.** Connection details and the remote working directory are now returned once per server instead of repeated on every GPU, and `gpu_status` also lists busy cards with the task holding each one — so deciding where to place work takes a single call instead of two. On one 8-GPU server that decision path dropped from roughly 21,800 to 6,700 characters.
- **`gpu_status` accepts a `server_id` argument.** It narrows the response to one server.
- **`gpu_release` now echoes the released lease id and its settled state.** An agent holding several leases can confirm them one by one instead of assuming one release finished everything.
- **The desktop App refreshes more cheaply.** It no longer fetches the generic-resource and external-scheduler projections it never displays, cutting the measured state payload from roughly 77,000 to 59,700 characters (-22.4%) per refresh. Everything the interface actually renders — servers, GPUs, leases, resource usage — is byte-for-byte unchanged.
- **Three desktop details now match the design contract.** The server column header uses the `server.rack` icon, the setting reads "data collection interval" (distinct from "refresh", which only re-reads local state), and the usage page's empty state reads "no current resource allocation".
- **Status colors now meet the accessibility floor.** The normal green and caution amber darken to `#339653` and `#AA7C00` (lightness only, hues unchanged), lifting status dots and pressure bars from as low as 1.53 to at least 3.01 against both the content surface and the page background — the WCAG threshold for non-text graphics. The error red already passed and is unchanged.
- **Idle GPUs come back on their own.** When a lease's GPUs show no compute process across observations the collector can actually see, ServerPilot raises a warning first and then releases the lease back into the allocatable pool. An agent that forgets to release, or a job that finished without cleanup, no longer locks the cards indefinitely. The idle clock resets whenever telemetry goes stale, so a collector outage never reclaims a job that is merely unobserved.
- **GPU status no longer collapses into "task in use".** It now distinguishes a running task, a claim with no observed task, an unmanaged process, and an attribution conflict — so a card that is claimed but idle is visible at a glance.
- **Upgrade note: an external agent's global rules are a static copy on disk.** After upgrading, re-run `python3 scripts/install_agent_policy.py all --install` (Cursor: `--print` then paste), otherwise the rules describe the old response shape.

## 1.5.12 - 2026-08-17

**ServerPilot 1.5.12 lets you remove a server from the local control plane, and drops unused pause/resume and web reservation submit entry points.**

- **The macOS Edit or Remove Server sheet can remove a server from the local control plane.** A stale local service missing this capability is replaced by the app-bundled backend, and a deleted YAML-seeded server is not resurrected on restart. Active leases or resource allocations are rejected, and remote processes are not stopped.
- **Unused desktop views and non-working pause/resume or web reservation/maintenance submit forms are gone.** Reservation and maintenance pages remain available as read-only lists.

## 1.5.11 - 2026-08-17

**ServerPilot 1.5.11 raises idle occupancy to about 80% memory and GPU utilization per card, and keeps long-running tasks correctly attributed across worker turnover.**

- **Idle occupancy now holds about 80% of each GPU’s CUDA-visible memory and raises GPU utilization to about 80%.**
- **Multi-GPU tasks now remain shown as “task in use” while workers restart, child processes change, or stages hand off.** PID turnover no longer turns an entire task into a false ownership warning.
- **An upgraded service clears legacy workload-attribution errors.** Genuine keepalive-helper identity errors remain explicit and are never presented as ordinary tasks.
- **The desktop app shows the task assignment alongside process-observation changes.** It makes clear that cleanup is only for a finished task; it never stops the remote workload.

## 1.5.10 - 2026-08-15

**ServerPilot 1.5.10 fixes cross-platform release validation so the Windows x64 desktop App is built automatically on GitHub and published as a downloadable asset.**

- **The Windows build check now accepts Windows and POSIX path separators.** A release asset is uploaded only after the Windows runner completes its desktop UI, WebView2 host, and packaging checks.

## 1.5.9 - 2026-08-15

**ServerPilot 1.5.9 provides Windows users with a complete desktop App that follows the same resource workflow as macOS.**

- **The Windows app uses a system WebView2 desktop window rather than opening an external browser.** Overview, search, filters, header sorting, GPU claims, server registration, occupancy control, and collector settings use a narrow local bridge to the same loopback control plane.
- **The server table fills the available window width.** It keeps GPU Configuration toward the left, and displays and sorts GPU utilization, memory utilization, CPU load, and system-memory utilization with the same rolling ten-minute basis.
- **Windows server details reuse the macOS per-GPU memory rings and free / occupancy / busy / error labels.** They also use a 2×2 CPU, memory, GPU utilization, and memory-history layout.
- **Each GitHub Release is built on a Windows runner and receives a `ServerPilot-*-windows-x64.zip` asset.** Windows users do not need to install Python or uv.

## 1.5.8 - 2026-08-15

**ServerPilot 1.5.8 makes server resource summaries and desktop GPU details more consistent and readable.**

- **GPU utilization, memory utilization, normalized CPU load, and system-memory utilization in the server overview now use the same rolling ten-minute observation window.** Endpoint snapshots add `host_telemetry.recent_average`, and an older local service is no longer treated as compatible.
- **The resource table fills its available width.** Project / Current Task absorbs the spare space, GPU Configuration stays toward the left, and the four resource columns use full professional labels and one shared ten-minute sort basis.
- **Server details return to compact horizontal per-GPU cards.** Each ring shows current memory use, while a small state label distinguishes free, occupancy, busy, and error; resource history remains a fixed 2×2 chart layout.

## 1.5.7 - 2026-08-15

**ServerPilot 1.5.7 makes GPU and CPU-only server resource states appear consistently from one live snapshot.**

- **`gpu_status` returns each GPU's latest observation and a rolling ten-minute average of memory, GPU/memory-controller utilization, and temperature.** It also gives a summary of the visible cards to distinguish sustained load from a momentary spike.
- **The GUI and MCP share the daemon REST snapshot rather than collecting over SSH separately.** The GPU detail view displays that same per-GPU average.
- **A new server's first read-only collection identifies it as GPU, CPU-only, or unconfirmed.** Confirmed CPU-only servers retain CPU/memory monitoring and are explicitly shown in the GUI and `gpu_status.cpu_only_servers`, but are never GPU allocation targets.

## 1.5.6 - 2026-08-15

**ServerPilot 1.5.6 fixes idle keepalive workers being misreported as running workloads after a task releases its GPU lease.**

- **The routine Agent contract is unchanged.** A finished task calls `gpu_release`; ServerPilot restores idle keepalive itself and the Agent never turns the policy off.
- **The helper now provides read-only proof for its own recorded v3 workers, including the sole driver-visible PID on the target GPU.** The Broker rebinds a worker only when that sealed proof matches a fresh collector PID/boot observation, covering worker and daemon restarts without adopting arbitrary processes.
- **Mismatched proof, damaged state, or an additional workload process remain fail-closed.** Agents see a precise occupancy-verification failure rather than the misleading “task in use” label.
- **A verified keeper stop clears its previous process identity.** The next worker cannot be compared to a stale PID.

## 1.5.5 - 2026-08-14

**ServerPilot 1.5.5 upgrades the keepalive protocol to v3 and tightens device selection and control-plane reliability across GPU and driver environments.**

- **The keepalive adapter performs a read-only `--protocol-info` preflight before every mutation.** It requires v3, pidfd identity, and PCI bus ID capabilities; incompatible helpers return `keepalive_helper_incompatible` without receiving a mutation payload.
- **Keepalive wire/state use v3 and `workers.v3.json`.** v2 payloads/state are rejected fail-closed and are never adopted, deleted, or signaled.

- **`gpu_index` remains the server's display index.** Collector schema v2 derives a separate PCI-bus-ordered `cuda_ordinal`. `gpu_apply` returns `cuda_device_order=PCI_BUS_ID`, a lease-wide ordinal set, and per-GPU ordinals instead of placing GPU UUIDs in `CUDA_VISIBLE_DEVICES`.
- **GPUs without a current CUDA ordinal are not allocated.** Old collector schemas and PID-only occupancy state fail closed instead of being adopted or downgraded.
- **Occupancy workers persist PID, Linux boot ID, process start ticks, and a fixed marker.** Stops pin the process with pidfd; endpoints whose Python lacks pidfd wrappers use the Linux pidfd syscalls and never fall back to signaling a bare PID.
- **The release also fixes actual request-body limiting and disconnect forwarding, concurrent rate limiting, Web CSRF, CSV field projection, and atomic SQLite backup.** Routine reassignment remains lease-owner-only, with a separate App operator correction route.
- **CPU and memory admission accounts for both direct GPU commitments and generic host claims.** Routine MCP transport retries use a process-scoped call namespace without collapsing later same-parameter claims into an old lease.

## 1.5.3 - 2026-08-14

**ServerPilot 1.5.3 lets Agents connect directly without conflating a working directory with a code path.**

- **Routine `gpu_status` and `gpu_apply` return structured `ssh {host, port, user}` data.** After allocation, Agents use direct SSH for the workload instead of treating a missing Codex saved host as a missing server.
- **`workspace_path` is the remote working directory for post-SSH operations, not a source repository path.** Agents enter it first, then run commands and synchronize code or artifacts beneath it.
- **Added machine-readable `workspace {path, kind=working_directory, use_as_cwd=true, code_location=not_provided}` data.** It separates connection details, the working directory, code location, and CUDA selectors while retaining legacy `workspace_path`.
- **Agent guidance now distinguishes normal SSH execution from bypassing ServerPilot for GPU discovery, selection, allocation, or release.**

## 1.5.2 - 2026-08-13

**ServerPilot 1.5.2 removes false ownership-conflict errors and restores human correction in the App.**

- **Routine workload restarts no longer become false conflicts.** When every old process has exited and one complete observation sees a wholly new cohort on every leased GPU, ServerPilot refreshes the routine Agent's observed ownership. A newcomer must itself be observed repeatedly before it can trigger conflict, while a complete empty retry window keeps the lease and clears the transient conflict. Stable mixed cohorts, incomplete observations, and advanced explicit bindings remain fail closed.
- **Historical errors actually end.** Releasing a lease or removing its active resources closes `lease_process_conflict` and `orphaned_busy`; startup and reconciliation repair stale alerts left by older versions.
- **The App follows the broker's canonical status.** The native App consumes `desired / actual / publicly_available / public_status`, never labels an unavailable GPU as available, and shows `desired=ON, actual=OFF` as occupancy not running.
- **Humans can release orphaned Agent leases.** The App uses a dedicated operator correction route after confirming a task has ended; routine Agents remain limited to their own leases.

## 1.5.1 - 2026-08-13

**ServerPilot 1.5.1 makes it easier for Agents to turn GPU leases into correct remote single-GPU and multi-GPU workloads.**

- **Per-GPU processes no longer need to guess a selector.** `gpu_apply` retains the existing complete-set `cuda_visible_devices` and adds one-UUID `gpu_cuda_visible_devices` to each `gpus[]` row, preserving multi-GPU callers while supporting one process per GPU.
- **The remote workspace boundary is explicit.** `workspace_path` is a path on the selected server. An Agent enters it through the currently authorized remote endpoint instead of treating it as a path in the local Codex worktree.
- **Runtime failures yield GPUs sooner.** Agent guidance now requires a minimal CUDA initialization with the returned selector before the workload, immediate release on failure, and avoiding the incompatible server within the current task.
- **Capacity and transport failures no longer invite unproductive polling.** `no_capacity` waits for a later turn or work cycle; a transport failure is retried at most once and is never reported as a capacity shortage.
- **Parallel lease ownership is easier to finish correctly.** The requester explicitly tracks each `lease_id` and waits for `released=true` from every lease, including leases handed to child tasks.

## 1.5.0 - 2026-08-12

**ServerPilot 1.5.0 makes routine GPU coordination and native monitoring more direct.**

- **Idle occupancy is managed per GPU.** Each endpoint retains one persistent policy switch while ServerPilot manages one worker per eligible idle GPU. A claim yields only the selected workers and leaves other GPUs untouched.
- **Capacity failure is explicit.** A direct GPU request returns a lease immediately or `no_capacity`; it does not create a hidden queue. Agents use only the returned endpoint, GPUs, and CUDA selector.
- **Projects can declare resource cards.** A validated `.serverpilot/resource-card.json` stores a direct-GPU preset contract so Agents do not infer configuration from task names or current free capacity.
- **The App focuses on daily monitoring.** The native UI is organized around Servers, Usage, and Settings, with shared server resources, current projects and tasks, per-GPU state, and history.
- **Ownership, collection, and occupancy remain fail closed.** Stale, unknown, unmanaged, conflicting, or maintained GPUs are never projected as claimable.

## 1.4.0 - 2026-08-10

**ServerPilot 1.4.0 establishes a unified resource control plane and a standalone native desktop experience.**

- **GPU, CPU, memory, and external scheduler targets share resource contracts.** The service computes capacity, used, claimed, and available once; the GUI, CLI, and MCP no longer derive availability independently.
- **Server collection gains a constrained script protocol.** `server-script-v1` accepts validated read-only snapshots from a fixed entry point; missing, oversized, or malformed output fails closed.
- **The native App provides a complete resource overview.** Servers are searchable, filterable, and sortable, with per-endpoint 1h / 6h / 24h histories for CPU, memory, GPU utilization, and GPU memory.
- **The daemon outlives the App.** A user LaunchAgent owns durable state, closing the GUI does not stop the control plane, and the App bundles its backend and migrations for standalone build verification.
- **Ownership and external scheduling boundaries are explicit.** Projects, Agents, tasks, empty leases, and queues share one projection, while Slurm remains a separate constrained adapter instead of masquerading as a direct GPU server.

## 1.3.0 - 2026-08-10

**ServerPilot 1.3.0 removes server- and cluster-specific behavior from runtime policy.**

- **Endpoints use fixed `observation_profile` values, while external schedulers use constrained transport and inspection profiles.**
- **A local administrator maps profiles to trusted absolute-path wrappers.** The API, App, and MCP cannot submit arbitrary shell, argv, or environment values.
- **Unknown or missing profiles fail closed.** Legacy scheduler command configuration is disabled during upgrade until an administrator selects a safe profile.
- **Documentation and runtime guidance now describe a generic adapter model instead of naming one cluster.**

## 1.2.0 - 2026-08-10

**GPU Broker becomes ServerPilot.**

- **The GitHub repository, macOS and Windows Apps, Web UI, documentation, and public API title adopt the ServerPilot name.**
- **New `serverpilot` and `serverpilot-mcp` command entry points are available.**
- **The old `gpu-broker`, `gpu-broker-mcp`, `GPU_BROKER_*`, daemon identity, and data directories remain compatible.** They preserve inventory, history, leases, and MCP registrations across the upgrade.
- **`/api/v1/state` and existing scheduler semantics remain compatible.**

## 1.1.0 - 2026-08-10

**GPU Broker 1.1.0 expands server telemetry and native resource monitoring.**

- **Sealed observation and scheduler adapter boundaries are introduced.** They do not open another authentication or remote-command control plane.
- **CPU, memory, GPU, claim, and availability projections fail closed.** CPU-only endpoints remain observable without fabricated GPU capacity.
- **Bounded endpoint telemetry history includes stable per-GPU UUID series.**
- **The macOS resource workflow adds on-demand CPU, memory, GPU utilization, and GPU-memory charts.** Hover rendering is lower-cost.
- **`/api/v1/state` remains the authoritative allocation snapshot.** Existing leases, CLI, MCP, and Slurm semantics remain compatible.

## 1.0.0 - 2026-08-06

**The first stable GPU Broker release.**

- **The App, CLI, and MCP share the authoritative `/api/v1/state` snapshot.**
- **The native macOS App coordinates servers, projects, and resource state by stable ID.** Removing a server updates related views together.
- **Revisions and resource usage come from one committed control-plane snapshot.** This reduces divergence between views and clients.
- **Loopback REST and the domain service are the only public business path.**
