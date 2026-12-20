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

    @Test func aQueuesIdleHoldIsWhereItsWaitingJobsAreDrawn() {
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
        #expect(lanes.first?.blocks.first?.rows == [0, 1])
        #expect(JobRecord(raw: ["job_id": "s", "task": "t", "project_id": "p", "synced_at": iso(-3)])?.syncedAt != nil)
    }

    @Test func aRunningJobsProgressIsItsShareOfTheTimeItDeclared() {
        #expect(job("half", state: "running", started: -30).progress(at: now) == 0.5)
        #expect(job("open", state: "running", started: -30, duration: nil).progress(at: now) == nil)
        #expect(job("waiting", state: "queued", expected: 20).progress(at: now) == nil)
        #expect(job("done", state: "succeeded", started: -90).progress(at: now) == 1)
        #expect(job("late", state: "running", started: -90).isOverdue(at: now))
    }

    @Test func reportedProgressAndFlexibleQueuedRangeDisplayHonestly() {
        let reported = JobRecord(raw: [
            "job_id": "r1", "task": "eval", "project_id": "vision", "state": "running",
            "gpu_count": 8, "gpu_min": 4, "gpu_max": 8, "started_at": iso(-20),
            "reported_progress": 0.9465, "progress_label": "1893/2000",
        ])!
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

    @Test func aStartedJobSitsOnItsOwnCardsAndAWaitingOneOnCardsFreeThroughItsWindow() {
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
        #expect(blocks["sweep"]?.kind == .running && blocks["sweep"]?.rows == [0, 1])
        #expect(blocks["agent"]?.kind == .task && blocks["agent"]?.end == nil)
        #expect(blocks["ddp"]?.kind == .queued && blocks["ddp"]?.rows == [3, 4, 5, 6, 7])
    }
}
