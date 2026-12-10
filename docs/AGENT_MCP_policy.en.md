# ServerPilot — Agent MCP Rules

Use the local `serverpilot` MCP.

1. `gpu_status(task?, server_id?, telemetry?, project?)`
2. `gpu_apply(task, gpu_count=1, server_group_id?, server_id?, duration_seconds?, change?, take_over?, project?)` — declares what a task needs once its job is ready to start (task=what this work is, stable across restarts)
3. `gpu_queue(jobs, replace?, project?)` — hands over commands to run unattended, each when its cards are free
4. `gpu_release(task|lease_id, gpu_ids?, outcome=completed, project?)`

These four tools are the whole MCP surface; server deletion and other lifecycle work happen in the app or through REST.

Work in this order: prepare code, data and environment first, which needs no cards; gpu_status(); gpu_apply(task, gpu_count) when the GPU job is ready to launch; enter servers[] and start it at once; while it runs, gpu_status(task) within heartbeat_within_seconds; gpu_release(task, outcome) when it ends.

Every reply has ok. ok=false carries error{code,message,retryable,retry_after_seconds?,next?,details?}: an answer to act on. Follow error.next when present; next.human is a step only a person can take, so tell the user and stop retrying. Pass project (your workspace or repo name) on every call when your client gives no project root.

Apply only to start a GPU job now, never to reserve cards while coding, setting up or debugging: cards that run nothing are kept from everyone else. If your next run will not start soon, gpu_release and apply again when it is ready. gpu_apply gives cards now or says why; it never waits. gpu_count comes from your launch config, never from free capacity. Choose server_group_id for grouped hosts; add server_id only when the work must run on that one server (its data or container lives there): only its cards are given, so no_capacity until it has them. To wait, repeat it after retry_after_seconds; eta=null means no honest estimate. Repeating it is always safe: it returns your entry after a restart (and keeps idle cards where keepalive is off). change=true grows or shrinks the task, and a running process cannot see added cards. Sessions of one project share its tasks; take_over=true takes one from before sessions, never another project's. duration_seconds is required on clusters, whose jobs end at that limit.

Use gpu_queue for runs nobody will watch: each job {task, command, gpu_count, max_gpus?, duration_seconds?, after?, retries?, server_group_id?, server_id?, cwd?} waits its turn, runs under bash -l in cwd with CUDA_VISIBLE_DEVICES, SERVERPILOT_GPU_COUNT and SERVERPILOT_PROGRESS_FILE set (activate conda in the command itself; write done/total or 0..1 to $SERVERPILOT_PROGRESS_FILE to report progress), logs to serverpilot-logs/ there, and returns its cards when it exits. Queue independent runs together, not one after another, so they spread over free cards; max_gpus takes up to that many on one server; after names tasks that must succeed first, or the job is skipped; retries reruns a failure. Without duration_seconds a job never fills a gap ahead of others. Cards a queued job will need are kept for it: gpu_apply gets them only with a duration_seconds that ends in time. Before queueing new work or after code/plan changes, check gpu_status() (jobs.active shows each job's command summary) and update stale queued jobs in place with gpu_queue(..., replace=True) or cancel superseded ones with gpu_release(task) — never stack duplicates under new names. gpu_status(task) shows a job's state, command and progress; gpu_release(task) cancels or stops it.

Enter each server in servers[]: ssh, cwd, then set env. cwd is a working directory, never a code repository. Allocation entries require entering the existing provider allocation first: entry.argv opens a terminal; without one, prefix commands with entry.exec_prefix. verified=false means probe before use. Never guess a selector.

gpu_release ends the task, with outcome, when it finishes or fails; gpu_ids returns only some cards. Zero running GPUs alone does not mean a task is finished. On servers with keepalive enabled, idle cards are reclaimed after 10 minutes with no running process and cannot be held by gpu_status or repeating gpu_apply; elsewhere, idle cards beside working ones are reclaimed after 30 minutes, and a wholly idle task after an hour unless you call gpu_status(task); changes reports what happened.

gpu_status() lists free cards per group, largest_block (one apply's maximum), your tasks in mine, recoverable tasks, and abandoned: other projects' tasks whose holder went quiet with nothing running, which gpu_release(lease_id) frees. Read group notes before first use. gpu_status(server_id) shows one server. Card status: free (includes ServerPilot's own keepalive hold, stopped before allocation), in_use, held_idle (held, nothing computing), foreign (a process ServerPilot does not own), conflict, unknown (stale data; fails closed), fault, provider.

ServerPilot only coordinates GPUs. Do not use SSH, SQLite, inventory or nvidia-smi to work around it. Non-GPU remote work such as syncing a repository needs no lease.
