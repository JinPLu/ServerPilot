import Foundation
import Testing
@testable import ServerPilotCore

struct JobQueueTests {
    private let now = Date(timeIntervalSince1970: 1_800_000_000)

    private func iso(_ minutes: Double) -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.string(from: now.addingTimeInterval(minutes * 60))
    }

    private func job(_ task: String, state: String, count: Int = 1, started: Double? = nil, expected: Double? = nil,
                     duration: Int? = 3_600, lease: String? = nil) -> JobRecord {
        var raw: [String: Any] = [
            "job_id": "job-\(task)", "task": task, "project_id": "vision", "state": state,
            "gpu_count": count, "server_id": "a",
        ]
        if let started { raw["started_at"] = iso(started) }
        if let expected { raw["expected_start"] = iso(expected) }
        if let duration { raw["duration_seconds"] = duration }
        if let lease { raw["lease_id"] = lease }
        return JobRecord(raw: raw)!
    }

    private func gpus(_ count: Int) -> [GPURecord] {
        (0..<count).compactMap { index in
            GPURecord(raw: ["id": "a:\(index)", "endpoint_id": "a", "gpu_index": index, "name": "Test GPU",
                            "total_vram_mib": 81_920, "state": "AVAILABLE"])
        }
    }

    private func lease(_ id: String, cards: [Int], started: Double, duration: Int?) -> LeaseRecord {
        var raw: [String: Any] = [
            "id": id, "actor_id": "claude-code", "project_id": "vision", "task_ref": id,
            "gpu_ids": cards.map { "a:\($0)" }, "issued_at": iso(started),
        ]
        if let duration {
            raw["duration_seconds"] = duration
            raw["duration_declared"] = true
        }
        return LeaseRecord(raw: raw)!
    }

    @Test func aQueuesIdleHoldDoesNotCountAsARunningTask() {
        let hold = LeaseRecord(raw: [
            "id": "q", "actor_id": "serverpilot-system", "project_id": "serverpilot-queue",
            "task_ref": "queue:a", "queue_server_id": "a", "gpu_ids": ["a:0", "a:1"], "issued_at": iso(-5),
        ])!
        #expect(hold.queueServerID == "a")
        let held = GPURecord(raw: [
            "id": "a:0", "endpoint_id": "a", "gpu_index": 0, "name": "Test GPU", "total_vram_mib": 81_920,
            "state": "AVAILABLE", "lease": ["id": "q", "task_ref": "queue:a", "queue_server_id": "a"],
        ])!
        #expect(held.taskReference == "排队作业预留")

        let waiting = job("next", state: "queued", count: 2, expected: 0)
        let lanes = TaskLane.lanes(gpus: gpus(2), leases: [hold], jobs: [waiting], now: now, horizon: 3_600)
        #expect(lanes.first?.blocks.map(\.id) == ["job-next"])
        #expect(lanes.first?.queuedCount == 1)
        #expect(lanes.first?.blocks.first?.gpuIDs == [])
        #expect(JobRecord(raw: ["job_id": "s", "task": "t", "project_id": "p", "synced_at": iso(-3)])?.syncedAt != nil)
    }

    @Test func aRunningJobsProgressIsItsShareOfTheTimeItDeclared() {
        #expect(job("half", state: "running", started: -30).progress(at: now) == 0.5)
        #expect(job("open", state: "running", started: -30, duration: nil).progress(at: now) == nil)
        #expect(job("waiting", state: "queued", expected: 20).progress(at: now) == nil)
        #expect(job("done", state: "succeeded", started: -90).progress(at: now) == 1)
        let late = job("late", state: "running", started: -90)
        #expect(late.isOverdue(at: now))
        #expect(late.progress(at: now) == nil)
    }

    @Test func reportedProgressAndFlexibleQueuedRangeDisplayHonestly() {
        let reported = JobRecord(raw: [
            "job_id": "r1", "task": "eval", "project_id": "vision", "state": "running",
            "gpu_count": 8, "gpu_min": 4, "gpu_max": 8, "started_at": iso(-20), "duration_seconds": 600,
            "reported_progress": 0.9465, "progress_label": "1893/2000",
        ])!
        #expect(reported.isOverdue(at: now))
        #expect(reported.progress(at: now) == 0.9465)
        #expect(reported.progressLabel == "1893/2000")
        #expect(reported.gpuCountLabel == "8 张卡")

        let flexQueued = JobRecord(raw: [
            "job_id": "q1", "task": "next", "project_id": "vision", "state": "queued",
            "gpu_count": 4, "gpu_min": 4, "gpu_max": 8, "server_group_id": "baidu-baige",
        ])!
        #expect(flexQueued.gpuCountLabel == "4–8 张卡")
        #expect(flexQueued.serverGroupID == "baidu-baige")
        #expect(flexQueued.serverID == nil)
    }

    @Test func aJobSaysWhatItWaitsForWhichRunItIsAndWhenItWasSkipped() {
        let waiting = JobRecord(raw: ["job_id": "2", "task": "eval", "project_id": "vision", "state": "queued",
                                      "after": ["train"], "waiting_for": ["train"], "attempt": 2, "retries": 1])!
        #expect(waiting.waitingFor == ["train"] && waiting.attempt == 2)
        let skipped = JobRecord(raw: ["job_id": "3", "task": "report", "project_id": "vision", "state": "skipped"])!
        #expect(skipped.stateLabel == "已跳过" && skipped.attempt == 1)
    }

    @Test func aQueuedJobSaysItsPlaceAndTheSnapshotCarriesTheQueue() {
        let snapshot = BrokerSnapshot(payload: ["jobs": [
            ["job_id": "1", "task": "lr-1", "project_id": "vision", "state": "queued", "position": 2],
        ]])
        #expect(snapshot.jobs.first?.stateLabel == "排队 #2")
    }

    @Test func queueTimestampsAcceptServerAndFixtureFormats() throws {
        let whole = try #require(JobRecord.date("2026-12-21T00:00:00+00:00"))
        #expect(JobRecord.date("2026-12-21T00:00:00Z") == whole)
        #expect(JobRecord.date("2026-12-21T08:00:00.125+08:00") == whole.addingTimeInterval(0.125))
        #expect(JobRecord.date("2026-12-21T00:00:00.125000Z") == whole.addingTimeInterval(0.125))
        #expect(JobRecord.date("invalid") == nil)
        #expect(JobRecord.date(nil) == nil)
    }

    @Test func historyKeepsEveryResultButOnlyReturnsOnePage() {
        let rows: [[String: Any]] = (0..<1_385).map { index in
            let state = index < 16 ? "failed" : index < 40 ? "cancelled" : "succeeded"
            return [
                "job_id": String(index), "task": "run-\(index)", "project_id": "vision", "state": state,
                "ended_at": now.addingTimeInterval(Double(index)).ISO8601Format()
            ]
        }
        var snapshot = BrokerSnapshot(payload: ["jobs": rows])
        let history = snapshot.jobsByState.history
        #expect(history.count(.all) == 1_385)
        #expect(history.count(.succeeded) == 1_345)
        #expect(history.count(.failed) == 16)
        #expect(history.count(.other) == 24)
        let first = history.page(1, filter: .all, search: "")
        #expect(first.rows.count == 15 && first.pageCount == 93)
        #expect(first.rows.first?.id == "1384")
        let ids = (1...first.pageCount).flatMap { history.page($0, filter: .all, search: "").rows.map(\.id) }
        #expect(ids == (0..<1_385).reversed().map(String.init))
        let failures = history.page(93, filter: .failed, search: "")
        #expect(failures.number == 2 && failures.rows.map(\.id) == ["0"])
        snapshot.jobs = Array(snapshot.jobs.prefix(1))
        let refreshed = snapshot.jobsByState.history.page(93, filter: .all, search: "")
        #expect(refreshed.number == 1 && refreshed.rows.count == 1)
    }

    @Test func queueAndHistoryStaySeparateWhenSearchingAndFiltering() {
        let snapshot = BrokerSnapshot(payload: ["jobs": [
            ["job_id": "1", "task": "live", "project_id": "vision", "state": "running", "lease_id": "a"],
            ["job_id": "2", "task": "later", "project_id": "vision", "state": "queued", "position": 2],
            ["job_id": "3", "task": "next", "project_id": "vision", "state": "queued", "position": 1],
            ["job_id": "4", "task": "train", "project_id": "vision", "state": "lost", "ended_at": iso(-2)],
            ["job_id": "5", "task": "eval", "project_id": "vision", "state": "skipped", "ended_at": iso(-1)],
        ]])
        let jobs = snapshot.jobsByState
        #expect(jobs.running.map(\.id) == ["1"] && jobs.leaseIDs == ["a"])
        #expect(jobs.queued.map(\.id) == ["3", "2"])
        #expect(jobs.activeByID.count == 3)
        let history = jobs.history
        #expect(history.count(.failed) == 1 && history.count(.other) == 1)
        #expect(history.page(1, filter: .failed, search: " TRAIN ").rows.map(\.id) == ["4"])
        #expect(history.page(1, filter: .all, search: "Vis").rows.map(\.id) == ["5", "4"])
        #expect(history.page(1, filter: .other, search: "train").rows.isEmpty)
    }

    @Test func onlyStartedWorkShowsActualCards() {
        let running = job("sweep", state: "running", count: 2, started: -30, lease: "lease-sweep")
        let waiting = job("ddp", state: "queued", count: 5, expected: 10)
        let lanes = TaskLane.lanes(
            gpus: gpus(8),
            leases: [lease("lease-sweep", cards: [0, 1], started: -30, duration: 3_600),
                     lease("agent", cards: [2], started: -60, duration: nil)],
            jobs: [running, waiting],
            now: now, horizon: 7 * 3_600
        )
        let blocks = Dictionary(uniqueKeysWithValues: lanes[0].blocks.map { ($0.title, $0) })
        #expect(lanes[0].cardCount == 8)
        #expect(blocks["sweep"]?.kind == .running && blocks["sweep"]?.gpuIDs == ["a:0", "a:1"])
        #expect(blocks["agent"]?.kind == .task && blocks["agent"]?.end == nil)
        #expect(blocks["ddp"]?.kind == .queued && blocks["ddp"]?.gpuIDs == [])
        #expect(blocks["ddp"]?.start == waiting.expectedStart && blocks["ddp"]?.end == waiting.expectedEnd)
    }

    @Test func queuePreviewIsBoundedPerServerAndKeepsEveryRunningJob() throws {
        let start = iso(20)
        let backlog = (1...1_000).reversed().map { index in
            JobRecord(raw: [
                "job_id": "a-\(index)", "task": "train-\(index)", "project_id": "vision",
                "server_id": "a", "state": "queued", "expected_start": start, "position": index,
            ])!
        }
        let other = JobRecord(raw: [
            "job_id": "b-1", "task": "test", "project_id": "vision", "server_id": "b",
            "state": "queued", "expected_start": start,
        ])!
        let leases = (0..<8).map { lease("run-\($0)", cards: [$0], started: -90, duration: 3_600) }
        let running = leases.map { job($0.id, state: "running", started: -90, lease: $0.id) }
        let jobs = JobSections(backlog + running + [other])
        let lanes = TaskLane.lanes(
            gpus: gpus(8), leases: leases, jobs: jobs.running + jobs.queued, now: now, horizon: 3_600
        )
        #expect(jobs.queued.count == 1_001)
        let a = try #require(lanes.first { $0.id == "a" })
        #expect(a.queuedCount == 1_000)
        #expect(a.blocks.filter { $0.kind == .queued }.map(\.id) == ["a-1", "a-2", "a-3", "a-4", "a-5"])
        #expect(a.blocks.filter { $0.kind == .running && $0.end == nil }.count == 8)
        let b = try #require(lanes.first { $0.id == "b" })
        #expect(b.queuedCount == 1 && b.blocks.map(\.id) == ["b-1"])
    }

    @Test func aMissingExpiredOrDistantEstimateStillCountsTowardTheQueue() throws {
        let jobs = [
            job("unknown", state: "queued"), job("stale", state: "queued", expected: -10),
            job("later", state: "queued", expected: 60), job("soon", state: "queued", expected: 10),
        ]
        let lanes = TaskLane.lanes(gpus: gpus(1), leases: [], jobs: jobs, now: now, horizon: 3_600)
        let lane = try #require(lanes.first)
        #expect(lane.queuedCount == 4)
        #expect(lane.blocks.map(\.id) == ["job-soon"])
    }

    @Test func aCancellationCanBePendingBeforeTheJobHasStarted() {
        #expect(job("pending", state: "stopping").stateLabel == "取消中")
        #expect(job("started", state: "stopping", started: -1).stateLabel == "正在停止")
    }
}
