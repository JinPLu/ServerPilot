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

    private func historyPage(number: Int, total: Int) throws -> JobHistory.Page {
        let offset = (number - 1) * 15
        let rows: [[String: Any]] = (offset..<min(offset + 15, total)).map { index in
            ["job_id": String(index), "task": "run-\(index)", "project_id": "vision",
             "state": "succeeded", "ended_at": iso(-Double(index))]
        }
        return try #require(JobHistory.Page(payload: [
            "counts": ["all": 10_000, "succeeded": 9_960, "failed": 16, "other": 24],
            "page": number, "page_size": 15, "total": total, "jobs": rows,
        ]))
    }

    @Test func historyNeedsOnlyOnePageEvenForTenThousandResults() throws {
        let first = try historyPage(number: 1, total: 10_000)
        #expect(first.count(.all) == 10_000)
        #expect(first.count(.failed) == 16)
        #expect(first.rows.map(\.id) == (0..<15).map(String.init))
        #expect(first.pageCount == 667)
        let last = try historyPage(number: 667, total: 10_000)
        #expect(last.rows.count == 10 && last.rows.last?.id == "9999")
        let empty = try historyPage(number: 1, total: 0)
        #expect(empty.pageCount == 1 && empty.rows.isEmpty && empty.count(.all) == 10_000)
        #expect(JobHistory.Page(payload: [:]) == nil)
    }

    @Test func queryChangesDiscardLateResponsesAndAdoptClampedPages() throws {
        var history = JobHistory()
        #expect(history.request(refreshedAt: nil) == nil)
        history.query.number = 667
        let original = try #require(history.request(refreshedAt: now))
        history.query.filter = .failed
        #expect(history.query.number == 1)
        history.receive(try historyPage(number: 667, total: 10_000), for: original)
        #expect(history.page == nil)
        history.query.number = 2
        history.query.search = "vision"
        #expect(history.query.number == 1 && history.needsDebounce)
        let previousSearch = try #require(history.request(refreshedAt: now))
        history.query.search = "vision-2"
        history.receive(nil, for: previousSearch)
        #expect(!history.failed)
        let filtered = try #require(history.request(refreshedAt: now))
        history.receive(try historyPage(number: 1, total: 16), for: filtered)
        #expect(!history.needsDebounce && history.matchesQuery)
        history.query.number = 2
        let next = try #require(history.request(refreshedAt: now))
        #expect(!history.matchesQuery)
        history.receive(try historyPage(number: 1, total: 1), for: next)
        #expect(history.query.number == 1 && history.matchesQuery)
        #expect(history.request(refreshedAt: now) == nil)
    }

    @Test func occlusionPausesOnlyAutomaticHistoryRefresh() throws {
        var history = JobHistory()
        let first = try #require(history.request(refreshedAt: now, windowVisible: false))
        history.receive(try historyPage(number: 1, total: 16), for: first)
        let later = now.addingTimeInterval(60)
        #expect(history.request(refreshedAt: later, windowVisible: false) == nil)
        #expect(history.request(refreshedAt: later, windowVisible: true) != nil)
        history.query.number = 2
        let page = try #require(history.request(refreshedAt: later, windowVisible: false))
        history.receive(nil, for: page)
        #expect(history.failed && history.request(refreshedAt: later, windowVisible: false) == nil)
        history.retryPage()
        let retry = try #require(history.request(refreshedAt: later, windowVisible: false))
        history.receive(try historyPage(number: 2, total: 16), for: retry)
        #expect(history.request(refreshedAt: later, windowVisible: false) == nil)
        history.query.number = 1
        #expect(history.request(refreshedAt: later, windowVisible: false)?.query.number == 1)
        history.query.search = "train"
        #expect(history.request(refreshedAt: later, windowVisible: false)?.query.search == "train")
    }

    @Test func aFailedRefreshKeepsTheLastGoodPageAndAllowsRetry() throws {
        var history = JobHistory()
        let first = try #require(history.request(refreshedAt: now))
        let page = try historyPage(number: 1, total: 1)
        history.receive(page, for: first)
        let later = now.addingTimeInterval(12)
        let refresh = try #require(history.request(refreshedAt: later))
        history.receive(nil, for: refresh)
        #expect(history.failed && history.page == page && history.matchesQuery)
        history.retryPage()
        let retry = try #require(history.request(refreshedAt: later))
        #expect(retry != refresh && !history.failed)
        history.receive(nil, for: refresh)
        #expect(!history.failed)
        history.receive(try historyPage(number: 1, total: 2), for: retry)
        #expect(history.page?.total == 2 && history.request(refreshedAt: later) == nil)
    }

    @Test func previousResultsCannotHideOrCountAsLiveWork() {
        let snapshot = BrokerSnapshot(payload: ["jobs": [
            ["job_id": "1", "task": "live", "project_id": "vision", "state": "running", "lease_id": "a"],
            ["job_id": "2", "task": "later", "project_id": "vision", "state": "queued", "position": 2],
            ["job_id": "3", "task": "next", "project_id": "vision", "state": "queued", "position": 1],
            ["job_id": "4", "task": "train", "project_id": "vision", "state": "lost", "ended_at": iso(-2), "lease_id": "b"],
        ]])
        let jobs = snapshot.jobsByState
        #expect(jobs.running.map(\.id) == ["1"] && jobs.leaseIDs == ["a"])
        #expect(jobs.queued.map(\.id) == ["3", "2"])
        #expect(jobs.activeByID.count == 3 && snapshot.jobs.count == 3)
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
